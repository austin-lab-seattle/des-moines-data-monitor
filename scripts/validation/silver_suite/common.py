"""Test-only disk S3 adapter, adapted from the existing BC DiskS3 utility.

SQLite metadata plus immutable local blobs make conditional writes atomic across
processes. No AWS client or production credentials are created.
"""
import contextlib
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

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
ANCHOR = datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc)
HEADER = 'Serial number,Datum ID,Date / time local,Timezone offset (mins),UV BC1,Blue BC1,Green BC1,Red BC1,IR BC1,IR BCc,Status'
INSTRUMENT = 'BC-MA200'


def modules():
    import boto3
    boto3.client = lambda *a, **kw: types.SimpleNamespace()
    import lambda_api as api
    import partitioned_silver as ps
    spec = importlib.util.spec_from_file_location('suite_builder', ROOT/'lambda/silver_builder.py')
    builder = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = builder
    spec.loader.exec_module(builder)
    api.BUCKET = builder.BUCKET = 'offline-silver-suite-only'
    os.environ['SILVER_LAYOUT'] = ps.LAYOUT
    import public_data_policy
    public_data_policy.now_utc = lambda: ANCHOR
    return api, ps, builder


class CountedBody:
    def __init__(self, file, metrics):
        self.file, self.metrics = file, metrics
    def read(self, size=-1):
        data = self.file.read(size)
        self.metrics['bytes_read'] += len(data)
        return data
    def close(self):
        self.file.close()


