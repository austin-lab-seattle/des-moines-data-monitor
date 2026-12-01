"""Cost contracts: bounded request work and identical published observations."""
import gzip
import hashlib
import io
import json
import unittest
from datetime import datetime, timezone
from unittest import mock

from botocore.exceptions import ClientError
import lambda_api as api
from test_silver_builder import silver_builder as builder


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.gets = []
        self.puts = []
        self.exceptions = type('Errors', (), {'NoSuchKey': type('NoSuchKey', (Exception,), {})})

    def put_object(self, Bucket, Key, Body, **kwargs):
        if hasattr(Body, 'read'):
            Body = Body.read()
        body = Body.encode() if isinstance(Body, str) else Body
        self.objects[Key] = {'Body': body, 'Key': Key, 'Size': len(body),
            'ETag': '"' + hashlib.md5(body).hexdigest() + '"',
            'LastModified': datetime(2026, 10, 28, 18, 0, tzinfo=timezone.utc)}
        self.puts.append(Key)
        return {'ETag': self.objects[Key]['ETag']}

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({'Error': {'Code': '404'}}, 'HeadObject')
        return {k: v for k, v in self.objects[Key].items() if k != 'Body'}

    def get_object(self, Bucket, Key, **kwargs):
        self.gets.append(Key)
        if Key not in self.objects:
            raise ClientError({'Error': {'Code': 'NoSuchKey'}}, 'GetObject')
        obj = self.objects[Key]
        if kwargs.get('IfMatch', obj['ETag']) != obj['ETag']:
            raise ClientError({'Error': {'Code': 'PreconditionFailed'}}, 'GetObject')
        return {**obj, 'Body': io.BytesIO(obj['Body'])}

    def get_paginator(self, name):
        return self

    def paginate(self, Bucket, Prefix):
        return [{'Contents': [obj for key, obj in self.objects.items() if key.startswith(Prefix)]}]


