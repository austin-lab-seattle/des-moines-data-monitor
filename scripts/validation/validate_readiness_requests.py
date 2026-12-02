"""Bounded offline production/candidate query comparison on existing real artifacts.

No AWS clients, backfills or production writes. Linux runtime/container limits
are supplied by the caller. Reuses the existing disk S3 and captured oracles.
"""
import argparse
import collections
import csv
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import resource
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'scripts/validation/silver_suite'), str(ROOT)]
from common import modules, DiskS3
INSTRUMENTS = ['BC-MA200','CO2-LICOR','NEPH-PM25','NO2-CAPS','SMPS']


def prepare(a):
    api, ps, _ = modules()
    report = {}
    for instrument in INSTRUMENTS:
        output = a.output/instrument
        output.mkdir(parents=True, exist_ok=True)
        store_dir = output/'store'
        store_dir.mkdir(exist_ok=True)
        # Existing objects remain read-only inputs; new fixture objects stay here.
        with sqlite3.connect(f'file:{a.captured/instrument}/store/catalog.sqlite?mode=ro', uri=True) as source:
            with sqlite3.connect(store_dir/'catalog.sqlite') as destination:
                source.backup(destination)
        store = DiskS3(store_dir)
        api.s3_client = store
        if instrument == 'NO2-CAPS':
            snapshot = json.loads((a.captured/instrument/'manifest-size-analysis/no2.reconstructed.json').read_text())
        else:
            snapshot, _ = ps.load(api, instrument, writer=True)
        original_lines = {k:ps.source_metadata(api,instrument,s) for k,s in snapshot['sources'].items()}
        ps.preserve_source_metadata(api, instrument, snapshot['sources'])
        assert all(ps.source_metadata(api,instrument,s)==original_lines[k] for k,s in snapshot['sources'].items())
        snapshot['metadata'] = snapshot['metadata'].split('# --- header / preamble lines from bronze ---\n')[0]+'# --- header / preamble lines from bronze ---\n'
        # Test fixture is republished for this source release after independent
        # observation parity; production still requires its actual bootstrap.
        snapshot['reader_version'] = api.SILVER_VIEW_CODE_VERSION
        raw = json.dumps(snapshot, ensure_ascii=False, separators=(',',':')).encode()
        assert len(raw) <= ps.MANIFEST_LIMIT
        etag=store.put_object(Bucket='test',Key=ps.manifest_key(instrument),Body=raw)['ETag']
        ps.write_refresh(api,instrument,{'status':'ready','manifest_etag':etag})
        # Pick a populated historical UTC day, not an empty recent interval.
        date = max(snapshot['partitions'], key=lambda d:snapshot['partitions'][d]['statistics']['rows'])
        part=snapshot['partitions'][date]
        gold=json.loads(gzip.decompress(store.get_object(Bucket='test',Key=part['gold']['key'])['Body'].read()))
        measurement=api.GOLD_MEASUREMENTS[instrument][0]
        point=next(p for p in gold['hourly'][measurement]['payload']['series'] if p['n']>1)
        start=api.datetime_for_compare(point['t']);end=start+api.timedelta(hours=2)
        queries={
            'gold':{'instrument':instrument,'measurement':measurement,'bucket_minutes':'60','start':start.isoformat(),'end':end.isoformat()},
            'partial':{'instrument':instrument,'measurement':measurement,'bucket_minutes':'60','start':(start+api.timedelta(seconds=7)).isoformat(),'end':(end-api.timedelta(seconds=7)).isoformat()},
            'zoom5':{'instrument':instrument,'measurement':measurement,'bucket_minutes':'5','start':start.isoformat(),'end':end.isoformat()},
        }
        for query in queries.values():
            for field in ('start','end'):
                query[field] += 'Z'  # Selected instants above are naive UTC.
        # API end is inclusive: a sample exactly at the next hour would require
        # a partial extra bucket and correctly force fallback.
        queries['gold']['end']=(end-api.timedelta(microseconds=1)).isoformat()+'Z'
        queries['quarter']={**queries['gold'],'bucket_minutes':'15'}
        if instrument=='SMPS':
            first_sample=ps.datetime.fromisoformat(gold['hourly'][measurement]['bounds'][point['t']][0])
            queries['partial']['start']=(first_sample+api.timedelta(seconds=1)).isoformat()+'Z'
        (output/'queries.json').write_text(json.dumps(queries))
        # Oracle CSV supplies both the baseline S3 object and an independent,
        # small exact-window reference. Only metadata from the candidate is used
        # to select the interval; expected observation values come from legacy.
        if instrument=='BC-MA200':
            legacy=a.evaluation/'csv-streaming-check/baseline.csv'
            reference=json.loads((a.evaluation/'bc-gold-oracle.json').read_text())['hourly'][measurement]
        else:
            legacy=output/'legacy.csv'
            with gzip.open(a.evaluation/'instrument-validation'/instrument/'oracle.csv.gz','rb') as source,legacy.open('wb') as target:
                shutil.copyfileobj(source,target,256*1024)
            reference={'payload':json.loads(json.loads((a.evaluation/'instrument-validation'/instrument/'oracle.json').read_text())['series']['body'])}
        md5=hashlib.md5()
        with legacy.open('rb') as f:
            for data in iter(lambda:f.read(256*1024),b''):md5.update(data)
        silver_etag='"'+md5.hexdigest()+'"'
        # Pin legacy Gold payload from its already validated legacy oracle.
        bounds={}
        for p in snapshot['partitions'].values():
            material=json.loads(gzip.decompress(store.get_object(Bucket='test',Key=p['gold']['key'])['Body'].read()))
            bounds.update(material['hourly'][measurement]['bounds'])
        baseline_report=json.loads((a.baseline/'gold-audit.json').read_text())
        baseline_version=baseline_report['functions']['aq-dashboard-api']['reader']
        fixture={'version':baseline_version,'instrument_id':instrument,'silver_etag':silver_etag,'default':measurement,
                 'metrics':{measurement:{'payload':reference['payload'],'bounds':bounds}}}
        store.put_object(Bucket='test',Key=f'_gold/v1/{instrument}/hourly.json.gz',Body=gzip.compress(json.dumps(fixture).encode()))
        store.db.execute('INSERT OR REPLACE INTO objects VALUES(?,?,?,?,?)',
            (f'{instrument}/silver/{instrument}_data.csv',str(legacy),silver_etag,legacy.stat().st_size,'2026-11-30T00:00:00+00:00'))
        with legacy.open(newline='') as f,(output/'window.csv').open('w',newline='') as target:
            header=next(f);target.write(header);columns=api.split_fields(header.rstrip('\r\n'));index=api.column_index(columns)
            for line in f:
                raw_row=line.rstrip('\r\n');moment=api.datetime_for_record(instrument,columns,api.split_fields(raw_row),index)
                if moment is not None and start<=moment<=end:target.write(line)
        report[instrument]={'manifest_bytes':len(raw),'rows':snapshot['totals']['unique'],'source_metadata_preserved':True,'queries':queries}
        store.close()
        print(json.dumps({'prepared':instrument,**report[instrument]}),flush=True)
    (a.output/'prepared.json').write_text(json.dumps(report,indent=2))


