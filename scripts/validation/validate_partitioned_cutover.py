"""Real frozen-data compatibility and authenticated local export validation.

No production clients, credentials, research-key changes or live deployments.
Uses the existing Moto test dependency and actual key authentication/usage code.
"""
import argparse
import csv
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from unittest import mock

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'scripts/validation/silver_suite'))
from common import modules,DiskS3


def authenticated_exports(api,ps,store,instrument,expected,columns,report):
    import boto3
    from moto import mock_aws
    spec=importlib.util.spec_from_file_location('cutover_research',ROOT/'research_exports.py')
    research=importlib.util.module_from_spec(spec);spec.loader.exec_module(research)
    api.s3_client=store
    research.EXPORT_BUCKET='isolated-cutover-research-only'
    with mock_aws():
        ddb=boto3.Session(region_name='us-west-2',aws_access_key_id='testing',aws_secret_access_key='testing').client('dynamodb')
        for table,key in [(api.API_KEYS_TABLE,'key_id'),(api.RATE_LIMITS_TABLE,'counter_id')]:
            ddb.create_table(TableName=table,BillingMode='PAY_PER_REQUEST',KeySchema=[{'AttributeName':key,'KeyType':'HASH'}],AttributeDefinitions=[{'AttributeName':key,'AttributeType':'S'}])
        api.dynamodb_client=ddb;api.API_KEY_HASH_PEPPER='isolated-cutover-test-only'
        key='aqk_0123456789abcdef_'+'C'*43
        item={'key_id':{'S':'0123456789abcdef'},'key_hash':{'S':api.key_hash(key)},'email':{'S':'cutover-test@example.org'},
              'research_subject':{'S':'isolated-approved-subject'},'status':{'S':'ACTIVE'},'scopes':{'SS':['research:export']}}
        ddb.put_item(TableName=api.API_KEYS_TABLE,Item=item)
        identity={'Username':'cutover-test','Enabled':True,'UserAttributes':[{'Name':k,'Value':v} for k,v in {
            'sub':'isolated-approved-subject','email':'cutover-test@example.org','email_verified':'true'}.items()]}
        research.cognito=mock.Mock();research.cognito.admin_get_user.return_value=identity
        research.cognito.admin_list_groups_for_user.return_value={'Groups':[{'GroupName':'ResearchExporter'}]}
        research.lambda_client=mock.Mock();research.lambda_client.invoke.return_value={'StatusCode':202}
        def event(path,method='GET',body=None,credential=key):
            value={'rawPath':'/air-quality/v1/keyed/research'+path,'headers':{'x-api-key':credential},
                'requestContext':{'http':{'method':method},'requestId':str(time.time_ns())}}
            if body is not None:value['body']=json.dumps(body)
            return value
        assert research.lambda_handler(event('/access',credential=''),None)['statusCode']==401
        assert research.lambda_handler(event('/access',credential=key[:-1]+'D'),None)['statusCode']==403
        assert research.lambda_handler(event('/access'),None)['statusCode']==200
        first=expected.execute('SELECT row_key,raw,stamp FROM rows ORDER BY stamp,row_key LIMIT 1').fetchone()
        flag={'id':'cutover-flag','row_key':first[0],'status':'active','reason':'isolated parity check'}
        correction={'id':'cutover-correction','row_key':first[0],'status':'active','corrected_values':{columns[-1]:'test annotation only'}}
        store.put_object(Bucket='test',Key=f'{instrument}/flags/isolated-cutover.json',Body=json.dumps(flag))
        store.put_object(Bucket='test',Key=f'{instrument}/corrections/isolated-cutover.json',Body=json.dumps(correction))
        results=[]
        for include in [False,True]:
            response=research.lambda_handler(event('/exports','POST',{'instrument':instrument,'include_flagged':include}),None)
            assert response['statusCode']==202,response
            job_id=json.loads(response['body'])['job_id'];job=research.get_item(job_id)
            assert job['requested_via_key']=='0123456789abcdef'
            answer=research.worker_handler({'dataset_id':job['dataset_id']},None)
            assert answer['state']=='READY',answer
            download=research.lambda_handler(event('/exports/'+job_id+'/download'),None)
            assert download['statusCode']==200,download
            assert download['headers']['X-API-Usage-Recorded']=='yes'
            dataset=research.get_item(job['dataset_id']);meta=dataset['result']
            response=store.get_object(Bucket=research.EXPORT_BUCKET,Key=meta['object_key'])
            count=flagged=corrected=0
            with gzip.GzipFile(fileobj=response['Body']) as zipped,io.TextIOWrapper(zipped,encoding='utf-8',newline='') as text:
                reader=csv.DictReader(text)
                assert reader.fieldnames==columns+research.ANNOTATIONS
                for row in reader:
                    original=expected.execute('SELECT raw FROM rows WHERE row_key=?',(row['_research_row_key'],)).fetchone()
                    assert original is not None
                    fields=api.split_fields(original[0])
                    assert [row[c] for c in columns]==fields,'Research observation values changed'
                    flags=json.loads(row['_research_flags']);corrections=json.loads(row['_research_corrections'])
                    flagged+=bool(flags);corrected+=bool(corrections);count+=1
                    if row['_research_row_key']==first[0]:
                        assert include and flags==[flag] and corrections==[correction]
                        assert row['_research_status']=='corrected'
            response['Body'].close()
            expected_count=expected.execute('SELECT count(*) FROM rows').fetchone()[0]-(not include)
            assert count==expected_count==meta['rows']
            assert flagged==int(include) and corrected==int(include)
            results.append({'include_flagged':include,'rows':count,'flags':flagged,'corrections':corrected,'columns_preserved':True,'usage_recorded':True})
        ddb.put_item(TableName=api.API_KEYS_TABLE,Item={**item,'status':{'S':'REVOKED'}})
        assert research.lambda_handler(event('/access'),None)['statusCode']==403
        report['authenticated_research_exports']={'environment':'isolated Moto identity/key/rate tables; actual authentication, ownership, worker and usage code; no live AWS gateway claim',
            'missing_key_denied':True,'wrong_key_denied':True,'revoked_key_denied':True,'exports':results}


