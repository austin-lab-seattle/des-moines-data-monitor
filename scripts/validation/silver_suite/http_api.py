"""Ephemeral HTTP adapter around the actual Lambda dispatcher (one invocation at a time)."""
import argparse
import json
from http.server import HTTPServer,BaseHTTPRequestHandler
from pathlib import Path
import resource
import signal
import time
import urllib.parse
from common import modules,open_store


def main():
    p=argparse.ArgumentParser();p.add_argument('--store',required=True);p.add_argument('--name',required=True);p.add_argument('--output',required=True)
    a=p.parse_args();api,ps,builder=modules();store=open_store(a.store);store.server_name=a.name
    api.s3_client=builder.s3_client=store
    requests=0
    def timeout(sig,frame):raise TimeoutError('Production-matched 30 second API timeout')
    signal.signal(signal.SIGALRM,timeout)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            nonlocal requests
            requests+=1;store.reset();started=time.monotonic();status=500;error=None;kind='lambda'
            if requests>250:
                self.send_response(429);self.end_headers();self.wfile.write(b'{"error":"test request budget exhausted"}');return
            parsed=urllib.parse.urlsplit(self.path);params={k:v[-1] for k,v in urllib.parse.parse_qs(parsed.query).items()}
            try:
                signal.alarm(30)
                if parsed.path=='/health':
                    status=200;body=b'{"ready":true}';headers={}
                elif parsed.path=='/download':
                    kind='download';key=params.get('key','')
                    if not key.startswith('BC-MA200/exports/') or not key.endswith('.csv'):
                        raise ValueError('Only isolated generated export objects may be downloaded')
                    response=store.get_object(Bucket='test',Key=key)
                    status=200;headers={'Content-Type':'text/csv'}
                    self.send_response(status)
                    for k,v in headers.items():self.send_header(k,v)
                    self.end_headers()
                    while block:=response['Body'].read(256*1024):self.wfile.write(block)
                    response['Body'].close();return
                else:
                    event={'rawPath':parsed.path,'queryStringParameters':params,'requestContext':{'http':{'method':'GET','path':parsed.path}}}
                    response=api.lambda_handler(event,None)
                    status=response['statusCode'];body=response['body'].encode();headers=response.get('headers',{})
                self.send_response(status)
                for k,v in headers.items():self.send_header(k,v)
                self.send_header('X-Suite-S3-Read-Bytes',str(store.metrics['bytes_read']))
                self.send_header('X-Suite-S3-Write-Bytes',str(store.metrics['bytes_written']))
                self.send_header('X-Suite-Peak-Rss-Mib',str(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
                self.send_header('X-Suite-Partitions-Read',str(len(store.read_dates)))
                self.end_headers();self.wfile.write(body)
            except Exception as exc:
                error=repr(exc);status=504 if isinstance(exc,TimeoutError) else 500
                try:self.send_response(status);self.end_headers();self.wfile.write(json.dumps({'error':error}).encode())
                except (BrokenPipeError,ConnectionResetError):pass
            finally:
                signal.alarm(0)
                record={'kind':kind,'path':parsed.path,'status':status,'seconds':time.monotonic()-started,
                    's3':store.metrics,'peak_rss_mib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
                    'partitions_read':sorted(store.read_dates),'error':error}
                with Path(a.output).open('a') as f:f.write(json.dumps(record)+'\n')
    print('READY '+a.name,flush=True)
    HTTPServer(('0.0.0.0',8080),Handler).serve_forever()


if __name__=='__main__':main()
