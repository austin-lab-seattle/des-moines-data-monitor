"""Focused canonical publication, cursor and source mutation checks."""
import copy
import json
import os
import sys
import unittest
from unittest import mock
from datetime import datetime, timezone

import lambda_api as api
import partitioned_silver as ps
from test_silver_incremental import S3, row, BC_HEADER
from test_silver_builder import silver_builder as builder


class PartitionedSilverTests(unittest.TestCase):
    def setUp(self):
        self.s3 = S3()
        sys.modules[builder.__name__] = builder
        self.patch = mock.patch.dict(os.environ, SILVER_LAYOUT=ps.LAYOUT)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        for obj in (api, builder):
            patch = mock.patch.object(obj, 's3_client', self.s3)
            patch.start()
            self.addCleanup(patch.stop)
        self.s3.put_object(Bucket='local', Key='BC-MA200/silver/BC-MA200_data.csv', Body=BC_HEADER+'\n')
        self.put('a', [row('BC-MA200', 0), row('BC-MA200', 1)])
        builder.build_instrument('BC-MA200')

    def put(self, name, rows):
        key = f'BC-MA200/bronze/year=2026/month=11/{name}__batch_20261101T000000.txt'
        self.s3.put_object(Bucket='local', Key=key, Body=BC_HEADER+'\n'+'\n'.join(rows)+'\n')
        return key

    def event(self, **params):
        return {'queryStringParameters': {'instrument': 'BC-MA200', **params}}

    def test_retry_duplicates_and_changed_deleted_sources(self):
        key = self.put('b', [row('BC-MA200', 1), row('BC-MA200', 2)])
        result = builder.build_instrument('BC-MA200')
        self.assertEqual(3, result['unique'])
        self.assertEqual(1, result['duplicates'])
        before = copy.deepcopy(ps.load(api, 'BC-MA200')[0])
        self.assertTrue(builder.build_instrument('BC-MA200')['skipped_unchanged'])
        self.assertEqual(before, ps.load(api, 'BC-MA200')[0])
        self.put('b', [row('BC-MA200', 2, variant=1)])
        result = builder.build_instrument('BC-MA200')
        self.assertEqual(3, result['unique'])
        del self.s3.objects[key]
        self.assertEqual(2, builder.build_instrument('BC-MA200')['unique'])

    def test_keyset_cursor_and_legacy_cursor_rejection(self):
        first = api.get_observation_page(self.event(limit=1))
        self.assertEqual(200, first['statusCode'], first)
        value = json.loads(first['body'])
        self.assertIsNone(value['rows'][0]['source_index'])
        second = api.get_observation_page(self.event(limit=1, cursor=value['next_cursor']))
        self.assertEqual(200, second['statusCode'], second)
        self.assertNotEqual(value['rows'][0]['row_key'], json.loads(second['body'])['rows'][0]['row_key'])
        self.assertEqual(409, api.get_observation_page(self.event(cursor=1))['statusCode'])
        self.put('b', [row('BC-MA200', 3)])
        builder.build_instrument('BC-MA200')
        self.assertEqual(409, api.get_observation_page(self.event(limit=1, cursor=value['next_cursor']))['statusCode'])

    def test_failed_preparation_and_cas_leave_previous_snapshot_readable(self):
        old, etag = ps.load(api, 'BC-MA200')
        key = self.put('b', [row('BC-MA200', 3)])
        original = self.s3.put_object
        def fail(**kw):
            if kw['Key'] == ps.manifest_key('BC-MA200'):
                raise self.s3.error('PreconditionFailed', 'PutObject')
            return original(**kw)
        with mock.patch.object(self.s3, 'put_object', side_effect=fail):
            with self.assertRaises(Exception):
                builder.build_instrument('BC-MA200')
        self.assertEqual((old, etag), ps.load(api, 'BC-MA200'))
        self.assertEqual(200, api.get_observation_page(self.event())['statusCode'])
        self.assertEqual(3, builder.build_instrument('BC-MA200')['unique'])

    def test_corrupt_chunk_is_unavailable(self):
        snapshot, _ = ps.load(api, 'BC-MA200')
        item = next(iter(snapshot['partitions'].values()))['chunks'][0]
        self.s3.put_object(Bucket='local', Key=item['key'], Body=b'bad')
        self.assertEqual(503, api.get_observation_page(self.event())['statusCode'])

    def test_bounded_parser_matches_existing_parser_across_batches(self):
        text = BC_HEADER+'\n'+'\n'.join(row('BC-MA200', i) for i in range(8))+'\n'
        old_state = builder.new_parse_state('BC-MA200')
        old = list(builder.iter_consolidated_objects('BC-MA200', [('a', text)], old_state))
        state = builder.new_parse_state('BC-MA200')
        actual = list(builder.iter_consolidated_objects('BC-MA200', [('a', iter(text.splitlines()))], state, batch_size=2))
        self.assertEqual(old[0][1], [r for _, rows, _, _ in actual for r in rows])
        self.assertEqual(old[0][2], [r for _, _, metadata, _ in actual for r in metadata])
        self.assertEqual(old_state, state)

    def test_reader_version_change_fails_closed_until_republication(self):
        with mock.patch.object(api, 'SILVER_VIEW_CODE_VERSION', 'new-reader-version'):
            self.assertEqual(503, api.get_observation_page(self.event())['statusCode'])
            self.assertTrue(builder.build_instrument('BC-MA200')['written'])
            self.assertEqual(200, api.get_observation_page(self.event())['statusCode'])

    def test_research_worker_reads_canonical_snapshot_and_preserves_columns(self):
        import csv
        import gzip
        import io
        import importlib.util
        import time
        import types
        from pathlib import Path
        with mock.patch('boto3.client', return_value=types.SimpleNamespace()):
            spec = importlib.util.spec_from_file_location('partitioned_research_test', Path(__file__).parents[1]/'research_exports.py')
            worker = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(worker)
        api.s3_client = self.s3
        snapshot, etag = ps.research_manifest(api, 'BC-MA200')
        rows = list(ps.records(api, snapshot))
        flags = [{'id': 'flag-one', 'row_key': rows[0][1], 'status': 'active', 'reason': 'check'}]
        corrections = [{'id': 'correction-one', 'row_key': rows[0][1], 'status': 'active', 'corrected_values': {'IR BCc': '123'}}]
        reviews = [flags, corrections]
        revision = worker.hashlib.sha256(json.dumps(reviews, sort_keys=True).encode()).hexdigest()
        spec = {'instrument': 'BC-MA200', 'include_flagged': True, 'start': None, 'end': None,
                'source_etag': etag, 'reader_version': api.SILVER_VIEW_CODE_VERSION,
                'export_version': worker.EXPORT_VERSION, 'review_revision': revision}
        dataset_id = 'dataset#' + 'a'*64
        request_key = 'requests/offline-canonical.json'
        self.s3.put_object(Bucket='local', Key=request_key, Body=json.dumps({'spec': spec, 'manifest': snapshot, 'reviews': reviews}))
        dataset = {'kind': 'dataset', 'expires_at': time.time()+3600, 'state': 'PENDING',
                   'spec': spec, 'request_key': request_key}
        class Store:
            def get(self, key):
                return dataset
            def update(self, key, fields, expected_state):
                if dataset['state'] != expected_state:
                    raise AssertionError('Unexpected export transition')
                dataset.update(fields)
        worker.store = Store()
        self.s3.upload_fileobj = lambda Fileobj, Bucket, Key, ExtraArgs=None: self.s3.put_object(Bucket=Bucket,Key=Key,Body=Fileobj,**(ExtraArgs or {}))
        result = worker.worker_handler({'dataset_id': dataset_id}, None)
        self.assertEqual({'state':'READY','rows':2}, result)
        body = gzip.decompress(self.s3.objects[dataset['result']['object_key']]['Body']).decode()
        exported = list(csv.reader(io.StringIO(body)))
        self.assertEqual(snapshot['columns'] + worker.ANNOTATIONS, exported[0])
        for actual, (stamp, key, raw, _) in zip(exported[1:], rows):
            fields = api.split_fields(raw)
            row = api.annotated_silver_record('BC-MA200',snapshot['columns'],fields,None,raw,
                api.record_timestamp('BC-MA200',snapshot['columns'],fields,api.column_index(snapshot['columns'])),
                api.datetime_for_compare(stamp),flags,corrections)
            self.assertEqual(fields + [row['row_key'],row['timestamp_iso'],row['status'],
                json.dumps(worker.clean_annotations(row['flags']),ensure_ascii=False,separators=(',',':')),
                json.dumps(worker.clean_annotations(row['corrections']),ensure_ascii=False,separators=(',',':'))],actual)
