"""Only ingestion and recovery groups; API load is driven separately by k6."""
import argparse
import copy
import errno
import json
import multiprocessing
import os
from pathlib import Path
import signal
import time
from datetime import timedelta
from common import modules,open_store,batch,row,stats,ANCHOR,INSTRUMENT,HEADER


def verify(api,ps,store,before,expected,dates):
    after,_=ps.load(api,INSTRUMENT)
    assert after['totals']['unique']==expected,(after['totals'],expected)
    for date,part in before['partitions'].items():
        if date not in dates:assert after['partitions'][date]==part,('unrelated partition changed',date)
    keys=set();count=0
    for date in dates:
        if date not in after['partitions']:continue
        for record in ps.records(api,{**after,'partitions':{date:after['partitions'][date]}}):
            assert record[1] not in keys
            keys.add(record[1]);count+=1
    assert not store.read_dates-set(dates),('unrelated partition read',store.read_dates-set(dates))
    return after


def write_result(output,value):
    output=Path(output);output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(value,indent=2));print(json.dumps(value),flush=True)


def all_active(a):
    api,ps,builder=modules()
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tests'))
    from test_silver_incremental import row as instrument_row,header_lines
    store=open_store(a.store);api.s3_client=builder.s3_client=store
    instrument=a.instrument
    raw='\n'.join(header_lines(instrument)+[instrument_row(instrument,i) for i in range(30)])+'\n'
    header,rows,*_=builder.consolidate(instrument,[('seed',raw)])
    header=builder.transform_silver(instrument,header,[])[0]
    if instrument!='BC-MA200':
        store.put_object(Bucket='test',Key=f'{instrument}/silver/{instrument}_data.csv',Body=header+'\n')
        batch(store,'seed',[],instrument,header_lines(instrument)[0])
        seed_key=f'{instrument}/bronze/year=2026/month=11/seed__batch_20261130T235959.txt'
        store.put_object(Bucket='test',Key=seed_key,Body=raw)
        builder.build_instrument(instrument)
    before,_=ps.load(api,instrument)
    batch(store,'z-active',[instrument_row(instrument,i) for i in range(30,330)],instrument,header_lines(instrument)[0])
    if a.gate:
        gate=Path(a.gate);gate.mkdir(parents=True,exist_ok=True);(gate/(instrument+'.ready')).write_text('ready')
        deadline=time.monotonic()+25
        while not (gate/'go').exists():
            if time.monotonic()>deadline:raise TimeoutError('Concurrent-instrument start barrier expired')
            time.sleep(.05)
    store.reset();started=time.monotonic();failure=None;result=None
    try:
        result=builder.build_instrument(instrument)
        assert result['unique']==before['totals']['unique']+300,result
    except Exception as exc:failure=repr(exc)
    write_result(a.output,stats(store,started,failure is None,group='ingestion',case='all_active',instrument=instrument,
                               result=result,failure=failure,error_rate=int(failure is not None)))


def ingestion(a):
    if a.case=='all_active':return all_active(a)
    api,ps,builder=modules();store=open_store(a.store);api.s3_client=builder.s3_client=store
    before,_=ps.load(api,INSTRUMENT);base=before['totals']['unique'];dates=set();n=0
    day=ANCHOR.date().isoformat()
    if a.case in ('normal30','normal300','large10000','duplicate100'):
        n={'normal30':30,'normal300':300,'large10000':10000,'duplicate100':30}[a.case]
        dates={day};values=[row(day,i,variant=777,second=i*7) for i in range(n)]
    elif a.case=='reconnect7d':
        values=[]
        for i in range(7):
            date=(ANCHOR-timedelta(days=i)).date().isoformat();dates.add(date)
            values.extend(row(date,j,variant=777,second=j*30) for j in range(2880))
        n=len(values)
    elif a.case=='late30dates':
        values=[]
        for i in range(30):
            date=(ANCHOR-timedelta(days=i+30)).date().isoformat();dates.add(date)
            values.extend(row(date,j,variant=777) for j in range(10))
        n=len(values)
    elif a.case.startswith('corrupt_'):
        values={'corrupt_columns':['MA200-0063,1,2026-11-30T00:00:00'],
                'corrupt_timestamp':[row(day,0).replace('2026-11-30T00:00:00','not-a-date')],
                'corrupt_truncated':[row(day,0)[:-10]+'"']}[a.case]
        n=0
    else:raise ValueError(a.case)
    batch(store,'z-suite-'+a.case,values)
    store.reset();started=time.monotonic();durations=[];error=None;result=None
    try:
        for _ in range(100 if a.case=='duplicate100' else a.repeats):
            tick=time.monotonic();result=builder.build_instrument(INSTRUMENT);durations.append(time.monotonic()-tick)
    except Exception as exc:error=type(exc).__name__+': '+str(exc)
    elapsed=time.monotonic()-started;measurement=stats(store,started,None)
    metrics=copy.deepcopy(store.metrics);read_dates=set(store.read_dates);written_dates=set(store.written_dates)
    correct=False;failure=None
    try:
        if a.case.startswith('corrupt_'):
            after,_=ps.load(api,INSTRUMENT)
            correct=after['totals']['unique']==base
            if error is None:
                failure='Corrupt input was checkpointed without an explicit rejection; inspect mismatch counters.'
        else:
            assert error is None,error
            verify(api,ps,store,before,base+n,dates);correct=True
            assert not read_dates-dates
            assert not written_dates-dates
    except Exception as exc:failure=repr(exc)
    write_result(a.output,dict(group='ingestion',case=a.case,historical_rows=base,incoming_rows=n,
        affected_partition_rows=4096,durations_seconds=durations,seconds=elapsed,peak_rss_mib=measurement['peak_rss_mib'],
        s3=metrics,partitions_read=sorted(read_dates),partitions_written=sorted(written_dates),
        error_rate=(1 if error else 0)/max(1,len(durations)),exception=error,correctness=correct,
        failure=failure,repro=a.repro))


