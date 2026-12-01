"""Only the four confirmed cutover blockers; no performance suite."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from datetime import datetime, timezone, timedelta

import lambda_api as api
import partitioned_silver as ps
import test_partitioned_silver as existing_tests
from test_silver_incremental import row, header_lines
from test_silver_builder import silver_builder as builder
from scripts.aws.partitioned_manifest_recovery import backup, restore


class CutoverBlockerTests(unittest.TestCase):
    setUp = existing_tests.PartitionedSilverTests.setUp
    put = existing_tests.PartitionedSilverTests.put
    event = existing_tests.PartitionedSilverTests.event

    def test_smps_legacy_header_alias_preserves_values(self):
        instrument='SMPS'
        body='\n'.join(header_lines(instrument)+[row(instrument,i) for i in range(3)])+'\n'
        header,*_=builder.consolidate(instrument,[('source',body)])
        self.s3.put_object(Bucket='local',Key=f'{instrument}/silver/{instrument}_data.csv',Body=header+'\n')
        key=f'{instrument}/bronze/year=2026/month=11/source__batch_20261101T000000.txt'
        self.s3.put_object(Bucket='local',Key=key,Body=body)
        result=builder.build_instrument(instrument)
        self.assertEqual(3,result['unique'])
        snapshot,_=ps.load(api,instrument)
        self.assertIn('Total Concentration (#/cm³)',snapshot['columns'])
        records=list(ps.records(api,snapshot))
        self.assertEqual(3,len(records))
        self.assertEqual(['4000','4001','4002'],[api.split_fields(v[2])[2] for v in records])

    def test_no2_nan_warmup_diagnostics_remain_metadata(self):
        instrument='NO2-CAPS'
        diagnostic='2026-09-23 13:57:21.358\t3873016638.014,NaN,NaN,755.04,300.19,281012,1.32319,31004,485.311'
        body='PC_Date_Time\tRaw_Line\n'+diagnostic+'\n'+row(instrument,1)+'\n'
        header,expected,*_=builder.consolidate(instrument,[('source',body)])
        self.assertEqual(1,len(expected))
        self.s3.put_object(Bucket='local',Key=f'{instrument}/silver/{instrument}_data.csv',Body=header+'\n')
        key=f'{instrument}/bronze/year=2026/month=11/source__batch_20261101T000000.txt'
        self.s3.put_object(Bucket='local',Key=key,Body=body)
        self.assertEqual(1,builder.build_instrument(instrument)['unique'])
        snapshot,_=ps.load(api,instrument)
        self.assertIn(diagnostic,ps.source_metadata(api,instrument,snapshot['sources'][key]))
        self.assertNotIn(diagnostic,snapshot['metadata'])

    def test_metadata_references_preserve_lines_and_fail_recovery_if_missing(self):
        snapshot,_=ps.load(api,'BC-MA200')
        source=next(s for s in snapshot['sources'].values() if s['metadata'])
        self.assertIsInstance(source['metadata'],dict)
        self.assertTrue(ps.source_metadata(api,'BC-MA200',source))
        with tempfile.TemporaryDirectory() as folder:
            record=backup(api,'BC-MA200',folder)
            path=Path(folder)/('BC-MA200-'+record['sha256']+'.backup.json')
            del self.s3.objects[source['metadata']['key']]
            current=self.s3.head_object(Bucket='local',Key=ps.manifest_key('BC-MA200'))['ETag']
            with self.assertRaises(Exception):restore(api,path,current,apply=True,writer_drained=True)

    def test_gold_utc_bounds_match_exact_partial_range(self):
        snapshot,_=ps.load(api,'BC-MA200')
        first=datetime.fromisoformat(next(ps.records(api,snapshot))[0])
        end=first+timedelta(hours=1)-timedelta(microseconds=1)
        full=self.event(start=first.isoformat(),end=end.isoformat())
        response=ps.series(api,full)
        self.assertEqual('gold-partitioned',response['headers']['X-Data-Cache'])
        self.assertEqual(2,json.loads(response['body'])['plotted_rows'])
        partial=self.event(start=(first+timedelta(seconds=1)).isoformat(),end=end.isoformat())
        response=ps.series(api,partial)
        self.assertEqual('partitioned',response['headers']['X-Data-Cache'])
        self.assertEqual(1,json.loads(response['body'])['plotted_rows'])

    def test_malformed_sources_are_not_checkpointed_and_report_failure(self):
        payloads=['MA200-0063,1,2026-11-01T00:00:00',
                  row('BC-MA200',3).replace('2026-11-01T00:03:00','not-a-date'),
                  row('BC-MA200',3)[:-10]+'"']
        before,etag=ps.load(api,'BC-MA200')
        for i,payload in enumerate(payloads):
            with self.subTest(payload=i):
                key=self.put('bad-'+str(i),[payload])
                with self.assertRaises(ValueError):builder.build_instrument('BC-MA200')
                current,current_etag=ps.load(api,'BC-MA200')
                self.assertEqual((before,etag),(current,current_etag))
                self.assertNotIn(key,current['sources'])
                status=ps.refresh_status(api,'BC-MA200',current,current_etag)
                self.assertEqual('failed',status['status'])
                del self.s3.objects[key]

    def test_gold_failure_serves_last_snapshot_with_visible_freshness_and_recovers(self):
        before,etag=ps.load(api,'BC-MA200')
        self.put('new',[row('BC-MA200',3)])
        original=self.s3.put_object
        def fail(**kw):
            if kw['Key'].startswith('_gold/'):raise OSError('Injected Gold refresh error')
            return original(**kw)
        with mock.patch.object(self.s3,'put_object',side_effect=fail):
            with self.assertRaises(OSError):builder.build_instrument('BC-MA200')
        self.assertEqual((before,etag),ps.load(api,'BC-MA200'))
        response=ps.series(api,self.event())
        self.assertEqual(200,response['statusCode'])
        self.assertEqual('failed',response['headers']['X-Data-Freshness'])
        self.assertIn('last successfully published',response['headers']['Warning'])
        self.assertEqual(before['generated_at'],response['headers']['X-Data-Generated-At'])
        builder.build_instrument('BC-MA200')
        self.assertEqual('ready',ps.series(api,self.event())['headers']['X-Data-Freshness'])

    def test_interrupted_refresh_and_old_writer_status_are_identified(self):
        snapshot,etag=ps.load(api,'BC-MA200')
        ps.write_refresh(api,'BC-MA200',{'status':'refreshing','manifest_etag':etag,
            'started_at':(datetime.now(timezone.utc)-timedelta(seconds=361)).isoformat()})
        self.assertEqual('failed',ps.refresh_status(api,'BC-MA200',snapshot,etag)['status'])
        ps.write_refresh(api,'BC-MA200',{'status':'failed','manifest_etag':'"superseded"','error':'losing writer'})
        self.assertEqual('ready',ps.refresh_status(api,'BC-MA200',snapshot,etag)['status'])

    def test_manifest_backup_restore_is_verified_conditional_and_replay_safe(self):
        before,etag=ps.load(api,'BC-MA200')
        with tempfile.TemporaryDirectory() as folder:
            record=backup(api,'BC-MA200',folder)
            path=Path(folder)/('BC-MA200-'+record['sha256']+'.backup.json')
            self.put('new',[row('BC-MA200',3)])
            builder.build_instrument('BC-MA200')
            bad=self.s3.put_object(Bucket='local',Key=ps.manifest_key('BC-MA200'),Body=b'{broken')['ETag']
            self.assertEqual(503,api.get_observation_page(self.event())['statusCode'])
            with self.assertRaises(ValueError):restore(api,path,'"wrong-etag"',apply=True,writer_drained=True)
            self.assertEqual({'verified':True,'rows':2,'restored':False},restore(api,path,bad))
            self.assertEqual(bad,self.s3.head_object(Bucket='local',Key=ps.manifest_key('BC-MA200'))['ETag'])
            with self.assertRaises(ValueError):restore(api,path,bad,apply=True)
            result=restore(api,path,bad,apply=True,writer_drained=True)
            self.assertTrue(result['restored'])
            self.assertEqual((before,etag),ps.load(api,'BC-MA200'))
            self.assertEqual(200,api.get_observation_page(self.event())['statusCode'])
            self.assertEqual(3,builder.build_instrument('BC-MA200')['unique'])

    def test_restore_rejects_tampered_backup_or_missing_references(self):
        snapshot,_=ps.load(api,'BC-MA200')
        with tempfile.TemporaryDirectory() as folder:
            record=backup(api,'BC-MA200',folder)
            path=Path(folder)/('BC-MA200-'+record['sha256']+'.backup.json')
            bad=self.s3.put_object(Bucket='local',Key=ps.manifest_key('BC-MA200'),Body=b'{broken')['ETag']
            data=Path(folder)/record['file'];old=data.read_bytes();data.write_bytes(b'changed')
            with self.assertRaises(ValueError):restore(api,path,bad,apply=True,writer_drained=True)
            data.write_bytes(old)
            item=next(iter(snapshot['partitions'].values()))['gold']
            del self.s3.objects[item['key']]
            with self.assertRaises(Exception):restore(api,path,bad,apply=True,writer_drained=True)
            self.assertEqual(bad,self.s3.head_object(Bucket='local',Key=ps.manifest_key('BC-MA200'))['ETag'])