class DiskS3:
    def __init__(self, directory, blobs=None):
        from botocore.exceptions import ClientError
        self.error_class = ClientError
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.blobs = Path(blobs) if blobs else self.directory/'blobs'
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.directory/'catalog.sqlite', timeout=20, isolation_level=None)
        self.db.execute('CREATE TABLE IF NOT EXISTS objects(key TEXT PRIMARY KEY,path TEXT,etag TEXT,size INTEGER,modified TEXT)')
        self.exceptions = types.SimpleNamespace(NoSuchKey=ClientError)
        self.hook = None
        self.server_name = 'api-0'
        self.reset()
    def reset(self):
        self.metrics = dict(bytes_read=0, bytes_written=0, gets=0, puts=0, lists=0, listing_bytes=0, errors=0)
        self.read_dates, self.written_dates = set(), set()
    def error(self, code, operation):
        self.metrics['errors'] += 1
        return self.error_class({'Error': {'Code': code}}, operation)
    def event(self, op, key):
        if self.hook:
            self.hook(op, key)
    def _row(self, key):
        value = self.db.execute('SELECT key,path,etag,size,modified FROM objects WHERE key=?',(key,)).fetchone()
        if value is None:
            raise self.error('NoSuchKey','GetObject')
        return value
    def head_object(self, Bucket, Key):
        self.event('head', Key)
        key,path,etag,size,modified = self._row(Key)
        return dict(Key=key,ETag=etag,ContentLength=size,Size=size,LastModified=datetime.fromisoformat(modified))
    def get_object(self, Bucket, Key, IfMatch=None, **kw):
        self.event('get',Key)
        self.metrics['gets'] += 1
        key,path,etag,size,modified = self._row(Key)
        if IfMatch is not None and etag != IfMatch:
            raise self.error('PreconditionFailed','GetObject')
        if path is None:
            raise AssertionError('Unexpected historical Bronze read; fixture only materializes canonical historical observations: '+Key)
        if '/silver/date=' in key:
            self.read_dates.add(key.split('/silver/date=')[1].split('/')[0])
        return dict(ETag=etag,ContentLength=size,Body=CountedBody(open(path,'rb'),self.metrics))
    def put_object(self, Bucket, Key, Body, IfMatch=None, IfNoneMatch=None, **kw):
        self.event('put',Key)
        self.metrics['puts'] += 1
        stream = Body if hasattr(Body,'read') else io.BytesIO(Body.encode() if isinstance(Body,str) else Body)
        h,m,n = hashlib.sha256(),hashlib.md5(),0
        fd,path = tempfile.mkstemp(dir=self.blobs,prefix='pending-')
        try:
            with os.fdopen(fd,'wb') as f:
                for data in iter(lambda:stream.read(256*1024),b''):
                    f.write(data);h.update(data);m.update(data);n+=len(data)
            etag='"'+m.hexdigest()+'"'
            target=self.blobs/h.hexdigest()
            self.db.execute('BEGIN IMMEDIATE')
            current=self.db.execute('SELECT etag FROM objects WHERE key=?',(Key,)).fetchone()
            if IfMatch is not None and (current is None or current[0]!=IfMatch) or IfNoneMatch=='*' and current is not None:
                raise self.error('PreconditionFailed','PutObject')
            if not target.exists():os.replace(path,target)
            self.db.execute('INSERT OR REPLACE INTO objects VALUES(?,?,?,?,?)',
                (Key,str(target),etag,n,ANCHOR.isoformat()))
            self.db.execute('COMMIT')
            self.metrics['bytes_written']+=n
            if '/silver/date=' in Key:self.written_dates.add(Key.split('/silver/date=')[1].split('/')[0])
            return {'ETag':etag}
        except BaseException:
            if self.db.in_transaction:self.db.execute('ROLLBACK')
            raise
        finally:
            Path(path).unlink(missing_ok=True)
    def get_paginator(self,name):
        assert name=='list_objects_v2'
        return self
    def paginate(self,Bucket,Prefix):
        self.event('list',Prefix)
        self.metrics['lists']+=1
        cursor=self.db.execute('SELECT key,etag,size,modified FROM objects WHERE key>=? AND key<? ORDER BY key',(Prefix,Prefix+'\uffff'))
        while True:
            rows=cursor.fetchmany(1000)
            if not rows:break
            values=[dict(Key=k,ETag=e,Size=n,LastModified=datetime.fromisoformat(t)) for k,e,n,t in rows]
            self.metrics['listing_bytes']+=len(json.dumps(values,default=str).encode())
            yield {'Contents':values}
    def delete_test_object(self,key):
        self.db.execute('DELETE FROM objects WHERE key=?',(key,))
    def generate_presigned_url(self,operation,Params,ExpiresIn):
        from urllib.parse import quote
        return f'http://{self.server_name}:8080/download?key='+quote(Params['Key'],safe='')
    def upload_fileobj(self,Fileobj,Bucket,Key,ExtraArgs=None):
        return self.put_object(Bucket=Bucket,Key=Key,Body=Fileobj,**(ExtraArgs or {}))
    def clone(self,target):
        target=Path(target);target.mkdir(parents=True,exist_ok=True)
        with sqlite3.connect(target/'catalog.sqlite') as dest:self.db.backup(dest)
        (target/'blobs-path.txt').write_text(str(self.blobs))
    def close(self):self.db.close()


def open_store(directory):
    directory=Path(directory)
    pointer=directory/'blobs-path.txt'
    return DiskS3(directory,Path(pointer.read_text()) if pointer.exists() else None)


def row(day,i,variant=0,second=None):
    from datetime import timedelta
    moment=datetime.fromisoformat(day)+timedelta(seconds=(i*20 if second is None else second))
    return f'MA200-0063,{i},{moment.isoformat()},0,{100+i+variant},{200+i},{300+i},{400+i},{500+i},{600+i+variant},0'


def batch(store,name,rows,instrument=INSTRUMENT,header=HEADER):
    key=f'{instrument}/bronze/year=2026/month=11/{name}__batch_20261130T235959.txt'
    store.put_object(Bucket='test',Key=key,Body=header+'\n'+'\n'.join(rows)+'\n')
    return key


def stats(store,start,correct,**extra):
    return dict(seconds=time.monotonic()-start,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
                s3=dict(store.metrics),partitions_read=sorted(store.read_dates),partitions_written=sorted(store.written_dates),
                correctness=correct,**extra)


def percentile(values,p):
    if not values:return None
    values=sorted(values);i=(len(values)-1)*p/100;lo=int(i);hi=min(lo+1,len(values)-1)
    return values[lo]+(values[hi]-values[lo])*(i-lo)