def recovery(a):
    api,ps,builder=modules();store=open_store(a.store);api.s3_client=builder.s3_client=store
    before,etag=ps.load(api,INSTRUMENT);base=before['totals']['unique'];day=ANCHOR.date().isoformat()
    batch(store,'z-recovery-'+a.case,[row(day,i,variant=999) for i in range(30)])
    store.reset();started=time.monotonic();observed={};failure=None;error=None
    try:
        if a.case=='interrupted_publication':
            def child():
                local=open_store(a.store);api.s3_client=builder.s3_client=local
                prepared=[0]
                def hook(op,key):
                    if op=='put' and '/silver/date=' in key:prepared[0]+=1
                    if op=='put' and '/silver/date=' in key and prepared[0]==2:
                        (Path(a.store)/'interrupted-metrics.json').write_text(json.dumps(stats(local,time.monotonic(),True)))
                        os._exit(91)
                local.hook=hook;builder.build_instrument(INSTRUMENT)
            process=multiprocessing.get_context('fork').Process(target=child);process.start();process.join(30)
            if process.is_alive():process.kill();process.join()
            observed['child_exit']=process.exitcode;assert process.exitcode==91
            observed['child_metrics']=json.loads((Path(a.store)/'interrupted-metrics.json').read_text())
            assert ps.load(api,INSTRUMENT)[1]==etag
            builder.build_instrument(INSTRUMENT);verify(api,ps,store,before,base+30,{day})
        elif a.case=='gold_failure':
            def hook(op,key):
                if op=='put' and key.startswith('_gold/'):raise OSError('Injected Gold preparation failure')
            store.hook=hook
            try:builder.build_instrument(INSTRUMENT)
            except OSError:pass
            else:raise AssertionError('Expected Gold failure')
            store.hook=None;assert ps.load(api,INSTRUMENT)[1]==etag
            response=ps.series(api,{'queryStringParameters':{'instrument':INSTRUMENT}})
            assert response['statusCode']==200,response
            observed['previous_gold_readable']=True
            observed['freshness_indicated']=any(k.lower() in {'warning','x-data-freshness','x-data-stale'} for k in response.get('headers',{}))
            if not observed['freshness_indicated']:failure='Old Gold remains readable but API exposes no explicit freshness/degraded indicator.'
            builder.build_instrument(INSTRUMENT)
        elif a.case=='duplicate_invocation':
            builder.build_instrument(INSTRUMENT);result=builder.build_instrument(INSTRUMENT)
            assert result['skipped_unchanged'];verify(api,ps,store,before,base+30,{day})
        elif a.case=='overlapping_writers':
            ctx=multiprocessing.get_context('fork');ready=[ctx.Event(),ctx.Event()];release=ctx.Event()
            def writer(variant):
                local=open_store(a.store);api.s3_client=builder.s3_client=local
                def publication(op,key):
                    if op=='put' and key==ps.manifest_key(INSTRUMENT):
                        ready[variant].set()
                        if not release.wait(20):raise TimeoutError('Writer barrier expired')
                local.hook=publication
                try:builder.build_instrument(INSTRUMENT);status='committed'
                except Exception as exc:status=type(exc).__name__
                (Path(a.store)/('writer-'+str(variant)+'.json')).write_text(json.dumps({'status':status, 'metrics':stats(local,time.monotonic(),status=='committed')}))
            processes=[ctx.Process(target=writer,args=(i,)) for i in range(2)]
            processes[0].start();assert ready[0].wait(20),'First writer did not prepare'
            batch(store,'z-second-overlapping-batch',[row(day,i,variant=1001) for i in range(30)])
            processes[1].start();assert ready[1].wait(20),'Second writer did not prepare'
            release.set()
            for p in processes:
                p.join(30)
                if p.is_alive():p.kill();p.join()
            writer_results=[json.loads((Path(a.store)/f'writer-{i}.json').read_text()) for i in range(2)]
            observed['writer_metrics']=writer_results
            statuses=[value['status'] for value in writer_results]
            observed['writers']=statuses;assert statuses.count('committed')==1,statuses
            builder.build_instrument(INSTRUMENT)
            verify(api,ps,store,before,base+60,{day})
            assert builder.build_instrument(INSTRUMENT)['skipped_unchanged']
            observed['two_distinct_batches_preserved_after_retry']=True
        elif a.case=='s3_temporary_errors':
            calls=[0]
            def hook(op,key):
                if op=='get' and '/silver/date=' in key and calls[0]<1:
                    calls[0]+=1;raise store.error('SlowDown','GetObject')
            store.hook=hook
            try:builder.build_instrument(INSTRUMENT)
            except Exception:pass
            else:raise AssertionError('Fault did not trigger')
            store.hook=None;assert ps.load(api,INSTRUMENT)[1]==etag
            builder.build_instrument(INSTRUMENT);verify(api,ps,store,before,base+30,{day})
            observed['retry']='whole invocation; adapter has no automatic SDK retry simulation'
        elif a.case=='missing_partition':
            item=before['partitions'][day]['chunks'][0];store.delete_test_object(item['key'])
            response=ps.observations(api,{'queryStringParameters':{'instrument':INSTRUMENT,'order':'desc','limit':500,'start':day+'T00:00:00Z','end':day+'T05:00:00Z'}})
            assert response['statusCode']==503,response
            try:builder.build_instrument(INSTRUMENT)
            except Exception:pass
            else:raise AssertionError('Writer accepted missing referenced chunk')
            assert ps.load(api,INSTRUMENT)[1]==etag
            observed['detected']=True
        elif a.case=='corrupt_manifest':
            store.put_object(Bucket='test',Key=ps.manifest_key(INSTRUMENT),Body=b'{broken')
            assert ps.observations(api,{'queryStringParameters':{'instrument':INSTRUMENT}})['statusCode']==503
            try:builder.build_instrument(INSTRUMENT)
            except Exception:observed['automatic_recovery']=False
            else:observed['automatic_recovery']=True
            failure='Corruption is detected and fails closed; automatic manifest recovery is not implemented.'
        elif a.case=='disk_exhaustion':
            import tempfile
            ballast=Path('/tmp/suite-disk-ballast')
            free=os.statvfs('/tmp').f_bavail*os.statvfs('/tmp').f_frsize
            try:
                with ballast.open('wb') as handle:
                    remaining=max(0,free-128*1024)
                    block=b'x'*(1024*1024)
                    while remaining:
                        n=min(remaining,len(block));handle.write(block[:n]);remaining-=n
                try:builder.build_instrument(INSTRUMENT)
                except Exception as exc:
                    observed['disk_exception']=repr(exc)
                    assert 'full' in str(exc).lower() or 'space' in str(exc).lower(),repr(exc)
                else:raise AssertionError('Expected actual filesystem exhaustion')
            finally:ballast.unlink(missing_ok=True)
            assert ps.load(api,INSTRUMENT)[1]==etag
            builder.build_instrument(INSTRUMENT);verify(api,ps,store,before,base+30,{day})
            observed['fault']='Filled real 512 MiB tmpfs, leaving 128 KiB; SQLite staging exhausted the remaining space.'
        elif a.case=='query_during_update':
            observations=[]
            def hook(op,key):
                if op=='put' and (key.startswith('_gold/') or key==ps.manifest_key(INSTRUMENT)):
                    snap,_=ps.load(api,INSTRUMENT);observations.append(snap['totals']['unique'])
                    response=ps.observations(api,{'queryStringParameters':{'instrument':INSTRUMENT,'order':'desc','limit':8}})
                    assert response['statusCode']==200,response
            store.hook=hook;builder.build_instrument(INSTRUMENT);store.hook=None
            assert observations and set(observations)=={base},observations
            verify(api,ps,store,before,base+30,{day});observed['visible_counts_before_commit']=observations
        elif a.case=='reconnect7d':
            # Identical ingestion scenario belongs to this recovery checklist too.
            a.case='reconnect7d';return ingestion(a)
        else:raise ValueError(a.case)
    except Exception as exc:error=repr(exc);failure=error
    finally:store.hook=None
    write_result(a.output,stats(store,started,error is None,group='recovery',case=a.case,
        observed=observed,failure=failure,error_rate=int(error is not None),repro=a.repro,
        status='fail' if failure else 'pass'))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('group',choices=['ingestion','recovery']);parser.add_argument('--store',required=True)
    parser.add_argument('--case',required=True);parser.add_argument('--instrument',default=INSTRUMENT);parser.add_argument('--gate',default='');parser.add_argument('--output',required=True);parser.add_argument('--repeats',type=int,default=1);parser.add_argument('--repro',default='')
    args=parser.parse_args();signal.alarm(300)
    try:
        (ingestion if args.group=='ingestion' else recovery)(args)
    except Exception as exc:
        import resource
        write_result(args.output,{'group':args.group,'case':args.case,'instrument':args.instrument,
            'status':'fail','failure':repr(exc),'correctness':False,'error_rate':1,
            'peak_rss_mib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
            'stage':'setup or invocation before a normal result','repro':args.repro})
