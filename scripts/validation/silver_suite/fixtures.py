"""Materialize synthetic canonical history once; never use production data."""
import copy
import gzip
import hashlib
import json
from pathlib import Path
import time
from datetime import timedelta
from common import modules,DiskS3,ANCHOR,INSTRUMENT,HEADER,row


def prepare(root,sizes=(2_000_000,10_000_000),seconds=600):
    api,ps,builder=modules();root=Path(root);root.mkdir(parents=True,exist_ok=True)
    store=DiskS3(root/'seed',root/'blobs');api.s3_client=builder.s3_client=store
    columns=HEADER.split(',');parts={};sources={};made=0;day_index=0;started=time.monotonic()
    state=builder.new_parse_state(INSTRUMENT);state.update(header=HEADER,expected_fields=len(columns),first_data_key='synthetic-history',header_at_first_row=True)
    context_id=hashlib.sha256(json.dumps(state,sort_keys=True).encode()).hexdigest()
    for target in sorted(sizes):
        while made<target:
            if time.monotonic()-started>seconds:raise TimeoutError('Fixture preparation duration budget exhausted')
            date=(ANCHOR-timedelta(days=day_index)).date().isoformat();n=min(4096,target-made)
            source=f'{INSTRUMENT}/bronze/year={date[:4]}/month={date[5:7]}/history_{date}__batch_20261130T000000.txt'
            records=[];raws=[];descriptors=[]
            for i in range(n):
                raw=row(date,i);fields=api.split_fields(raw)
                stamp=(api.datetime_for_record(INSTRUMENT,columns,fields,api.column_index(columns))).replace(tzinfo=ANCHOR.tzinfo).isoformat()
                key=api.make_row_key(INSTRUMENT,fields[2],raw)
                records.append([stamp,key,raw,[source]]);raws.append(raw)
                if len(records)==1024:
                    d=ps.put_blob(api,f'{INSTRUMENT}/silver/date={date}',records)
                    descriptors.append({**d,'count':len(records),'first':records[0][0],'last':records[-1][0]});records=[]
            if records:
                d=ps.put_blob(api,f'{INSTRUMENT}/silver/date={date}',records)
                descriptors.append({**d,'count':len(records),'first':records[0][0],'last':records[-1][0]})
            statistics=ps.statistics(api,columns,raws)
            hourly,quarter={},{}
            data=HEADER+'\n'+'\n'.join(raws)+'\n'
            default=json.loads(api.get_series({'queryStringParameters':{'instrument':INSTRUMENT}},silver_text=data,
                               materialized=hourly,quarter_hour=quarter)['body'])['measurement']
            gold=ps.put_blob(api,f'_gold/v1/{INSTRUMENT}/date={date}',{'default':default,'hourly':hourly,'quarter':quarter})
            parts[date]={'chunks':descriptors,'statistics':statistics,'gold':gold}
            etag='"'+hashlib.md5(data.encode()).hexdigest()+'"'
            store.db.execute('INSERT INTO objects VALUES(?,?,?,?,?)',(source,None,etag,len(data.encode()),ANCHOR.isoformat()))
            sources[source]={'etag':etag,'size':len(data.encode()),'modified':ANCHOR.isoformat(),'context':context_id,
                'dates':[date],'accepted':n,'raw_rows':n,'mismatches':0,'metadata':[HEADER],'included':True}
            made+=n;day_index+=1
            if day_index%100==0:print(json.dumps({'fixture_rows':made,'target':target,'seconds':round(time.monotonic()-started,1)}),flush=True)
        snapshot={'layout':ps.LAYOUT,'schema_version':1,'reader_version':api.SILVER_VIEW_CODE_VERSION,'instrument_id':INSTRUMENT,
            'columns':columns,'header':HEADER,'partitions':parts,'sources':sources,'contexts':{context_id:state},'parse_state':state,
            'numeric_columns':[c for c in columns if c in statistics['numeric']],'totals':{'unique':made,'total':made,'duplicates':0,'schema_mismatches':0},
            'metadata':'synthetic test fixture only','generated_at':ANCHOR.isoformat(),
            'inventory':{'id':INSTRUMENT,'name':INSTRUMENT,'bronzeSize':sum(s['size'] for s in sources.values()),
                         'bronzeRows':made,'silverRows':made,'lastUpdate':ANCHOR.isoformat()}}
        body=json.dumps(snapshot,separators=(',',':')).encode()
        if len(body)>ps.MANIFEST_LIMIT:raise ValueError(f'{target} rows: manifest exceeds application limit ({len(body)} bytes)')
        store.put_object(Bucket='test',Key=ps.manifest_key(INSTRUMENT),Body=body)
        store.clone(root/str(target))
        (root/str(target)/'fixture.json').write_text(json.dumps({'rows':made,'partitions':len(parts),'active_partition_rows':4096,
            'reader_version':api.SILVER_VIEW_CODE_VERSION,'manifest_bytes':len(body),'synthetic':True,
            'historical_bronze':'Version/listing metadata only; unexpected historical Bronze reads fail explicitly.'},indent=2))
        print(json.dumps({'fixture_ready':target,'dates':len(parts),'manifest_bytes':len(body),'seconds':time.monotonic()-started}),flush=True)
    store.close()