class PipelineSnapshotsTests(unittest.TestCase):
    def setUp(self):
        self.s3 = MemoryS3()
        self.patches = [mock.patch.object(api, 's3_client', self.s3),
                        mock.patch.object(builder, 's3_client', self.s3)]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)
        api._silver_view_cache.clear()
        api._missing_silver_cache.clear()
        self.addCleanup(api._silver_view_cache.clear)
        self.addCleanup(api._missing_silver_cache.clear)
        self.source('a', [1, 3])
        self.source('b', [3, 8])

    def source(self, name, values):
        text = '\n'.join(f'2026-10-28 00:00:{v:02d}\t0000{v:02d},{v},1,747,301,100,1,0,1' for v in values) + '\n'
        self.s3.put_object(Bucket=api.BUCKET, Key=f'NO2-CAPS/bronze/{name}.txt', Body=text)

    def state(self):
        return json.loads(self.s3.objects['_pipeline_state/v1/NO2-CAPS.json']['Body'])

    def assert_full_replay_equal(self):
        texts = sorted((key, obj['Body'].decode()) for key, obj in self.s3.objects.items() if key.startswith('NO2-CAPS/bronze/'))
        header, rows, _, _, _, _ = builder.consolidate('NO2-CAPS', texts)
        header, rows = builder.transform_silver('NO2-CAPS', header, rows)
        expected = (header + '\n' if header else '') + '\n'.join(rows) + ('\n' if rows else '')
        self.assertEqual(expected, self.s3.objects['NO2-CAPS/silver/NO2-CAPS_data.csv']['Body'].decode())

    def test_first_build_then_unchanged_reads_zero_bronze_and_writes_no_silver(self):
        first = builder.build_instrument('NO2-CAPS')
        self.assertEqual((2, 3, 1), (first['bronze_reads'], first['unique'], first['duplicates']))
        self.assertEqual(4, self.state()['inventory']['bronzeRows'])
        self.assert_full_replay_equal()
        self.s3.gets.clear(); self.s3.puts.clear()
        second = builder.build_instrument('NO2-CAPS')
        self.assertTrue(second['skipped_unchanged'])
        self.assertEqual(0, second['bronze_reads'])
        self.assertFalse(any('/bronze/' in key for key in self.s3.gets))
        self.assertFalse(any('/silver/' in key for key in self.s3.puts))

    def test_chunks_are_prepared_before_silver_changes_and_manifest_commits_next(self):
        builder.build_instrument('NO2-CAPS')
        writes = self.s3.puts
        silver_position = writes.index('NO2-CAPS/silver/NO2-CAPS_data.csv')
        self.assertTrue(any('/chunks/' in key for key in writes[:silver_position]))
        self.assertEqual(api.observation_index.manifest_key('NO2-CAPS', api.SILVER_VIEW_CODE_VERSION),
                         writes[silver_position + 1])
        old_silver = self.s3.objects['NO2-CAPS/silver/NO2-CAPS_data.csv']['Body']
        self.source('c', [7])
        with mock.patch.object(api.observation_index, 'publish', side_effect=RuntimeError('chunk upload failed')):
            with self.assertRaises(RuntimeError):
                builder.build_instrument('NO2-CAPS')
        self.assertEqual(old_silver, self.s3.objects['NO2-CAPS/silver/NO2-CAPS_data.csv']['Body'])

    def test_new_changed_deleted_and_late_rows_match_original_full_consolidation(self):
        builder.build_instrument('NO2-CAPS')
        self.source('c', [0, 9])
        added = builder.build_instrument('NO2-CAPS')
        self.assertEqual(('incremental', 1), (added['mode'], added['bronze_reads']))
        self.assert_full_replay_equal()
        self.source('a', [2, 4])
        # A changed batch replays history. c was merged incrementally, so no
        # raw bundle holds it yet: it is read from Bronze together with a.
        changed = builder.build_instrument('NO2-CAPS')
        self.assertEqual(('full', 2), (changed['mode'], changed['bronze_reads']))
        self.assert_full_replay_equal()
        del self.s3.objects['NO2-CAPS/bronze/b.txt']
        deleted = builder.build_instrument('NO2-CAPS')
        self.assertEqual(('full', 0), (deleted['mode'], deleted['bronze_reads']))
        self.assert_full_replay_equal()

    def test_corrupt_or_missing_raw_bundle_rereads_real_bronze(self):
        builder.build_instrument('NO2-CAPS')
        key = next(key for key in self.s3.objects if key.endswith('.json.gz'))
        saved = json.loads(gzip.decompress(self.s3.objects[key]['Body']))
        saved['objects']['NO2-CAPS/bronze/a.txt']['text'] = 'fabricated'
        self.s3.put_object(Bucket=api.BUCKET, Key=key, Body=gzip.compress(json.dumps(saved).encode()))
        self.source('c', [6])
        # A new batch merges incrementally and never consults the bundles.
        self.assertEqual(1, builder.build_instrument('NO2-CAPS')['bronze_reads'])
        self.assert_full_replay_equal()
        # A replay (here forced by a code change) rejects the fabricated entry
        # and also reads c, which no bundle holds yet.
        with mock.patch.object(api, 'SILVER_VIEW_CODE_VERSION', 'replay-reader'):
            self.assertEqual(2, builder.build_instrument('NO2-CAPS')['bronze_reads'])
        self.assert_full_replay_equal()
        del self.s3.objects[key]
        self.source('c', [7])
        self.assertEqual(3, builder.build_instrument('NO2-CAPS')['bronze_reads'])
        self.assert_full_replay_equal()

    def test_changed_source_during_read_does_not_publish_or_advance_state(self):
        builder.build_instrument('NO2-CAPS')
        old_state = self.s3.objects['_pipeline_state/v1/NO2-CAPS.json']['Body']
        old_silver = self.s3.objects['NO2-CAPS/silver/NO2-CAPS_data.csv']['Body']
        self.source('c', [6])
        with mock.patch.object(builder, 'download_text', side_effect=RuntimeError('Source changed during read')):
            with self.assertRaises(RuntimeError): builder.build_instrument('NO2-CAPS')
        self.assertEqual(old_state, self.s3.objects['_pipeline_state/v1/NO2-CAPS.json']['Body'])
        self.assertEqual(old_silver, self.s3.objects['NO2-CAPS/silver/NO2-CAPS_data.csv']['Body'])

    def test_code_change_replays_cached_inputs_without_reusing_derived_values(self):
        builder.build_instrument('NO2-CAPS')
        with mock.patch.object(api, 'SILVER_VIEW_CODE_VERSION', 'new-reader'):
            self.assertEqual(0, builder.build_instrument('NO2-CAPS')['bronze_reads'])
            self.assertEqual('new-reader', self.state()['views_version'])
        self.assert_full_replay_equal()

    def test_precomputed_views_are_identical_to_direct_api_and_no_silver_body_download(self):
        builder.build_instrument('NO2-CAPS')
        silver = self.s3.objects['NO2-CAPS/silver/NO2-CAPS_data.csv']['Body'].decode()
        for kind, params in [('series', {'instrument': 'NO2-CAPS'}),
                             ('records', {'instrument': 'NO2-CAPS', 'order': 'desc', 'limit': '1'}),
                             ('records', {'instrument': 'NO2-CAPS', 'order': 'desc', 'limit': '8'}),
                             ('records', {'instrument': 'NO2-CAPS', 'order': 'desc', 'limit': '100', 'cursor': '0'})]:
            event = {'queryStringParameters': params}
            expected = api.get_series(event, silver_text=silver) if kind == 'series' else api.get_silver_records(event, silver_text=silver, review_items=([], []))
            self.s3.gets.clear(); api._silver_view_cache.clear()
            actual = api.get_cached_silver_view(event, kind)
            self.assertEqual(json.loads(expected['body']), json.loads(actual['body']))
            self.assertNotIn('NO2-CAPS/silver/NO2-CAPS_data.csv', self.s3.gets)

    def test_review_snapshot_preserves_keys_and_applies_new_flags_and_corrections(self):
        builder.build_instrument('NO2-CAPS')
        silver_key = 'NO2-CAPS/silver/NO2-CAPS_data.csv'
        silver = self.s3.objects[silver_key]['Body'].decode()
        _, full, _, _ = api.parse_silver_records('NO2-CAPS', order='desc', limit=50,
                                                 silver_text=silver, review_items=([], []))
        event = {'rawPath': '/air-quality/internal/v1/observations',
                 'requestContext': {'http': {'method': 'GET'}},
                 'queryStringParameters': {'instrument': 'NO2-CAPS', 'view': 'latest-review'}}
        row_key = full[0]['row_key']
        self.s3.put_object(Bucket=api.BUCKET, Key='NO2-CAPS/flags/a.json', Body=json.dumps({'row_key': row_key}))
        self.s3.put_object(Bucket=api.BUCKET, Key='NO2-CAPS/corrections/a.json',
                           Body=json.dumps({'scope': 'time_range', 'start_time': full[1]['timestamp_iso'],
                                            'end_time': full[1]['timestamp_iso']}))
        self.s3.gets.clear()
        with mock.patch.object(api, 'require_team_role', return_value=(None, api.response(403))):
            self.assertEqual(403, api._dispatch_request(event, None)['statusCode'])
        self.assertEqual([], self.s3.gets)
        with mock.patch.object(api, 'require_team_role',
                               return_value=({'email': 'viewer@example.org', 'roles': {'Viewer'}}, None)):
            result = api._dispatch_request(event, None)
        self.assertEqual('review-snapshot', result['headers']['X-Data-Cache'])
        self.assertEqual('private, no-store', result['headers']['Cache-Control'])
        data = json.loads(result['body'])
        self.assertEqual(['Viewer'], data['viewer']['roles'])
        self.assertEqual(['flagged', 'corrected', 'normal'], [row['status'] for row in data['rows']])
        self.assertEqual([row['row_key'] for row in full], [row['row_key'] for row in data['rows']])
        self.assertEqual({'row_key', 'timestamp', 'timestamp_iso', 'status', 'values', 'excluded_from_export'}, set(data['rows'][0]))
        self.assertEqual({'Concentration': full[0]['values']['Concentration']}, data['rows'][0]['values'])
        self.assertEqual([True, False, False], [row['excluded_from_export'] for row in data['rows']])
        self.assertNotIn(silver_key, self.s3.gets)

    def test_repeat_review_reads_skip_csv_after_a_new_silver_version(self):
        builder.build_instrument('NO2-CAPS')
        silver_key = 'NO2-CAPS/silver/NO2-CAPS_data.csv'
        self.s3.put_object(Bucket=api.BUCKET, Key=silver_key,
                           Body='Concentration,Timestamp\n40,2026-10-29 00:00:00\n')
        event = {'queryStringParameters': {'instrument': 'NO2-CAPS', 'view': 'latest-review'}}
        self.s3.gets.clear()
        first = api.get_latest_review_records(event)
        second = api.get_latest_review_records(event)
        self.assertEqual('review-silver', first['headers']['X-Data-Cache'])
        self.assertEqual('review-snapshot', second['headers']['X-Data-Cache'])
        self.assertEqual(first['body'], second['body'])
        self.assertEqual('2026-10-29 00:00:00', json.loads(second['body'])['rows'][0]['timestamp'])
        self.assertEqual(1, self.s3.gets.count(silver_key))
        with mock.patch.object(api, 'read_review_objects', side_effect=RuntimeError('annotations unavailable')):
            self.assertEqual(503, api.get_latest_review_records(event)['statusCode'])

    def test_summary_never_downloads_bronze_even_when_a_snapshot_is_missing(self):
        builder.build_instrument('NO2-CAPS')
        self.s3.gets.clear()
        with mock.patch.object(api, 'count_data_rows', side_effect=AssertionError('Historical recount')):
            inventory = api.compute_inventory()
        no2 = next(row for row in inventory['instruments'] if row['id'] == 'NO2-CAPS')
        self.assertEqual((4, 3), (no2['bronzeRows'], no2['silverRows']))
        missing = next(row for row in inventory['instruments'] if row['id'] == 'SMPS')
        self.assertIsNone(missing['bronzeRows'])
        self.assertFalse(any('/bronze/' in key for key in self.s3.gets))

    def test_gold_matches_silver_for_complete_buckets_and_partial_ranges_fall_back(self):
        silver = ('Concentration,Timestamp\n1,2026-10-28 00:00:00\n3,2026-10-28 00:00:05\n'
                  '17,2026-10-28 00:15:30\n'
                  '9,2026-10-28 01:00:00\ninvalid,2026-10-28 02:00:00\n')
        key = 'NO2-CAPS/silver/NO2-CAPS_data.csv'
        etag = self.s3.put_object(Bucket=api.BUCKET, Key=key, Body=silver)['ETag']
        api.publish_dashboard_views('NO2-CAPS', silver, etag)
        cases = [({}, 'gold'),
                 ({'start': '2026-10-28T08:00:00Z', 'end': '2026-10-28T08:00:00Z'}, 'gold'),
                 ({'end': '2026-10-28T07:00:00Z'}, 'computed'),
                 ({'bucket_minutes': '15'}, 'gold'),
                 ({'bucket_minutes': '15', 'start': '2026-10-28T07:00:00Z',
                   'end': '2026-10-28T07:14:59.999999Z'}, 'gold'),
                 ({'bucket_minutes': '15', 'end': '2026-10-28T07:00:00Z'}, 'computed'),
                 ({'bucket_minutes': '5'}, 'computed')]
        for filters, mode in cases:
            with self.subTest(filters=filters):
                event = {'queryStringParameters': {'instrument': 'NO2-CAPS', 'measurement': 'Concentration', **filters}}
                expected = api.get_series(event, silver_text=silver)
                self.s3.gets.clear()
                result = api.get_cached_silver_view(event, 'series')
                self.assertEqual(json.loads(expected['body']), json.loads(result['body']))
                self.assertEqual(mode, result['headers']['X-Data-Cache'])
                self.assertEqual(mode == 'computed', key in self.s3.gets)

        # A late record changes the source ETag and must invalidate old Gold.
        updated = silver + '11,2026-10-28 01:00:01\n'
        self.s3.put_object(Bucket=api.BUCKET, Key=key, Body=updated)
        event = {'queryStringParameters': {'instrument': 'NO2-CAPS', 'measurement': 'Concentration'}}
        actual = api.get_cached_silver_view(event, 'series')
        self.assertEqual('computed', actual['headers']['X-Data-Cache'])
        self.assertEqual(10, json.loads(actual['body'])['series'][1]['v'])

    def test_gold_publish_retry_reuses_current_silver(self):
        with mock.patch.object(api, 'publish_hourly_gold', side_effect=OSError('write failed')):
            builder.build_instrument('NO2-CAPS')
        self.assertIsNone(self.state()['views_version'])
        self.s3.gets.clear()
        self.s3.puts.clear()
        self.assertTrue(builder.build_instrument('NO2-CAPS')['skipped_unchanged'])
        self.assertEqual(api.SILVER_VIEW_CODE_VERSION, self.state()['views_version'])
        self.assertIn(api.hourly_gold_key('NO2-CAPS'), self.s3.puts)
        self.assertFalse(any('/silver/' in key for key in self.s3.puts))
        self.assertFalse(any('/bronze/' in key for key in self.s3.gets))

    def test_bc_gold_uses_recorded_offsets_at_fall_back_and_retains_signed_values(self):
        silver = ('Date / time local,Timezone offset (mins),UV BC1,IR BCc\n'
                  '2026-11-01T01:15:00,-420,800,-20\n'
                  '2026-11-01T01:15:00,-480,900,120\n')
        key = 'BC-MA200/silver/BC-MA200_data.csv'
        etag = self.s3.put_object(Bucket=api.BUCKET, Key=key, Body=silver)['ETag']
        api.publish_dashboard_views('BC-MA200', silver, etag)
        event = {'queryStringParameters': {'instrument': 'BC-MA200'}}
        result = api.get_cached_silver_view(event, 'series')
        self.assertEqual('gold', result['headers']['X-Data-Cache'])
        payload = json.loads(result['body'])
        self.assertEqual('IR BCc', payload['measurement'])
        self.assertEqual([{'t': '2026-11-01T08:00:00Z', 'v': -20, 'n': 1},
                          {'t': '2026-11-01T09:00:00Z', 'v': 120, 'n': 1}], payload['series'])
        latest = api.get_cached_silver_view({'queryStringParameters': {
            'instrument': 'BC-MA200', 'order': 'desc', 'limit': '1',
        }}, 'records')
        row = json.loads(latest['body'])['rows'][0]
        self.assertEqual('2026-11-01T09:15:00+00:00', row['timestamp_iso'])
        self.assertEqual('2026-11-01T01:15:00', row['timestamp'])

    def test_primary_materialized_view_for_each_instrument_never_reads_silver(self):
        cases = [
            ('BC-MA200', 'Date / time local,Timezone offset (mins),IR BCc',
             ['2026-10-28T00:00:00,-420,-20', '2026-10-28T00:00:30,-420,120'], 'IR BCc', 50),
            ('CO2-LICOR', 'System_Date_(Y-M-D),System_Time_(h:m:s),CO2_(umol_mol-1)',
             ['2026-10-28,00:00:00,400', '2026-10-28,00:00:30,440'], 'CO2_(umol_mol-1)', 420),
            ('NEPH-PM25', 'Date_Time,PM2.5 (µg/m³)',
             ['2026-10-28 00:00:00,2', '2026-10-28 00:00:30,6'], 'PM2.5 (µg/m³)', 4),
            ('NO2-CAPS', 'Timestamp,Concentration',
             ['2026-10-28 00:00:00,-1', '2026-10-28 00:00:30,11'], 'Concentration', 5),
            ('SMPS', 'DateTime Sample Start,Total Concentration (#/cm³),Median (nm)',
             ['28/10/2026 00:00:00,1000,10', '28/10/2026 00:00:30,3000,30'], 'Total Concentration (#/cm³)', 2000),
        ]
        for instrument, header, rows, measurement, mean in cases:
            with self.subTest(instrument=instrument):
                silver = '\n'.join([header, *rows]) + '\n'
                key = f'{instrument}/silver/{instrument}_data.csv'
                etag = self.s3.put_object(Bucket=api.BUCKET, Key=key, Body=silver)['ETag']
                api.publish_dashboard_views(instrument, silver, etag)
                for order in ('asc', 'desc'):
                    params = {'instrument': instrument, 'order': order, 'limit': '1', 'cursor': '1'}
                    expected = api.get_silver_records({'queryStringParameters': params}, silver_text=silver,
                                                      review_items=([], []))
                    self.s3.gets.clear()
                    actual = api.get_observation_page({'queryStringParameters': params})
                    self.assertEqual(json.loads(expected['body']), json.loads(actual['body']))
                    self.assertNotIn(key, self.s3.gets)
                api._silver_view_cache.clear()
                with mock.patch.object(api, 'get_silver_text', side_effect=AssertionError('Gold must serve this request')):
                    result = api.get_cached_silver_view({'queryStringParameters': {
                        'instrument': instrument, 'measurement': measurement,
                    }}, 'series')
                self.assertEqual('gold', result['headers']['X-Data-Cache'])
                self.assertEqual([{'t': '2026-10-28T07:00:00Z', 'v': mean, 'n': 2}],
                                 json.loads(result['body'])['series'])
                quarter = api.get_cached_silver_view({'queryStringParameters': {
                    'instrument': instrument, 'measurement': measurement, 'bucket_minutes': '15',
                    'start': '2026-10-28T07:00:00Z', 'end': '2026-10-28T07:14:59.999999Z',
                }}, 'series')
                self.assertEqual('gold', quarter['headers']['X-Data-Cache'])
                self.assertEqual(15, json.loads(quarter['body'])['bucket_minutes'])
                self.assertEqual(json.loads(result['body'])['series'], json.loads(quarter['body'])['series'])
                if instrument == 'SMPS':
                    result = api.get_cached_silver_view({'queryStringParameters': {
                        'instrument': instrument, 'measurement': 'Median (nm)',
                    }}, 'series')
                    self.assertEqual('gold', result['headers']['X-Data-Cache'])
                    self.assertEqual(20, json.loads(result['body'])['series'][0]['v'])

    def test_unreadable_gold_recovers_from_current_silver(self):
        builder.build_instrument('NO2-CAPS')
        self.s3.put_object(Bucket=api.BUCKET, Key=api.hourly_gold_key('NO2-CAPS'), Body=b'broken gzip')
        event = {'queryStringParameters': {'instrument': 'NO2-CAPS', 'measurement': 'Concentration'}}
        result = api.get_cached_silver_view(event, 'series')
        self.assertEqual('computed', result['headers']['X-Data-Cache'])
        self.assertEqual(4, json.loads(result['body'])['series'][0]['v'])

    def test_missing_silver_negative_cache_expires_and_does_not_mask_other_errors(self):
        event = {'queryStringParameters': {'instrument': 'BC-MA200'}}
        with mock.patch.object(api.time, 'time', return_value=100):
            self.assertEqual(404, api.get_cached_silver_view(event, 'series')['statusCode'])
        with mock.patch.object(api.time, 'time', return_value=120), mock.patch.object(self.s3, 'head_object') as head:
            self.assertEqual(404, api.get_cached_silver_view(event, 'series')['statusCode']); head.assert_not_called()
        with mock.patch.object(api.time, 'time', return_value=161), mock.patch.object(self.s3, 'head_object', wraps=self.s3.head_object) as head:
            self.assertEqual(404, api.get_cached_silver_view(event, 'series')['statusCode']); head.assert_called_once()

    def test_request_metrics_never_log_query_strings_keys_or_user_identity(self):
        event = {'rawPath': '/air-quality/v1/summary', 'queryStringParameters': {'view': 'weather', 'token': 'private-token'},
                 'headers': {'x-api-key': 'private-key', 'authorization': 'private-login'}}
        with mock.patch.object(api, '_dispatch_request', return_value=api.response(200, {})), self.assertLogs('dashboard.requests', level='INFO') as captured:
            api.lambda_handler(event, None)
        logged = ' '.join(captured.output)
        self.assertIn('dashboard_request', logged)
        self.assertNotIn('private-', logged)
