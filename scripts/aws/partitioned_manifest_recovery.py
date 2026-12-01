"""Operator backup/verification/CAS restore of existing canonical manifests.

No AWS writes without restore --apply. Never deletes chunks or Bronze. Run from
the matching release checkout so reader-version and chunk validation agree.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def validate(api, value):
    import partitioned_silver as ps
    import observation_index as chunks
    instrument = value.get('instrument_id')
    if (not api.is_valid_instrument(instrument) or value.get('layout') != ps.LAYOUT
            or value.get('reader_version') != api.SILVER_VIEW_CODE_VERSION):
        raise ValueError('Backup does not match the selected instrument/reader release')
    total = 0
    for source in value['sources'].values():
        ps.source_metadata(api, instrument, source)
    for date, partition in sorted(value['partitions'].items()):
        count = 0
        for item in partition['chunks']:
            records = ps.read_chunk(api, instrument, date, {**item, '_columns': value['columns']})
            count += len(records)
        if count != partition['statistics']['rows']:
            raise ValueError('Partition row count differs from referenced chunks')
        total += count
        gold = partition['gold']
        if gold['key'] != f"_gold/v1/{instrument}/date={date}/{gold['digest']}.json.gz":
            raise ValueError('Invalid Gold reference')
        materialized = chunks.read_json(api, gold['key'], chunks.MAX_BODY_BYTES, gold['digest'])
        if not all(isinstance(materialized[k], dict) for k in ('hourly', 'quarter')):
            raise ValueError('Invalid Gold payload')
    if total != value['totals']['unique']:
        raise ValueError('Manifest total differs from referenced partitions')
    return total


def backup(api, instrument, directory):
    import partitioned_silver as ps
    key = ps.manifest_key(instrument)
    response = api.s3_client.get_object(Bucket=api.BUCKET, Key=key)
    try:
        raw = response['Body'].read(ps.MANIFEST_LIMIT+1)
    finally:
        response['Body'].close()
    if len(raw) > ps.MANIFEST_LIMIT:
        raise ValueError('Manifest exceeds reader limit')
    value = json.loads(raw)
    if value.get('instrument_id') != instrument:
        raise ValueError('Wrong manifest instrument')
    count = validate(api, value)
    # Check the same generation is still current after all reference reads.
    if api.s3_client.head_object(Bucket=api.BUCKET, Key=key)['ETag'] != response['ETag']:
        raise ValueError('Manifest changed during backup; pause writer and retry')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(raw).hexdigest()
    destination = directory/(instrument+'-'+digest+'.json')
    if destination.exists() and destination.read_bytes() != raw:
        raise ValueError('Backup destination changed unexpectedly')
    destination.write_bytes(raw)
    record = {'instrument': instrument, 'bucket': api.BUCKET, 'key': key,
        'sha256': digest, 'original_etag': response['ETag'], 'rows': count,
        'reader_version': value['reader_version'], 'file': destination.name,
        'headers': {k:response[k] for k in ['ContentType','CacheControl','Metadata'] if k in response}}
    (directory/(instrument+'-'+digest+'.backup.json')).write_text(json.dumps(record, indent=2))
    return record


def restore(api, record_path, expected_current_etag, *, apply=False, writer_drained=False):
    import partitioned_silver as ps
    if apply and not writer_drained:
        raise ValueError('Writer schedule must be paused and all invocations drained before restoration')
    path = Path(record_path)
    record = json.loads(path.read_text())
    instrument = record['instrument']
    if (record['bucket'] != api.BUCKET or record['key'] != ps.manifest_key(instrument)
            or record['reader_version'] != api.SILVER_VIEW_CODE_VERSION):
        raise ValueError('Wrong bucket, manifest key or reader release')
    raw = (path.parent/record['file']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != record['sha256']:
        raise ValueError('Backup bytes changed')
    value = json.loads(raw)
    count = validate(api, value)
    if count != record['rows']:
        raise ValueError('Backup row count changed')
    current = api.s3_client.head_object(Bucket=api.BUCKET, Key=record['key'])['ETag']
    if current != expected_current_etag:
        raise ValueError('Current manifest differs from the explicitly reviewed ETag')
    if not apply:
        return {'verified': True, 'rows': count, 'restored': False}
    result = api.s3_client.put_object(Bucket=api.BUCKET, Key=record['key'], Body=raw,
        IfMatch=expected_current_etag, **record['headers'])
    if result['ETag'] != record['original_etag']:
        raise ValueError('Restored ETag differs; keep maintenance active and inspect encryption/upload configuration')
    # No change to observation data, Gold objects, review annotations or Bronze.
    # Clear failed refresh visibility only for this restored generation.
    ps.write_refresh(api, instrument, {'status':'ready', 'manifest_etag':result['ETag'],
        'restored_from':record['sha256'], 'started_at':ps.datetime.now(ps.timezone.utc).isoformat()})
    return {'verified': True, 'rows': count, 'restored': True, 'etag': result['ETag']}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['backup','verify','restore'])
    p.add_argument('--aws-creds-file',required=True);p.add_argument('--expected-account',required=True)
    p.add_argument('--bucket',required=True);p.add_argument('--instrument',choices=['BC-MA200','CO2-LICOR','NEPH-PM25','NO2-CAPS','SMPS'])
    p.add_argument('--directory',type=Path);p.add_argument('--record',type=Path)
    p.add_argument('--expected-current-etag');p.add_argument('--apply',action='store_true')
    p.add_argument('--writer-drained',action='store_true');p.add_argument('--schedule-rule',default='silver-builder-daily')
    a=p.parse_args()
    import boto3
    from scripts.aws.deploy_research_exports import session
    aws=session(a.aws_creds_file)
    if aws.client('sts').get_caller_identity()['Account'] != a.expected_account:
        raise ValueError('Wrong AWS account')
    boto3.DEFAULT_SESSION=aws
    import lambda_api as api
    api.s3_client=aws.client('s3');api.BUCKET=a.bucket
    if a.action=='backup':
        if a.apply or not a.instrument or not a.directory:raise ValueError('backup requires instrument/directory and performs no AWS writes')
        print(json.dumps(backup(api,a.instrument,a.directory)))
    else:
        if not a.record or not a.expected_current_etag:raise ValueError('Explicit backup record and current ETag required')
        if a.action=='restore' and not a.apply:raise ValueError('Restoration requires explicit approval and --apply')
        if a.action=='restore':
            if not a.writer_drained or aws.client('events').describe_rule(Name=a.schedule_rule)['State']!='DISABLED':
                raise ValueError('Pause the writer schedule, drain all invocations, and pass --writer-drained')
        print(json.dumps(restore(api,a.record,a.expected_current_etag,apply=a.action=='restore' and a.apply,writer_drained=a.writer_drained)))


if __name__=='__main__':main()