class Deadline(BaseException):
    pass


def worker(a):
    import boto3
    boto3.client=lambda *args,**kwargs:None
    if a.implementation=='baseline':
        sys.path.insert(0,str(a.baseline/'aq-dashboard-api'))
        import lambda_api as api
        ps=None
    else:
        api,ps,_=modules()
    store=DiskS3(a.output/a.instrument/'store');api.s3_client=store
    queries=json.loads((a.output/a.instrument/'queries.json').read_text());params=queries[a.case]
    # A fresh process per request avoids warm-cache/RSS contamination.
    event={'queryStringParameters':params}
    def expired(*_):raise Deadline()
    signal.signal(signal.SIGALRM,expired)
    result={};started=time.perf_counter();signal.setitimer(signal.ITIMER_REAL,30)
    try:
        answer=api.get_cached_silver_view(event,'series') if ps is None else ps.series(api,event)
        result.update(status=answer['statusCode'],cache=answer.get('headers',{}).get('X-Data-Cache'))
        if answer['statusCode']==200:
            body=json.loads(answer['body']);result['payload']=body
        else:result['body']=answer['body']
    except Deadline:
        result.update(status=504,error='Local 30-second production API deadline exceeded')
    except Exception as exc:result.update(status=500,error=type(exc).__name__+': '+str(exc))
    finally:
        signal.setitimer(signal.ITIMER_REAL,0)
        # /proc resets at exec; ru_maxrss can retain a fork parent's high-water
        # mark, which would inflate the small Gold request measurements.
        memory = dict(line.split(':',1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
        result.update(instrument=a.instrument,implementation=a.implementation,case=a.case,
            duration_seconds=time.perf_counter()-started,peak_rss_mib=int(memory['VmHWM'].split()[0])/1024,
            s3=store.metrics,read_dates=sorted(store.read_dates))
    # Independent exact reference runs AFTER measured request/RSS capture.
    if result['status']==200:
        with (a.output/a.instrument/'window.csv').open('rb') as f:
            expected=json.loads(api.get_series(event,silver_text=f)['body'])
        actual=result.pop('payload');keys=['instrument_id','measurement','bucket_minutes','aggregation','series','plotted_rows']
        result['science_parity']=all(actual[k]==expected[k] for k in keys)
        if not result['science_parity']:result['different_fields']=[k for k in keys if actual[k]!=expected[k]]
    dest=a.output/(a.instrument+'-'+a.implementation+'-'+a.case+'.json');dest.write_text(json.dumps(result,indent=2));print(json.dumps(result),flush=True)


def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=['prepare','worker','run'])
    p.add_argument('--evaluation',type=Path,default=Path('/evaluation'));p.add_argument('--captured',type=Path,default=Path('/results'))
    p.add_argument('--baseline',type=Path,default=Path('/readiness'));p.add_argument('--output',type=Path,default=Path('/readiness/requests'))
    p.add_argument('--instrument',choices=INSTRUMENTS);p.add_argument('--implementation',choices=['baseline','candidate']);p.add_argument('--case',choices=['gold','quarter','partial','zoom5']);a=p.parse_args();a.output.mkdir(exist_ok=True,parents=True)
    if a.action=='prepare':prepare(a)
    elif a.action=='worker':worker(a)
    else:
        for i in INSTRUMENTS:
            for implementation in ['baseline','candidate']:
                for case in (['gold','quarter','partial','zoom5'] if implementation=='candidate' else ['gold','partial','zoom5']):
                    command=[sys.executable,__file__,'worker','--instrument',i,'--implementation',implementation,'--case',case,'--baseline',str(a.baseline),'--output',str(a.output)]
                    subprocess.run(command,check=True,timeout=90)

if __name__=='__main__':main()
