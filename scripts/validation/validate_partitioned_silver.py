"""Offline real-BC parity replay; no AWS clients or network are allowed.

Uses the previously captured CSV/inputs and full-rebuild reference outputs.
Run in the Lambda Linux x86-64 image; see docs/PARTITIONED_SILVER.md.
"""
import argparse
import contextlib
import csv
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import resource
import sqlite3
import sys
import tempfile
import time
import types
from datetime import datetime, timezone
from unittest import mock


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    sys.modules[name] = value
    spec.loader.exec_module(value)
    return value


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--legacy-validation', type=Path, required=True)
    p.add_argument('--fixtures', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    import boto3
    boto3.client = lambda *args, **kwargs: types.SimpleNamespace()
    import lambda_api as api
    import partitioned_silver as ps
    builder = module('partitioned_validation_builder', root/'lambda/silver_builder.py')
    helper = module('partitioned_previous_validation', a.legacy_validation/'check.py')
    oracle = module('partitioned_legacy_api', a.legacy_validation/'oracle/lambda_api.py')
    oracle.SILVER_VIEW_CODE_VERSION = api.SILVER_VIEW_CODE_VERSION
    a.output.mkdir(parents=True, exist_ok=True)

    class DiskS3(helper.DiskS3):
        def generate_presigned_url(self, *args, **kw):
            return 'https://offline.invalid/export'
        def upload_fileobj(self, Fileobj, Bucket, Key, ExtraArgs=None):
            return self.put_object(Bucket=Bucket, Key=Key, Body=Fileobj, **(ExtraArgs or {}))

    seed = json.loads((a.legacy_validation/'seed.json').read_text())
    objects = {}
    for key, v in seed.items():
        if '/bronze/' in key:
            v = dict(v)
            v['path'] = str(a.legacy_validation/'inputs'/Path(v['path']).name)
            v['LastModified'] = datetime.fromisoformat(v['LastModified'])
            objects[key] = v
    instrument = 'BC-MA200'
    legacy_key = instrument+'/silver/'+instrument+'_data.csv'
    baseline = a.legacy_validation/'baseline.csv'
    objects[legacy_key] = {'Key': legacy_key, 'path': str(baseline), 'Size': baseline.stat().st_size,
        'ETag': '"'+hashlib.md5(baseline.read_bytes()).hexdigest()+'"', 'LastModified': datetime(2026,11,26,tzinfo=timezone.utc)}
    os.environ['SILVER_LAYOUT'] = ps.LAYOUT
    storage = DiskS3(a.output/'baseline', objects)
    builder.s3_client = api.s3_client = storage
    started = time.monotonic()
    bootstrap = builder.build_instrument(instrument)
    assert bootstrap['unique'] == 206879, bootstrap
    baseline_objects = dict(storage.objects)
    report = {'environment': 'Linux x86-64 Lambda Python 3.12, network disabled, file-backed S3',
              'bootstrap': bootstrap, 'bootstrap_seconds': time.monotonic()-started, 'cases': []}
    fixtures = json.loads((a.fixtures/'cases.json').read_text())
    for case in ('new', 'late'):
        storage = DiskS3(a.output/case, baseline_objects)
        fixture = fixtures[case]
        obj = dict(fixture['obj'])
        obj['LastModified'] = datetime.fromisoformat(obj['LastModified'])
        obj['path'] = str(a.fixtures/(case+'.txt'))
        storage.objects[obj['Key']] = obj
        builder.s3_client = api.s3_client = storage
        before, _ = ps.load(api, instrument)
        started = time.monotonic()
        result = builder.build_instrument(instrument)
        elapsed = time.monotonic()-started
        ingestion_gets, ingestion_puts = list(storage.gets), list(storage.puts)
        snapshot, etag = ps.load(api, instrument)
        assert result['unique'] == 206909 and result['incoming_rows'] == 30, result
        assert [k for k in ingestion_gets if '/bronze/' in k] == [fixture['key']]
        affected = set(result['affected_dates'])
        for date in set(before['partitions']) - affected:
            assert before['partitions'][date] == snapshot['partitions'][date]
        for key in ingestion_gets:
            if '/silver/date=' in key:
                assert key.split('/silver/date=')[1].split('/')[0] in affected, key
        assert not any('/_observations/' in v['key'] or v['key'].startswith('_observations/') or v['key'].endswith('_data.csv') for v in ingestion_puts)
        expected_csv = a.legacy_validation/('expected.csv' if case=='new' else 'expected-late.csv')
        with tempfile.TemporaryDirectory() as directory:
            db = sqlite3.connect(directory+'/oracle.sqlite')
            db.execute('CREATE TABLE rows(stamp TEXT,row_key TEXT PRIMARY KEY,raw TEXT)')
            def reference_rows():
                with expected_csv.open() as handle:
                    columns = api.split_fields(next(handle).rstrip('\n'))
                    assert columns == snapshot['columns']
                    for line in handle:
                        raw = line.rstrip('\n')
                        fields = oracle.split_fields(raw)
                        moment = oracle.datetime_for_record(instrument, columns, fields, oracle.column_index(columns))
                        key = oracle.make_row_key(instrument, oracle.record_timestamp(instrument, columns, fields, oracle.column_index(columns)), raw)
                        yield moment.replace(tzinfo=timezone.utc).isoformat(), key, raw
            db.executemany('INSERT INTO rows VALUES(?,?,?)', reference_rows())
            db.execute('CREATE INDEX ordered ON rows(stamp,row_key)')
            expected = iter(db.execute('SELECT stamp,row_key,raw FROM rows ORDER BY stamp,row_key'))
            count = 0
            for record in ps.records(api, snapshot):
                assert tuple(record[:3]) == next(expected), ('dataset parity', case, count)
                count += 1
            assert next(expected, None) is None and count == 206909
            # Existing review semantics are compared using the same real rows.
            stamp, key, raw = db.execute('SELECT stamp,row_key,raw FROM rows ORDER BY stamp,row_key LIMIT 1').fetchone()
            reviews = ([{'id':'validation-flag','row_key':key,'status':'active','reason':'parity'}],
                       [{'id':'validation-correction','row_key':key,'status':'active','corrected_values':{'IR BCc':'123.4'}}])
            api_queries = 0
            with mock.patch.object(api, 'read_review_objects', side_effect=lambda i,k,**kw:reviews[0 if k=='flags' else 1]):
                for order in ('asc', 'desc'):
                    response = api.get_observation_page({'queryStringParameters': {'instrument': instrument,'order':order,'limit':25}})
                    assert response['statusCode']==200, response
                    value = json.loads(response['body'])
                    expected_page=[]
                    for stamp0,key0,raw0 in db.execute('SELECT stamp,row_key,raw FROM rows ORDER BY stamp '+order+',row_key '+order+' LIMIT 25'):
                        fields=oracle.split_fields(raw0)
                        expected_page.append(oracle.annotated_silver_record(instrument,snapshot['columns'],fields,None,raw0,
                            oracle.record_timestamp(instrument,snapshot['columns'],fields,oracle.column_index(snapshot['columns'])),
                            oracle.datetime_for_compare(stamp0),*reviews))
                    assert value['rows']==expected_page, ('annotation/API parity',case,order)
                    assert bool(value['next_cursor'])
                    api_queries+=1
            # Existing full-history Gold and the exact partial-bucket fallback.
            oracle.s3_client = DiskS3(a.output/(case+'-oracle'), {legacy_key:{**objects[legacy_key], 'path':str(expected_csv)}})
            for params in ({'instrument':instrument},{'instrument':instrument,'measurement':'IR BCc','bucket_minutes':'1',
                'start':stamp,'end':(oracle.datetime_for_compare(stamp)+oracle.timedelta(hours=2)).isoformat()}):
                expected_response=oracle.get_series({'queryStringParameters':params})
                actual_response=ps.series(api,{'queryStringParameters':params})
                assert actual_response['statusCode']==expected_response['statusCode']==200,(case,actual_response)
                assert json.loads(actual_response['body'])==json.loads(expected_response['body']),('aggregation parity',case,params)
                api_queries+=1
            # Public CSV export: compare columns, rows and all metadata fields.
            params={'instrument':instrument,'start':stamp,'end':(oracle.datetime_for_compare(stamp)+oracle.timedelta(hours=2)).isoformat()}
            with mock.patch.object(api,'export_flag_exclusions',return_value=({key},set())),mock.patch.object(oracle,'export_flag_exclusions',return_value=({key},set())):
                actual=ps.export_csv(api,{'queryStringParameters':params})
                expected_export=oracle.get_observations_export({'queryStringParameters':params})
            assert actual['statusCode']==expected_export['statusCode']==200,(actual,expected_export)
            actual_meta=json.loads(actual['body']);expected_meta=json.loads(expected_export['body'])
            for name in expected_meta:
                if name!='url':assert actual_meta[name]==expected_meta[name],('export metadata',case,name,actual_meta[name],expected_meta[name])
            actual_path=Path(storage.objects[next(v['key'] for v in reversed(storage.puts) if '/exports/' in v['key'])]['path'])
            ref_store=oracle.s3_client
            expected_path=Path(ref_store.objects[next(v['key'] for v in reversed(ref_store.puts) if '/exports/' in v['key'])]['path'])
            with actual_path.open() as f,expected_path.open() as g:
                assert next(f)==next(g)
                assert sorted(f)==sorted(g),('CSV values',case)
            db.close()
        retry=builder.build_instrument(instrument)
        assert retry['skipped_unchanged'] and retry['bronze_reads']==0
        report['cases'].append({'case':case,'result':result,'seconds':elapsed,'all_observations_compared':count,
            'api_queries_compared':api_queries,'public_csv_export_parity':True,'flags_corrections_parity':True,
            'unrelated_partitions_read_or_rewritten':False,'unchanged_retry_passed':True,
            'canonical_chunks_written':sum('/silver/date=' in v['key'] for v in ingestion_puts),
            'peak_rss_mib_process':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024})
        (a.output/'result.json').write_text(json.dumps(report,indent=2))
        print(json.dumps(report['cases'][-1]),flush=True)
    print('REAL_BC_PARTITIONED_PARITY_PASSED',flush=True)


if __name__=='__main__':
    main()
