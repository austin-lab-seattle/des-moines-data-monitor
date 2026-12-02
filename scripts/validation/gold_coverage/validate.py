"""Real retained-Silver Gold validation. All writes go to a local DiskS3 overlay."""
import argparse,base64,contextlib,csv,hashlib,importlib.util,io,json,os,resource,sqlite3,sys,time
from datetime import datetime,timedelta,timezone
from pathlib import Path
ROOT=Path(__file__).resolve().parents[3];sys.path[:0]=[str(ROOT),str(ROOT/'scripts/validation/silver_suite'),str(ROOT/'tests')]
from common import DiskS3

def main():
 p=argparse.ArgumentParser();p.add_argument('--output',type=Path,required=True);a=p.parse_args();a.output.mkdir(parents=True,exist_ok=True);os.chmod(a.output,0o700)
 import boto3
 from scripts.aws.deploy_research_exports import session
 origin=session('/Users/pavankumar_s/Desktop/DEOHS/des-moines-data-monitor/aws_creds.json').client('s3')
 factory=boto3.client;boto3.client=lambda *a,**k:None
 try:
  import lambda_api as api,partitioned_silver as ps,public_data_policy as policy
 finally:boto3.client=factory
 os.environ['SILVER_LAYOUT']=ps.LAYOUT;api.BUCKET='offline-gold-validation';api.PUBLIC_API_KEY_REQUIRED=False
 prior=Path('/Users/pavankumar_s/Desktop/DEOHS/production-cutover-pagination-20261201T211518Z/request-investigation/retained-manifests')
 captures=Path('/Users/pavankumar_s/Desktop/DEOHS/partitioned-silver-cutover-checks-20261130');scratch=Path('/private/tmp/claude-501/-Users-pavankumar-s-Desktop-DEOHS-des-moines-data-monitor/9f82c44d-2d3c-4de7-887b-f52c7920a3f2/scratchpad/data/s3')
 clock=datetime(2026,12,1,22,0,tzinfo=timezone.utc);policy.now_utc=lambda:clock
 report={'production_writes':0,'historical_bronze_reads':0,'instruments':{},'queries':[],'guard_seconds':25,'clock':clock.isoformat()}
 def save(): (a.output/'results.json').write_text(json.dumps(report,indent=2))
 stores={}
 for instrument in api.GOLD_MEASUREMENTS:
  store=DiskS3(a.output/instrument);stores[instrument]=store;api.s3_client=store
  manifest=json.loads((prior/(instrument+'.proposed-manifest.json')).read_text());raw=(prior/(instrument+'.proposed-manifest.json')).read_bytes()
  store.put_object(Bucket='offline',Key=ps.manifest_key(instrument),Body=raw)
  caches=[]
  dbpath=captures/instrument/'store/catalog.sqlite'
  if dbpath.exists():caches.append(sqlite3.connect('file:'+str(dbpath)+'?mode=ro',uri=True))
  original_get=store.get_object
  allowed={c['key'] for part in manifest['partitions'].values() for c in part['chunks']}
  def get(*,Bucket,Key,_store=store,_get=original_get,_allowed=allowed,_caches=caches,**kw):
   if '/bronze/' in Key:raise AssertionError('Historical Bronze read forbidden')
   try:return _get(Bucket=Bucket,Key=Key,**kw)
   except Exception as error:
    if Key not in _allowed:raise
    local=scratch/Key;found=None
    if local.exists():found=(str(local),'"'+hashlib.md5(local.read_bytes()).hexdigest()+'"',local.stat().st_size)
    for cache in _caches:
     if found:break
     row=cache.execute('SELECT path,etag,size FROM objects WHERE key=?',(Key,)).fetchone()
     if row and row[0] and Path(row[0]).exists():found=row
    if found:
     _store.db.execute('INSERT OR REPLACE INTO objects VALUES(?,?,?,?,?)',(Key,*found,clock.isoformat()))
    else:
     response=origin.get_object(Bucket='des-moines-data-pipeline-austinlab',Key=Key)
     try:_store.put_object(Bucket=Bucket,Key=Key,Body=response['Body'])
     finally:response['Body'].close()
    return _get(Bucket=Bucket,Key=Key,**kw)
  store.get_object=get
  exposed=[name for name in manifest['numeric_columns'] if api.is_measurement_column(name)]
  assert set(exposed)<=set(api.GOLD_MEASUREMENTS[instrument]),(instrument,'missing Gold')
  before_etag=store.head_object(Bucket='offline',Key=ps.manifest_key(instrument))['ETag'];started=time.perf_counter();result=ps.refresh_gold(api,instrument,expected_etag=before_etag,expected_reader=manifest['reader_version']);duration=time.perf_counter()-started
  current,etag=ps.load(api,instrument);assert current['sources']==manifest['sources'] and current['parse_state']==manifest['parse_state']
  assert all(current['partitions'][d]['chunks']==manifest['partitions'][d]['chunks'] for d in current['partitions'])
  sizes=[]
  import observation_index
  for date,part in current['partitions'].items():
   blob=store.get_object(Bucket='offline',Key=part['gold']['key'])['Body'].read();import gzip
   unpacked=gzip.decompress(blob);payload=json.loads(unpacked);assert len(unpacked)<=observation_index.MAX_BODY_BYTES
   assert (set(exposed)&set(current['columns']))<=set(payload['hourly'])
   sizes.append({'date':date,'compressed':len(blob),'uncompressed':len(unpacked)})
  report['instruments'][instrument]={'exposed_measurements':exposed,'refresh_seconds':duration,'refresh':result,'sizes':sizes,'retained_rows':current['totals']['unique'],'same_sources_and_parse_state':True,'all_Silver_chunks_retained':True};save();print(instrument,'Gold-only refresh PASS',len(exposed),'metrics',round(duration,2),'s',flush=True)
  # Actual blank-date chart window: next UTC hour minus 14 days; end is publicly clamped to now.
  start=clock.replace(minute=0,second=0,microsecond=0)-timedelta(days=14)+timedelta(hours=1);end=clock+timedelta(hours=1)-timedelta(microseconds=1)
  # The frontend defaultChartWindow uses next full hour even exactly on an hour.
  base={'instrument':instrument,'start':start.isoformat().replace('+00:00','Z'),'end':end.isoformat().replace('+00:00','Z')}
  bounded,denied=policy.restrict(api,{'queryStringParameters':base});assert not denied
  low=api.datetime_for_compare(bounded['queryStringParameters']['start']);high=api.datetime_for_compare(bounded['queryStringParameters']['end'])
  with ps.csv_source(api,current,low,high) as data:
   for measurement in exposed:
    q={**base,'measurement':measurement};t=time.perf_counter();answer=api.lambda_handler({'rawPath':api.API_ROUTES['timeseries'],'requestContext':{'http':{'method':'GET'}},'queryStringParameters':q},None);elapsed=time.perf_counter()-t;actual=json.loads(answer['body']);assert answer['statusCode']==200,answer;assert answer['headers']['X-Data-Cache']=='gold-partitioned',(instrument,measurement,answer)
    oracle=api.get_series({'queryStringParameters':{**bounded['queryStringParameters'],'measurement':measurement}},silver_text=data,numeric_override=current['numeric_columns']);expected=json.loads(oracle['body']);assert actual['series']==expected['series'] and actual['plotted_rows']==expected['plotted_rows'],(instrument,measurement,'Gold aggregation mismatch')
    report['queries'].append({'instrument':instrument,'measurement':measurement,'query':q,'bucket_minutes':60,'path':'gold-partitioned','seconds':elapsed,'points':len(actual['series']),'plotted_rows':actual['plotted_rows'],'correctness':True});save()
  print(instrument,'all default 14-day charts PASS',flush=True)
 # Keep open-store paths for bounded AWS fixture preparation, no production deployment.
 report['local_validation_complete']=True;report['peak_rss_mib']=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/(1048576 if sys.platform=='darwin' else 1024);save()
 for store in stores.values():store.close()
if __name__=='__main__':main()
