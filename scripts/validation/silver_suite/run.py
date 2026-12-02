"""Bounded local-only orchestrator. No application or AWS mutations."""
import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
import sys
import uuid

HERE=Path(__file__).resolve().parent;ROOT=HERE.parents[2]


def main():
    p=argparse.ArgumentParser();p.add_argument('--output',type=Path,required=True);p.add_argument('--skip-prepare',action='store_true')
    p.add_argument('--groups',nargs='+',choices=['ingestion','api','recovery'],default=['ingestion','api','recovery']);p.add_argument('--cases',nargs='+')
    p.add_argument('--sizes',type=int,nargs='+',default=[2000000,10000000]);p.add_argument('--samples',type=int,default=3);p.add_argument('--max-seconds',type=int,default=1200);p.add_argument('--fixture-seconds',type=int,default=600)
    a=p.parse_args();a.output=a.output.resolve();a.output.mkdir(parents=True,exist_ok=True)
    if any(n not in [2000000,10000000,20000000] for n in a.sizes):raise ValueError('Only 2M/10M/20M fixtures are supported')
    if not 1<=a.samples<=5:raise ValueError('Samples must be between one and five')
    if not 1<=a.fixture_seconds<=900:raise ValueError('Fixture ceiling is 900 seconds')
    if a.max_seconds>1800:raise ValueError('Hard suite ceiling is 30 minutes')
    if shutil.disk_usage(a.output).free<4*1024**3:raise RuntimeError('At least 4 GiB free local disk required')
    started=time.monotonic();resources=[];network='silver-suite-'+uuid.uuid4().hex[:10];manifest={'limits':{
        'max_seconds':a.max_seconds,'aws_spend_usd':0,'max_api_vus':4,'api_stage_seconds':10,
        'api_workers':4,'request_budget_per_worker':250,'memory_mib':1024,'tmp_mib':512,
        'ingestion_timeout_seconds':300,'api_timeout_seconds':30,'fixture_timeout_seconds':a.fixture_seconds,
        'api_runtime':'python3.11','ingestion_runtime':'python3.12','cpu':'1 vCPU per container (Lambda CPU share not exactly reproduced)'},
        'results':[],'no_production_access':True}
    def call(cmd,timeout=300,log=None,background=False):
        remaining=a.max_seconds-(time.monotonic()-started)
        if remaining<1:raise TimeoutError('Suite wall-clock budget exhausted')
        if background:
            handle=open(log,'w');process=subprocess.Popen(cmd,stdout=handle,stderr=subprocess.STDOUT);handle.close();return process
        if log:
            with Path(log).open('w') as handle:
                result=subprocess.run(cmd,stdout=handle,stderr=subprocess.STDOUT,text=True,timeout=min(timeout,remaining))
            if result.returncode:print(Path(log).read_text()[-2500:],flush=True)
        else:
            result=subprocess.run(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=min(timeout,remaining))
            if result.returncode:print(result.stdout[-2500:],flush=True)
        return result.returncode
    def docker(command,runtime='3.12',network_name='none',name=None,alias=None,background=False,log=None):
        cmd=['docker','run','--rm','--platform','linux/amd64','--network',network_name,'--memory','1g','--memory-swap','1g','--cpus','1',
             '--tmpfs','/tmp:rw,size=512m','--entrypoint',f'/var/lang/bin/python{runtime}',
             '-v',f'{ROOT}:/work:ro','-v',f'{a.output}:/suite-data','-w','/work/scripts/validation/silver_suite']
        name=name or network+'-job-'+uuid.uuid4().hex[:8]
        resources.append(('container',name))
        cmd+=['--name',name]
        if network_name!='none':cmd+=['--network-alias',alias or name]
        return call(cmd+['public.ecr.aws/lambda/python:'+runtime]+command,timeout=a.fixture_seconds+30 if command[0]=='-c' else 310,background=background,log=log)
    def clone(size,name):
        target=a.output/'runs'/name;target.mkdir(parents=True,exist_ok=True)
        with sqlite3.connect(a.output/str(size)/'catalog.sqlite') as source,sqlite3.connect(target/'catalog.sqlite') as dest:source.backup(dest)
        shutil.copyfile(a.output/str(size)/'blobs-path.txt',target/'blobs-path.txt')
        return '/suite-data/runs/'+name
    def case(group,size,name,repeat=None):
        label=f'{group}-{size}-{name}'+('' if repeat is None else f'-r{repeat}');store=clone(size,label);result=a.output/(label+'.json')
        result.unlink(missing_ok=True)
        command=['cases.py',group,'--store',store,'--case',name,'--output','/suite-data/'+result.name,
                 '--repro',f'python scripts/validation/silver_suite/run.py --output {a.output} --skip-prepare --groups {group} --sizes {size} --cases {name} --samples 1 --max-seconds 120']
        code=docker(command,log=a.output/(label+'.log'))
        if result.exists() and code==0:value=json.loads(result.read_text())
        else:value={'group':group,'case':name,'historical_rows':size,'status':'fail','failure':f'Container exited {code}; see {label}.log'}
        manifest['results'].append(value);print(json.dumps({'completed':label,'failure':value.get('failure'),'seconds':value.get('seconds')}),flush=True)
        (a.output/'suite-results.json').write_text(json.dumps(manifest,indent=2))
    try:
        if not a.skip_prepare:
            code=docker(['-c',f'from fixtures import prepare; prepare("/suite-data",{tuple(a.sizes)!r},seconds={a.fixture_seconds})'],log=a.output/'fixture.log')
            if code:raise RuntimeError('Fixture preparation failed; see fixture.log')
        for size in a.sizes:
            if not (a.output/str(size)/'catalog.sqlite').exists():raise RuntimeError(f'Missing {size} fixture; run preparation first')
            if 'ingestion' in a.groups:
                for name in ['normal30','normal300','large10000','reconnect7d','duplicate100','late30dates','corrupt_columns','corrupt_timestamp','corrupt_truncated']:
                    if a.cases and name not in a.cases:continue
                    for repeat in range(a.samples if not name.startswith('corrupt_') else 1):
                        case('ingestion',size,name,repeat)
        if 'ingestion' in a.groups and (not a.cases or 'all_active' in a.cases):
            gate=a.output/'gates'/network;gate.mkdir(parents=True,exist_ok=True)
            active=[]
            for instrument in ['BC-MA200','CO2-LICOR','NEPH-PM25','NO2-CAPS','SMPS']:
                label='all-active-'+instrument;store=clone(a.sizes[0],label)
                (a.output/(label+'.json')).unlink(missing_ok=True)
                command=['cases.py','ingestion','--store',store,'--case','all_active','--instrument',instrument,
                         '--output','/suite-data/'+label+'.json','--gate','/suite-data/gates/'+network]
                process=docker(command,background=True,log=a.output/(label+'.log'))
                active.append((label,process))
            barrier_deadline=time.monotonic()+20
            while time.monotonic()<barrier_deadline:
                if all((gate/(label.removeprefix('all-active-')+'.ready')).exists() or process.poll() is not None for label,process in active):break
                time.sleep(.1)
            (gate/'go').write_text('release')
            for label,process in active:
                try:process.wait(timeout=min(300,max(1,a.max_seconds-(time.monotonic()-started))))
                except subprocess.TimeoutExpired:process.kill();process.wait()
                path=a.output/(label+'.json')
                value=json.loads(path.read_text()) if path.exists() else {'group':'ingestion','case':label,'failure':'Concurrent probe did not produce a result; see log.'}
                manifest['results'].append(value)
                print(json.dumps({'completed':label,'failure':value.get('failure')}),flush=True)
        if 'recovery' in a.groups:
            for name in ['interrupted_publication','gold_failure','duplicate_invocation','overlapping_writers','s3_temporary_errors','missing_partition','corrupt_manifest','disk_exhaustion','query_during_update']:
                if not a.cases or name in a.cases:case('recovery',a.sizes[0],name)
        if 'api' in a.groups:
            if call(['docker','network','create','--internal',network]):raise RuntimeError('Could not create isolated test network')
            resources.append(('network',network))
            (a.output/'k6-summary.json').unlink(missing_ok=True)
            for i in range(4):
                alias='api-'+str(i);name=network+'-'+alias;store=clone(max(a.sizes),alias)
                process=docker(['http_api.py','--store',store,'--name',alias,'--output',f'/suite-data/api-{i}.jsonl'],
                    runtime='3.11',network_name=network,name=name,alias=alias,background=True,log=a.output/f'api-{i}.log')
            time.sleep(3)
            resources.append(('container',network+'-k6'))
            code=call(['docker','run','--rm','--name',network+'-k6','--network',network,'--memory','512m','--cpus','1','--user','0',
                      '-v',f'{HERE}/api.k6.js:/test.js:ro','-v',f'{a.output}:/results',
                      'grafana/k6:0.57.0','run','/test.js'],timeout=210,log=a.output/'k6.log')
            manifest['api_exit_code']=code
            manifest['k6_summary']='k6-summary.json'
    except Exception as exc:
        manifest['budget_or_harness_failure']=repr(exc);print(repr(exc),flush=True)
    finally:
        for kind,name in reversed(resources):
            subprocess.run(['docker','rm','-f',name] if kind=='container' else ['docker','network','rm',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
        manifest['total_seconds']=time.monotonic()-started
        (a.output/'suite-results.json').write_text(json.dumps(manifest,indent=2))
    if manifest.get('budget_or_harness_failure') or manifest.get('api_exit_code',0) or any(v.get('failure') or v.get('correctness') is False for v in manifest['results']):
        raise SystemExit(1)


if __name__=='__main__':main()
