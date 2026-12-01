"""Read-only AWS audit and local packaging; never deploys or changes IAM/S3."""
import argparse
import ast
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import urllib.request
import zipfile

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
FUNCTIONS=['aq-silver-builder','aq-dashboard-api','aq-research-export-api','aq-research-export-worker']


def digest(data):return base64.b64encode(hashlib.sha256(data).digest()).decode()


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--aws-creds-file',required=True)
    p.add_argument('--expected-account',required=True);p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    from scripts.aws.deploy_research_exports import session
    aws=session(a.aws_creds_file)
    if aws.client('sts').get_caller_identity()['Account']!=a.expected_account:raise ValueError('Wrong AWS account')
    a.output.mkdir(parents=True,exist_ok=True);os.chmod(a.output,0o700)
    report={'functions':{},'aws_writes':False,'deployment_approval_required':True}
    zones=set()
    for name in FUNCTIONS:
        live=aws.client('lambda').get_function(FunctionName=name);config=live['Configuration']
        original=urllib.request.urlopen(live['Code']['Location'],timeout=30).read()
        if digest(original)!=config['CodeSha256']:raise ValueError('Live ZIP checksum mismatch')
        zone=config.get('Environment',{}).get('Variables',{}).get('DATA_TIMEZONE','America/Los_Angeles');zones.add(zone)
        replacements={n:(ROOT/n).read_bytes() for n in ['lambda_api.py','observation_index.py','partitioned_silver.py']}
        if name=='aq-silver-builder':replacements['silver_builder.py']=(ROOT/'lambda/silver_builder.py').read_bytes()
        if name.startswith('aq-research-export-'):replacements['research_exports.py']=(ROOT/'research_exports.py').read_bytes()
        for n,body in replacements.items():ast.parse(body.decode(),filename=n,feature_version=(3,11))
        out=io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(original)) as old,zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as new:
            for n in old.namelist():new.writestr(n,replacements.pop(n,old.read(n)))
            for n,body in replacements.items():new.writestr(n,body)
        candidate=out.getvalue()
        for suffix,data in [('.baseline.zip',original),('.candidate.zip',candidate),('.configuration.json',json.dumps(live,default=str,indent=2).encode())]:
            path=a.output/(name+suffix);path.write_bytes(data);os.chmod(path,0o600)
        report['functions'][name]={'baseline_sha256':config['CodeSha256'],'candidate_sha256':digest(candidate),
            'revision_id':config['RevisionId'],'runtime':config['Runtime'],'architectures':config['Architectures'],
            'memory_mib':config['MemorySize'],'temporary_mib':config['EphemeralStorage']['Size'],'timeout':config['Timeout'],
            'role':config['Role'],'timezone':zone,'reserved_concurrency':live.get('Concurrency',{}).get('ReservedConcurrentExecutions')}
    if len(zones)!=1:raise ValueError('Reader timezones differ')
    report['reader_version']=hashlib.sha256((ROOT/'lambda_api.py').read_bytes()+(ROOT/'observation_index.py').read_bytes()
        +(ROOT/'partitioned_silver.py').read_bytes()+zones.pop().encode()).hexdigest()
    try:
        role=report['functions']['aq-research-export-worker']['role'].split('/')[-1]
        policy=aws.client('iam').get_role_policy(RoleName=role,PolicyName='ResearchExportsOnly')['PolicyDocument']
        (a.output/'research-role.baseline.json').write_text(json.dumps(policy,indent=2))
        resources=[f'arn:aws:s3:::des-moines-data-pipeline-austinlab/{i}/silver/{p}' for i in ['BC-MA200','CO2-LICOR','NEPH-PM25','NO2-CAPS','SMPS'] for p in ['manifest.json','date=*/*']]
        policy['Statement'].append({'Sid':'ReadCanonicalPartitionedSilver','Effect':'Allow','Action':'s3:GetObject','Resource':resources})
        (a.output/'research-role.candidate.json').write_text(json.dumps(policy,indent=2))
    except Exception as exc:report['research_policy_snapshot_error']=str(exc)
    for path in a.output.glob('*.json'):os.chmod(path,0o600)
    (a.output/'release.json').write_text(json.dumps(report,indent=2));os.chmod(a.output/'release.json',0o600)
    print(json.dumps({'prepared_functions':list(report['functions']),'reader_version':report['reader_version'],
                      'aws_writes':False,'policy_snapshot_available':'research_policy_snapshot_error' not in report}))


if __name__=='__main__':main()
