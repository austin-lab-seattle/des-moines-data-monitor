"""Public-dispatcher pagination across advancing request clocks.

Explicit, fixed date bounds are the positive control. These tests use the
existing in-memory S3 and instrument fixtures; no AWS calls occur.
"""
import base64
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import lambda_api as api
import partitioned_silver as ps
import public_data_policy
from test_silver_builder import silver_builder as builder
from test_silver_incremental import S3, header_lines, row


INSTRUMENTS = ('BC-MA200', 'CO2-LICOR', 'NEPH-PM25', 'NO2-CAPS', 'SMPS')


class PublicPaginationTests(unittest.TestCase):
    def setUp(self):
        self.store = S3()
        self.enterContext(mock.patch.dict(os.environ, SILVER_LAYOUT=ps.LAYOUT))
        self.enterContext(mock.patch.object(api, 's3_client', self.store))
        self.enterContext(mock.patch.object(builder, 's3_client', self.store))
        self.enterContext(mock.patch.object(api, 'PUBLIC_API_KEY_REQUIRED', False))
        self.enterContext(mock.patch.dict(sys.modules, {builder.__name__: builder}))

    def seed(self, instrument):
        # Equal timestamps with different values also exercise row_key tie order.
        observations = [row(instrument, i) for i in range(6)]
        observations.append(row(instrument, 3, variant=1))
        raw = '\n'.join(header_lines(instrument) + observations) + '\n'
        header, *_ = builder.consolidate(instrument, [('seed', raw)])
        header = builder.transform_silver(instrument, header, [])[0]
        self.store.put_object(Bucket='offline',
            Key=f'{instrument}/silver/{instrument}_data.csv', Body=header + '\n')
        self.store.put_object(Bucket='offline',
            Key=f'{instrument}/bronze/seed__batch_20261101T000000.txt', Body=raw)
        result = builder.build_instrument(instrument)
        self.assertEqual(7, result['unique'])
        return ps.load(api, instrument)

    def request(self, params, clock):
        event = {'rawPath': '/air-quality/v1/observations',
            'requestContext': {'http': {'method': 'GET'}},
            'queryStringParameters': dict(params)}
        with mock.patch.object(public_data_policy, 'now_utc', return_value=clock):
            return api.lambda_handler(event, None)

    @staticmethod
    def decode_cursor(cursor):
        return json.loads(base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4)))

    def assert_complete_walk(self, instrument, order, explicit_bounds):
        snapshot, original_etag = self.seed(instrument)
        expected = [(stamp, key) for stamp, key, *_ in ps.records(api, snapshot)]
        expected.sort(reverse=order == 'desc')
        self.assertLess(len({stamp for stamp, _ in expected}), len(expected))

        params = {'instrument': instrument, 'limit': '2', 'order': order}
        if explicit_bounds:
            params.update(start='2026-11-01T00:00:00Z', end='2026-11-02T00:00:00Z')
        now = datetime(2026, 11, 2, 12, 0, 0, 123456, tzinfo=timezone.utc)
        collected = []
        pinned_bounds = None
        for page_number in range(8):
            response = self.request(params, now + timedelta(seconds=page_number))
            self.assertEqual(original_etag, ps.load(api, instrument)[1])
            self.assertEqual(200, response['statusCode'],
                f'{instrument} {order} page {page_number + 1}: {response["body"]}')
            payload = json.loads(response['body'])
            self.assertTrue(all(r['source_index'] is None for r in payload['rows']))
            collected.extend((r['timestamp_iso'], r['row_key']) for r in payload['rows'])
            cursor = payload['next_cursor']
            if cursor is None:
                self.assertEqual(4, page_number + 1)
                break
            token = self.decode_cursor(cursor)
            if pinned_bounds is None:
                pinned_bounds = token['bounds']
            self.assertEqual(pinned_bounds, token['bounds'])
            params['cursor'] = cursor
        else:
            self.fail('Pagination did not terminate')
        self.assertEqual(expected, collected)
        self.assertEqual(len(collected), len({key for _, key in collected}))

    def assert_cursor_guards(self, instrument):
        snapshot, _etag = self.seed(instrument)
        now = datetime(2026, 11, 2, 12, 0, 0, 123456, tzinfo=timezone.utc)
        params = {'instrument': instrument, 'limit': '2', 'order': 'desc'}
        first = self.request(params, now)
        self.assertEqual(200, first['statusCode'])
        cursor = json.loads(first['body'])['next_cursor']
        query = {**params, 'cursor': cursor}
        second = self.request(query, now + timedelta(seconds=1))
        self.assertEqual(200, second['statusCode'])
        self.assertEqual(second['body'], self.request(query, now + timedelta(seconds=2))['body'])
        for changed in ({'limit': '3'}, {'order': 'asc'},
                        {'start': '2026-11-01T00:00:00Z'},
                        {'end': '2026-11-02T00:00:00Z'}):
            with self.subTest(changed=changed):
                response = self.request({**query, **changed}, now + timedelta(seconds=3))
                self.assertEqual(409, response['statusCode'])
                self.assertEqual(0, json.loads(response['body'])['restart_cursor'])
        other = INSTRUMENTS[(INSTRUMENTS.index(instrument) + 1) % len(INSTRUMENTS)]
        self.seed(other)
        self.assertEqual(409, self.request({**query, 'instrument': other}, now)['statusCode'])
        legacy = self.decode_cursor(cursor)
        del legacy['bounds']
        legacy_cursor = base64.urlsafe_b64encode(json.dumps(legacy).encode()).decode().rstrip('=')
        self.assertEqual(409, self.request({**query, 'cursor': legacy_cursor}, now)['statusCode'])
        # Pinning a cursor must not bypass expiry of the public 14-day window.
        self.assertEqual(409, self.request(query, now + timedelta(hours=1))['statusCode'])
        damaged = self.decode_cursor(cursor)
        damaged['bounds'][1] = '2026-11-02T00:00:00+00:00'
        altered = base64.urlsafe_b64encode(json.dumps(damaged).encode()).decode().rstrip('=')
        self.assertEqual(409, self.request({**query, 'cursor': altered}, now)['statusCode'])
        # A new snapshot still requires restarting pagination, even with identical rows.
        self.store.put_object(Bucket='offline', Key=ps.manifest_key(instrument),
                              Body=json.dumps({**snapshot, 'generated_at': now.isoformat()}))
        self.assertEqual(409, self.request(query, now)['statusCode'])

    def test_future_end_is_clamped_once_and_original_query_remains_bound(self):
        self.seed('BC-MA200')
        now = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)
        params = {'instrument': 'BC-MA200', 'limit': '2', 'end': '2026-11-03T00:00:00Z'}
        first = self.request(params, now)
        cursor = json.loads(first['body'])['next_cursor']
        self.assertEqual(now.isoformat(), self.decode_cursor(cursor)['bounds'][1])
        second = self.request({**params, 'cursor': cursor}, now + timedelta(seconds=1))
        self.assertEqual(200, second['statusCode'])
        changed = self.request({**params, 'cursor': cursor, 'end': '2026-11-04T00:00:00Z'},
                               now + timedelta(seconds=2))
        self.assertEqual(409, changed['statusCode'])


def walk_case(instrument, order, explicit_bounds):
    def test(self):
        self.assert_complete_walk(instrument, order, explicit_bounds)
    return test


for _instrument in INSTRUMENTS:
    setattr(PublicPaginationTests, f'test_{_instrument.replace("-", "_")}_cursor_guards',
            lambda self, instrument=_instrument: self.assert_cursor_guards(instrument))
    for _order in ('asc', 'desc'):
        for _explicit in (False, True):
            _kind = 'fixed_bounds' if _explicit else 'default_window'
            _name = f'test_{_instrument.replace("-", "_")}_{_order}_{_kind}'
            setattr(PublicPaginationTests, _name, walk_case(_instrument, _order, _explicit))
