import http from 'k6/http';
import {check, sleep} from 'k6';
import {Trend, Rate, Counter} from 'k6/metrics';

const latency = new Trend('operation_latency_ms', true);
const operations = new Counter('operations');
const correctness = new Rate('correctness_failures');
const memory = new Trend('lambda_peak_rss_mib');
const reads = new Trend('s3_object_bytes_read');
const writes = new Trend('s3_object_bytes_written');
const types = ['dashboard','date_range','download_1d','download_7d','download_14d'];
const scenarios = {};
const thresholds = {http_req_failed:['rate<0.01'],correctness_failures:['rate==0']};
types.forEach((type,i) => {
  scenarios[type]={executor:'ramping-vus',exec:'operation',startTime:`${i*35}s`,
    startVUs:1,stages:[{duration:'10s',target:1},{duration:'10s',target:2},{duration:'10s',target:4}],
    gracefulRampDown:'1s',gracefulStop:'2s',env:{OPERATION:type}};
  thresholds[`operation_latency_ms{operation:${type}}`]=['p(95)<30000'];
  thresholds[`operations{operation:${type}}`]=['count>=1'];
});
export const options = {scenarios,thresholds,summaryTrendStats:['min','med','p(90)','p(95)','p(99)','max'],
  maxRedirects:0,noConnectionReuse:false};

function get(base,path,type){
  const r=http.get(base+path,{timeout:'32s',tags:{operation:type}});
  if(r.headers['X-Suite-Peak-Rss-Mib'])memory.add(Number(r.headers['X-Suite-Peak-Rss-Mib']),{operation:type});
  reads.add(Number(r.headers['X-Suite-S3-Read-Bytes']||0),{operation:type});
  writes.add(Number(r.headers['X-Suite-S3-Write-Bytes']||0),{operation:type});
  return r;
}
export function operation(){
  const type=__ENV.OPERATION;
  const base=`http://api-${(__VU-1)%4}:8080`;
  const started=Date.now();let ok=true;
  if(type==='dashboard'){
    for(const path of ['/summary','/observations?instrument=BC-MA200&limit=8&order=desc','/timeseries?instrument=BC-MA200']){
      const r=get(base,'/air-quality/v1'+path,type);
      ok=check(r,{'dashboard 200':r=>r.status===200})&&ok;
      if(r.status===200){const p=r.json();if(path.startsWith('/observations'))ok=p.rows.length===8&&p.rows[0].values['IR BCc']==='4695'&&p.rows.every(x=>x.row_key&&x.source_index===null)&&ok;
        if(path.startsWith('/timeseries'))ok=p.aggregation==='sample_mean'&&p.series.length>0&&p.series[0].v===689.5&&ok;}
    }
  }else if(type==='date_range'){
    const r=get(base,'/air-quality/v1/timeseries?instrument=BC-MA200&measurement=IR%20BCc&bucket_minutes=1&start=2026-11-30T00:00:00Z&end=2026-11-30T02:00:00Z',type);
    ok=r.status===200&&r.headers['X-Data-Cache']==='partitioned';
    if(ok){const p=r.json();ok=p.series.length===121&&p.series.reduce((n,x)=>n+x.n,0)===361&&p.series[0].v===601&&p.series[120].v===960;}
  }else{
    const days=Number(type.match(/\d+/)[0]);
    const start=new Date(Date.UTC(2026,11,1)-days*86400000).toISOString();
    const r=get(base,`/air-quality/v1/observations/export?instrument=BC-MA200&start=${start}&end=2026-11-30T23:59:59Z`,type);
    ok=r.status===200;
    if(ok){const meta=r.json();ok=meta.rows===days*4096&&meta.columns===11;
      const file=http.get(meta.url,{timeout:'32s',tags:{operation:type,download:'true'}});
      const lines=file.body.trimEnd().split('\n');
      ok=file.status===200&&lines.length===meta.rows+1&&new Set(lines.slice(1)).size===meta.rows&&ok;
      ok=lines.slice(1).every(line=>{const f=line.split(',');const i=Number(f[1]);
        return f.length===11&&f[0]==='MA200-0063'&&f[3]==='0'&&f[10]==='0'&&
          f.slice(4,10).every((v,j)=>Number(v)===(j+1)*100+i)&&f[2].slice(0,10)>=start.slice(0,10)&&f[2]<'2026-12-01';})&&ok;}
  }
  operations.add(1,{operation:type});correctness.add(!ok,{operation:type});latency.add(Date.now()-started,{operation:type});sleep(1);
}
export function handleSummary(data){return {'/results/k6-summary.json':JSON.stringify(data,null,2)};}
