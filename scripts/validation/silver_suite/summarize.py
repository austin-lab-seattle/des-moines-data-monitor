"""Aggregate all retained case artifacts, without hiding failed assertions."""
import argparse
import collections
import json
from pathlib import Path
from common import percentile


def attempts(value):
    yield value
    observed=value.get('observed',{})
    if observed.get('child_metrics'):yield observed['child_metrics']
    for writer in observed.get('writer_metrics',[]):yield writer.get('metrics',{})


def object_bytes(values,name):
    return sum(a.get('s3',{}).get(name,0) for v in values for a in attempts(v))


def date_counts(values,name):
    return sorted({len(set(d for a in attempts(v) for d in a.get(name,[]))) for v in values})


def summarize(root):
    root=Path(root);cases=[];groups=collections.defaultdict(list);failures=[]
    for path in root.glob('*.json'):
        try:value=json.loads(path.read_text())
        except Exception:continue
        if value.get('group') not in {'ingestion','recovery'}:continue
        value['artifact']=path.name;cases.append(value)
        groups[(value['group'],value.get('historical_rows'),value['case'],value.get('instrument'))].append(value)
        if value.get('failure') or value.get('correctness') is False:failures.append(value)
    rows=[]
    for (group,size,case,instrument),values in sorted(groups.items(),key=lambda x:str(x[0])):
        samples=[t for v in values for t in v.get('durations_seconds',[v.get('seconds')]) if t is not None]
        rows.append({'group':group,'case':case,'instrument':instrument,'historical_rows':size,'sample_count':len(samples),
            'latency_seconds':{'p50':percentile(samples,50),'p95':percentile(samples,95),'p99':percentile(samples,99)},
            'peak_rss_mib':max((max(v.get('peak_rss_mib',0),v.get('observed',{}).get('child_metrics',{}).get('peak_rss_mib',0),
                *[w.get('metrics',{}).get('peak_rss_mib',0) for w in v.get('observed',{}).get('writer_metrics',[])]) for v in values),default=0),
            's3_object_bytes_read':object_bytes(values,'bytes_read'),
            's3_object_bytes_written':object_bytes(values,'bytes_written'),
            'listing_bytes_estimate':object_bytes(values,'listing_bytes'),
            'partition_counts_read':date_counts(values,'partitions_read'),
            'partition_counts_written':date_counts(values,'partitions_written'),
            'failed_cases':sum(bool(v.get('failure')) or v.get('correctness') is False for v in values),
            'invocation_error_rates':[v.get('error_rate') for v in values],
            'correctness':all(v.get('correctness') is True for v in values)})
    api_events=[]
    for path in root.glob('api-*.jsonl'):
        for line in path.read_text().splitlines():
            try:api_events.append(json.loads(line))
            except Exception:pass
    api_summary={}
    for path in {v['path'] for v in api_events}:
        values=[v for v in api_events if v['path']==path];times=[v['seconds'] for v in values]
        api_summary[path]={'requests':len(values),'p50_seconds':percentile(times,50),'p95_seconds':percentile(times,95),'p99_seconds':percentile(times,99),
            'http_error_rate':sum(v['status']>=400 for v in values)/len(values),
            'peak_rss_mib':max(v.get('peak_rss_mib',0) for v in values),
            's3_object_bytes_read':sum(v['s3']['bytes_read'] for v in values),'s3_object_bytes_written':sum(v['s3']['bytes_written'] for v in values),
            'partition_counts_read':sorted({len(v['partitions_read']) for v in values})}
    k6 = json.loads((root/'k6-summary.json').read_text()) if (root/'k6-summary.json').exists() else {}
    operations = {}
    for name, metric in k6.get('metrics', {}).items():
        if name.startswith('operation_latency_ms{'):
            operation = name.split('operation:')[1].rstrip('}')
            operations[operation] = metric.get('values', {})
            operations[operation]['count'] = k6['metrics'].get('operations{operation:'+operation+'}', {}).get('values',{}).get('count',operations[operation].get('count'))
    result={'api_k6_operation_latency_ms':operations,'case_results':rows,'api_server_results':api_summary,
            'failures':[{'case':v['case'],'group':v['group'],'failure':v.get('failure'),'artifact':v['artifact'],'repro':v.get('repro')} for v in failures],
            'limitations':['Local S3 simulator: no real S3 network latency, SDK retries, IAM, or API Gateway behavior.',
                '20M is optional and not part of the initial 2M/10M run.','Tail percentiles with few samples are descriptive only.',
                'CPU is capped at one vCPU; Lambda CPU entitlement is not exactly reproduced.',
                'Historical canonical observations are materialized; historical Bronze is strict read-forbidden metadata only.',
                'Actual tmpfs exhaustion is tested during SQLite staging; not every possible write boundary is covered.']}
    (root/'summary.json').write_text(json.dumps(result,indent=2));print(json.dumps(result,indent=2))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('output');a=p.parse_args();summarize(a.output)