def main():
    p=argparse.ArgumentParser();p.add_argument('--evaluation',type=Path,required=True);p.add_argument('--instrument',required=True)
    p.add_argument('--output',type=Path,required=True);a=p.parse_args();a.output.mkdir(parents=True,exist_ok=True)
    api,ps,builder=modules();instrument=a.instrument;report={'instrument':instrument,'passed':False,'architecture':'unchanged'}
    store=DiskS3(a.output/'store');api.s3_client=builder.s3_client=store
    try:
        if instrument=='BC-MA200':
            base=a.evaluation/'csv-streaming-check';seed=json.loads((base/'seed.json').read_text())
            objects={key:v for key,v in seed.items() if '/bronze/' in key}
            files={key:base/'inputs'/Path(v['path']).name for key,v in objects.items()}
            csv_path=base/'baseline.csv';reference={'rows':206879,'duplicates':105327,'mismatches':0}
            opener=lambda:csv_path.open()
        else:
            base=a.evaluation/'historical'/instrument;capture=json.loads((base/'input_manifest.json').read_text())
            objects={key:capture['objects'][key] for key in capture['bronze_keys']}
            input_root=base
            if not (base/'inputs').exists() and (base/'inputs.tar.gz').exists():
                import tarfile
                input_root=a.output/'captured-inputs';input_root.mkdir(parents=True,exist_ok=True)
                with tarfile.open(base/'inputs.tar.gz') as archive:archive.extractall(input_root,filter='data')
            files={key:input_root/'inputs'/capture['files'][key]['file'] for key in objects}
            oracle=a.evaluation/'instrument-validation'/instrument
            reference=json.loads((oracle/'oracle.json').read_text())
            opener=lambda:gzip.open(oracle/'oracle.csv.gz','rt')
        with opener() as f:header=next(f).rstrip('\r\n')
        store.put_object(Bucket='test',Key=f'{instrument}/silver/{instrument}_data.csv',Body=header+'\n')
        for key,obj in objects.items():
            path=files[key];assert path.exists() and path.stat().st_size==obj['Size'],str(path)
            store.db.execute('INSERT OR REPLACE INTO objects VALUES(?,?,?,?,?)',(key,str(path),obj['ETag'],obj['Size'],str(obj['LastModified'])))
        result=builder.build_instrument(instrument);report['build']=result
        snapshot,etag=ps.load(api,instrument);columns=snapshot['columns']
        assert snapshot['totals']['unique']==reference['rows'] and snapshot['totals']['duplicates']==reference['duplicates'],(result,reference['rows'])
        with tempfile.TemporaryDirectory(prefix='cutover-compatibility-') as directory:
            db=sqlite3.connect(directory+'/expected.sqlite');db.execute('PRAGMA cache_size=-8192')
            db.execute('CREATE TABLE rows(row_key TEXT PRIMARY KEY,raw TEXT,stamp TEXT)')
            def original_rows():
                with opener() as handle:
                    assert api.split_fields(next(handle).rstrip('\r\n'))==columns
                    for line in handle:
                        raw=line.rstrip('\r\n');fields=api.split_fields(raw)
                        moment=api.datetime_for_record(instrument,columns,fields,api.column_index(columns))
                        assert moment is not None,'Legacy accepted row has no UTC observation date'
                        key=api.make_row_key(instrument,api.record_timestamp(instrument,columns,fields,api.column_index(columns)),raw)
                        yield key,raw,moment.replace(tzinfo=timezone.utc).isoformat()
            db.executemany('INSERT INTO rows VALUES(?,?,?)',original_rows());db.commit()
            count=0
            for stamp,key,raw,owners in ps.records(api,snapshot):
                expected=db.execute('SELECT raw,stamp FROM rows WHERE row_key=?',(key,)).fetchone()
                assert expected==(raw,stamp),(instrument,'value/identity mismatch',key)
                count+=1
            assert count==reference['rows'];report['observations_compared']=count
            if 'series' in reference:
                expected=json.loads(reference['series']['body'])
                response=ps.series(api,{'queryStringParameters':{'instrument':instrument}})
                assert response['statusCode']==200,response
                assert json.loads(response['body'])==expected,'Gold/API aggregation differs from frozen legacy oracle'
                report['gold_api_parity']=True
            response=ps.observations(api,{'queryStringParameters':{'instrument':instrument,'limit':25,'order':'desc'}})
            assert response['statusCode']==200,response
            rows=json.loads(response['body'])['rows']
            assert rows and all(row['source_index'] is None for row in rows)
            assert [(row['timestamp_iso'],row['row_key']) for row in rows]==sorted([(row['timestamp_iso'],row['row_key']) for row in rows],reverse=True)
            from scripts.aws.partitioned_manifest_recovery import backup
            report['manifest_backup']=backup(api,instrument,a.output/'manifest-backup')
            authenticated_exports(api,ps,store,instrument,db,columns,report)
            db.close()
        report['passed']=True
    except Exception as exc:
        report['error']=type(exc).__name__+': '+str(exc)
    finally:
        (a.output/'result.json').write_text(json.dumps(report,indent=2));print(json.dumps(report),flush=True)
        if not report['passed']:raise SystemExit(1)


if __name__=='__main__':main()
