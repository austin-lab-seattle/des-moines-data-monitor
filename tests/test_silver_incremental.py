"""Incremental Silver builds must publish exactly what a full rebuild would.

Every scenario compares the incrementally maintained outputs with a fresh full
rebuild of the identical Bronze objects in a separate bucket: Silver CSV bytes,
metadata (except its generation time), observation index chunks, prepared
dashboard views, the inventory snapshot and the checkpoint's per-object counts.
"""
import gzip
import hashlib
import io
import json
import random
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from botocore.exceptions import ClientError
import lambda_api as api
from test_silver_builder import silver_builder as builder

T0 = datetime(2026, 11, 1)
SERIAL_HEADER = "PC_Date_Time\tRaw_Line"
BC_HEADER = ("Serial number,Datum ID,Date / time local,Timezone offset (mins),UV BC1,"
             "Blue BC1,Green BC1,Red BC1,IR BC1,IR BCc,Status")
SMPS_COLUMNS = (["Scan Number", "DateTime Sample Start", "Total Concentration (#/cm�)",
                 "Median (nm)", "Mean (nm)", "Geo. Mean (nm)", "Mode (nm)"]
                + [f"{10 + 2.5 * size:.2f}" for size in range(40)])
STEMS = {"BC-MA200": "2026Nov13-24_MA200-0063_DesMoines_S0548", "CO2-LICOR": "co2",
         "NEPH-PM25": "Neph", "NO2-CAPS": "no2", "SMPS": "SMPS_3082002215003_20261101_110720"}
EXCLUDED_SMPS_STEM = "2026-06-17_163506_SMPS"


def row(instrument, i, variant=0, columns=SMPS_COLUMNS):
    """Bronze text for observation ``i``; another ``variant`` changes its values."""
    if instrument == "NO2-CAPS":
        t = T0 + timedelta(seconds=5 * i)
        return (f"{t:%Y-%m-%d %H:%M:%S}.000\t{t:%H%M%S},{10 + i % 7 + variant / 10:.3f},"
                "523.765,751.62,295.89,166273,1.32319,10104,485.763")
    if instrument == "NEPH-PM25":
        t = T0 + timedelta(seconds=10 * i)
        return (f"{t:%Y-%m-%d %H:%M:%S}.000\t{t:%Y-%m-%d %H:%M:%S}, {8 + i % 11 / 10 + variant:.3f},"
                " 25.810, 27.790, 37.961, 1012.294,00,07")
    if instrument == "CO2-LICOR":
        t = T0 + timedelta(seconds=i)
        return (f"{t:%Y-%m-%d %H:%M:%S}.000\t<li850><data><celltemp>27.6</celltemp>"
                f"<cellpres>101.3</cellpres><co2>{420 + i % 13 + variant:.2f}</co2><co2abs>.13</co2abs>"
                "<h2o>6.79</h2o><h2oabs>.06</h2oabs><h2odewpoint>1.59</h2odewpoint><ivolt>11.9</ivolt>"
                "<raw><co2>1</co2><co2ref>2</co2ref><h2o>3</h2o><h2oref>4</h2oref></raw>"
                "<flowrate>.055</flowrate></data></li850>")
    if instrument == "BC-MA200":
        t = T0 + timedelta(seconds=60 * i)
        return (f"MA200-0063,{1000 + i},{t:%Y-%m-%dT%H:%M:%S},-480,{100 + i + variant},{200 + i},"
                f"{300 + i},{400 + i},{500 + i},{600 + i + variant},0")
    t = T0 + timedelta(minutes=5 * i)
    values = [str(i + 1), f"{t.day}/{t.month}/{t.year} {t.hour}:{t.minute:02d}:{t.second:02d}",
              str(4000 + i + variant), "50.1", "60.2", "55.3", "45.4"]
    return builder.csv_line(values + [f"{i * size % 97}.0" for size in range(len(columns) - len(values))])


def header_lines(instrument, columns=SMPS_COLUMNS):
    if instrument == "BC-MA200":
        return [BC_HEADER]
    if instrument == "SMPS":
        return [builder.csv_line(columns)]
    return [SERIAL_HEADER]


class S3:
    """In-memory S3 with conditional writes, ordered listings and I/O accounting."""

    def __init__(self):
        self.objects = {}
        self.clock = datetime(2026, 11, 20, tzinfo=timezone.utc)
        self.calls = []
        self.exceptions = type("Errors", (), {"NoSuchKey": type("NoSuchKey", (Exception,), {})})

    @staticmethod
    def error(code, operation):
        return ClientError({"Error": {"Code": code}}, operation)

    def put_object(self, Bucket, Key, Body, IfMatch=None, IfNoneMatch=None, **kwargs):
        if hasattr(Body, "read"):
            Body = Body.read()
        body = Body.encode() if isinstance(Body, str) else bytes(Body)
        current = self.objects.get(Key)
        if (IfMatch is not None and (current is None or current["ETag"] != IfMatch)) or (
                IfNoneMatch == "*" and current is not None):
            raise self.error("PreconditionFailed", "PutObject")
        self.clock += timedelta(seconds=1)
        self.objects[Key] = {"Key": Key, "Body": body, "Size": len(body),
                             "ETag": '"' + hashlib.md5(body).hexdigest() + '"', "LastModified": self.clock}
        self.calls.append(("put", Key, len(body)))
        return {"ETag": self.objects[Key]["ETag"]}

    def head_object(self, Bucket, Key):
        self.calls.append(("head", Key, 0))
        if Key not in self.objects:
            raise self.error("404", "HeadObject")
        return {name: value for name, value in self.objects[Key].items() if name != "Body"}

    def get_object(self, Bucket, Key, IfMatch=None, **kwargs):
        if Key not in self.objects:
            raise self.error("NoSuchKey", "GetObject")
        stored = self.objects[Key]
        if IfMatch is not None and IfMatch != stored["ETag"]:
            raise self.error("PreconditionFailed", "GetObject")
        self.calls.append(("get", Key, stored["Size"]))
        return {**stored, "Body": io.BytesIO(stored["Body"])}

    def get_paginator(self, name):
        return self

    def paginate(self, Bucket, Prefix):
        keys = sorted(key for key in self.objects if key.startswith(Prefix))
        return [{"Contents": [{name: value for name, value in self.objects[key].items() if name != "Body"}
                              for key in keys]}]

    def gets(self, fragment=""):
        return [key for operation, key, _size in self.calls if operation == "get" and fragment in key]


def snapshot(s3, instrument):
    """Everything downstream reads, minus fields that differ only by run time."""
    silver = s3.objects.get(f"{instrument}/silver/{instrument}_data.csv", {}).get("Body")
    metadata = s3.objects.get(f"{instrument}/silver/{instrument}_metadata.txt", {}).get("Body", b"").decode()
    state = json.loads(s3.objects[f"_pipeline_state/v1/{instrument}.json"]["Body"])
    state.pop("generated_at")
    reference = state.pop("checkpoint", None)
    checkpoint = json.loads(gzip.decompress(s3.objects[reference["key"]]["Body"])) if reference else None
    if checkpoint:
        checkpoint.pop("metadata_etag")
    manifest = s3.objects.get(api.observation_index.manifest_key(instrument, api.SILVER_VIEW_CODE_VERSION))
    manifest = json.loads(manifest["Body"]) if manifest else None
    return {
        "silver": silver,
        "metadata": [line for line in metadata.split("\n") if not line.startswith("# generated_at:")],
        "state": state,
        "checkpoint": checkpoint,
        "manifest": manifest,
        "chunks": {chunk["key"]: s3.objects[chunk["key"]]["Body"] for chunk in (manifest or {}).get("chunks", [])},
        "views": {key: stored["Body"] for key, stored in s3.objects.items()
                  if key.startswith((f"_dashboard_cache/v1/{instrument}/", f"_gold/v1/{instrument}/"))},
    }


class IncrementalSilverTests(unittest.TestCase):
    def test_bootstrap_event_selects_only_requested_instrument(self):
        with mock.patch.object(builder,'build_instrument',return_value={'written':True}) as build:
            answer=builder.lambda_handler({'instruments':['BC-MA200']},None)
            self.assertEqual(['BC-MA200'],list(json.loads(answer['body'])['instruments']))
            build.assert_called_once_with('BC-MA200')
        with mock.patch.object(builder,'build_instrument') as build:
            for value in [[],['unknown'],['BC-MA200','BC-MA200']]:
                with self.assertRaises(ValueError):builder.lambda_handler({'instruments':value},None)
            build.assert_not_called()

    def setUp(self):
        self.s3 = S3()
        self.batch = 0
        self.use(self.s3)

    def use(self, s3):
        for patch in (mock.patch.object(api, "s3_client", s3), mock.patch.object(builder, "s3_client", s3)):
            patch.start()
            self.addCleanup(patch.stop)
        api._silver_view_cache.clear()
        api._missing_silver_cache.clear()

    def put(self, instrument, rows, stem=None, month="11", header=True, key=None, columns=SMPS_COLUMNS):
        self.batch += 1
        stem = stem or STEMS[instrument]
        key = key or f"{instrument}/bronze/year=2026/month={month}/{stem}__batch_202611{self.batch:08d}.txt"
        lines = (header_lines(instrument, columns) if header else []) + rows
        self.s3.put_object(Bucket=api.BUCKET, Key=key, Body="\n".join(lines) + ("\n" if lines else ""))
        return key

    def rows(self, instrument, indices, variant=0, columns=SMPS_COLUMNS):
        return [row(instrument, i, variant, columns) for i in indices]

    def build(self, instrument):
        api._silver_view_cache.clear()
        return builder.build_instrument(instrument)

    def full_rebuild_snapshot(self, instrument):
        fresh = S3()
        fresh.objects = {key: dict(stored) for key, stored in self.s3.objects.items()
                         if key.startswith(f"{instrument}/bronze/")}
        with mock.patch.object(api, "s3_client", fresh), mock.patch.object(builder, "s3_client", fresh):
            api._silver_view_cache.clear()
            result = builder.build_instrument(instrument)
        api._silver_view_cache.clear()
        self.assertEqual("full", result["mode"])
        return snapshot(fresh, instrument)

    def assert_matches_full_rebuild(self, instrument):
        expected = self.full_rebuild_snapshot(instrument)
        actual = snapshot(self.s3, instrument)
        for part in ("silver", "metadata", "state", "checkpoint", "manifest", "chunks", "views"):
            self.assertEqual(expected[part], actual[part], f"{instrument} {part} differs from a full rebuild")

    def silver(self, instrument):
        return self.s3.objects[f"{instrument}/silver/{instrument}_data.csv"]["Body"].decode()

    def test_new_records_merge_incrementally_reading_only_new_bronze(self):
        for instrument in builder.INSTRUMENT_IDS:
            with self.subTest(instrument=instrument):
                self.put(instrument, self.rows(instrument, range(0, 6)))
                self.put(instrument, self.rows(instrument, range(6, 12)), header=instrument != "SMPS")
                first = self.build(instrument)
                self.assertEqual(("full", "no previous build"), (first["mode"], first["full_rebuild_reason"]))
                new_key = self.put(instrument, self.rows(instrument, range(12, 20)), header=instrument != "SMPS")
                self.s3.calls.clear()
                result = self.build(instrument)
                self.assertEqual(("incremental", 1, 8, 8, 0), (
                    result["mode"], result["bronze_reads"], result["incoming_rows"],
                    result["inserted_rows"], result["duplicates_removed"]))
                self.assertEqual([new_key], self.s3.gets("/bronze/"))
                self.assertEqual([], self.s3.gets("_processing_cache/"))
                self.assertEqual(1, len(self.s3.gets(f"{instrument}/silver/{instrument}_data.csv")))
                self.assertEqual(20, result["unique"])
                self.assert_matches_full_rebuild(instrument)

    def test_duplicates_within_the_incoming_batch(self):
        instrument = "NO2-CAPS"
        self.put(instrument, self.rows(instrument, range(5)))
        self.build(instrument)
        repeated = self.rows(instrument, [5, 6, 5, 7, 6])
        self.put(instrument, repeated)
        self.put(instrument, self.rows(instrument, [7, 8]))
        result = self.build(instrument)
        self.assertEqual(("incremental", 7, 4, 3), (
            result["mode"], result["incoming_rows"], result["inserted_rows"], result["duplicates_removed"]))
        self.assertEqual(9, self.silver(instrument).count("\n") - 1)
        self.assert_matches_full_rebuild(instrument)

    def test_duplicates_across_incoming_and_historical_records(self):
        for instrument in ("NO2-CAPS", "SMPS", "BC-MA200"):
            with self.subTest(instrument=instrument):
                self.put(instrument, self.rows(instrument, range(10)))
                self.build(instrument)
                # At-least-once re-upload of old rows under a new key, plus new rows.
                self.put(instrument, self.rows(instrument, range(6, 14)), header=instrument != "SMPS")
                result = self.build(instrument)
                self.assertEqual(("incremental", 4, 4), (
                    result["mode"], result["inserted_rows"], result["duplicates_removed"]))
                self.assert_matches_full_rebuild(instrument)
                # A batch holding only history leaves Silver, its index and views alone.
                silver_etag = self.s3.objects[f"{instrument}/silver/{instrument}_data.csv"]["ETag"]
                self.put(instrument, self.rows(instrument, range(3, 9)), header=instrument != "SMPS")
                self.s3.calls.clear()
                result = self.build(instrument)
                self.assertEqual(("incremental", False, 0, 6), (
                    result["mode"], result["silver_changed"], result["inserted_rows"], result["duplicates_removed"]))
                puts = [key for operation, key, _size in self.s3.calls if operation == "put"]
                self.assertNotIn(f"{instrument}/silver/{instrument}_data.csv", puts)
                self.assertFalse(any(key.startswith(("_observations/", "_dashboard_cache/", "_gold/")) for key in puts))
                self.assertEqual(silver_etag, self.s3.objects[f"{instrument}/silver/{instrument}_data.csv"]["ETag"])
                self.assert_matches_full_rebuild(instrument)

    def test_reprocessing_the_same_batch(self):
        instrument = "NEPH-PM25"
        key = self.put(instrument, self.rows(instrument, range(8)))
        self.build(instrument)
        self.s3.calls.clear()
        repeat = self.build(instrument)
        self.assertTrue(repeat["skipped_unchanged"])
        self.assertFalse(any(operation == "put" for operation, _key, _size in self.s3.calls))
        # A retried upload re-PUTs identical bytes at the same key: new LastModified, same ETag.
        body = self.s3.objects[key]["Body"]
        self.s3.put_object(Bucket=api.BUCKET, Key=key, Body=body)
        touched = self.build(instrument)
        self.assertEqual(("incremental", 0, False), (touched["mode"], touched["bronze_reads"], touched["silver_changed"]))
        self.assert_matches_full_rebuild(instrument)
        # The same bytes uploaded twice under new keys (the uploader's crash window).
        self.s3.put_object(Bucket=api.BUCKET, Key=key.replace("__batch_", "__batch_9"), Body=body)
        again = self.build(instrument)
        self.assertEqual(("incremental", 0, 8), (again["mode"], again["inserted_rows"], again["duplicates_removed"]))
        self.assert_matches_full_rebuild(instrument)

    def test_late_arriving_observations_keep_full_rebuild_order(self):
        instrument = "NO2-CAPS"
        self.put(instrument, self.rows(instrument, range(100, 110)))
        self.build(instrument)
        # Older measurement times arriving later are appended, as in a full rebuild.
        self.put(instrument, self.rows(instrument, range(0, 5)))
        with mock.patch.object(api.observation_index, 'ordered_records', wraps=api.observation_index.ordered_records) as full_sort:
            self.assertEqual("incremental", self.build(instrument)["mode"])
            self.assertEqual(1, full_sort.call_count)
        self.assert_matches_full_rebuild(instrument)
        page = api.get_observation_page({"queryStringParameters": {"instrument": instrument, "limit": "1"}})
        self.assertEqual(row(instrument, 0).split("\t")[0], json.loads(page["body"])["rows"][0]["timestamp"])

    def test_chronological_append_reads_only_tail_and_preserves_all_outputs(self):
        instrument = 'NO2-CAPS'
        with mock.patch.object(api.observation_index, 'CHUNK_BYTES', 512):
            self.put(instrument, self.rows(instrument, range(18)))
            self.build(instrument)
            manifest_key = api.observation_index.manifest_key(instrument, api.SILVER_VIEW_CODE_VERSION)
            previous = json.loads(self.s3.objects[manifest_key]['Body'])
            self.assertGreater(len(previous['chunks']), 2)
            self.put(instrument, self.rows(instrument, range(18, 22)))
            self.s3.calls.clear()
            with mock.patch.object(api.observation_index, 'ordered_records', side_effect=AssertionError('history sorted')):
                self.assertEqual('incremental', self.build(instrument)['mode'])
            current = json.loads(self.s3.objects[manifest_key]['Body'])
            self.assertEqual(previous['chunks'][:-1], current['chunks'][:len(previous['chunks'])-1])
            self.assertEqual([previous['chunks'][-1]['key']], self.s3.gets('/chunks/'))
            written = {key for operation,key,_size in self.s3.calls if operation=='put'}
            self.assertTrue(all(chunk['key'] not in written for chunk in previous['chunks'][:-1]))
            self.assert_matches_full_rebuild(instrument)

    def test_append_rebuilds_when_an_existing_chunk_is_missing(self):
        instrument = 'NO2-CAPS'
        with mock.patch.object(api.observation_index, 'CHUNK_BYTES', 512):
            self.put(instrument, self.rows(instrument, range(18)))
            self.build(instrument)
            key = api.observation_index.manifest_key(instrument, api.SILVER_VIEW_CODE_VERSION)
            first_chunk = json.loads(self.s3.objects[key]['Body'])['chunks'][0]['key']
            del self.s3.objects[first_chunk]
            self.put(instrument, self.rows(instrument, range(18, 22)))
            with mock.patch.object(api.observation_index, 'ordered_records', wraps=api.observation_index.ordered_records) as full_sort:
                self.build(instrument)
                self.assertEqual(1, full_sort.call_count)
            self.assertIn(first_chunk, self.s3.objects)
            self.assert_matches_full_rebuild(instrument)

    def test_bronze_keys_sorting_before_processed_keys_are_spliced_into_place(self):
        # MA200 stems name months alphabetically: in month=11, "Nov" files sort
        # before the "Oct" file already processed, so a full rebuild interleaves.
        instrument = "BC-MA200"
        self.put(instrument, self.rows(instrument, range(0, 10)), stem="2026Oct27-Nov05_MA200-0063_DesMoines_S0546")
        self.put(instrument, self.rows(instrument, range(10, 20)), stem="2026Oct27-Nov05_MA200-0063_DesMoines_S0546")
        self.build(instrument)
        early = self.put(instrument, self.rows(instrument, range(20, 30)), stem="2026Nov05-13_MA200-0063_DesMoines_S0547")
        self.assertLess(early, min(key for key in self.s3.objects if "S0546" in key))
        result = self.build(instrument)
        self.assertEqual(("incremental", 10), (result["mode"], result["inserted_rows"]))
        lines = self.silver(instrument).splitlines()
        self.assertEqual(row(instrument, 20), lines[1])  # placed before the older object's rows
        self.assert_matches_full_rebuild(instrument)

    def test_conflicting_observations_follow_exact_line_rules(self):
        instrument = "CO2-LICOR"
        self.put(instrument, self.rows(instrument, range(6)))
        self.build(instrument)
        # Same timestamps with different values are different observations;
        # identical lines collapse to the first occurrence.
        self.put(instrument, self.rows(instrument, [2, 3], variant=1) + self.rows(instrument, [2, 3]))
        result = self.build(instrument)
        self.assertEqual(("incremental", 2, 2), (result["mode"], result["inserted_rows"], result["duplicates_removed"]))
        self.assertEqual(2, sum(1 for line in self.silver(instrument).splitlines() if ",00:00:02," in line))
        self.assert_matches_full_rebuild(instrument)

    def test_first_occurrence_moves_to_an_earlier_new_object(self):
        instrument = "BC-MA200"
        self.put(instrument, self.rows(instrument, range(0, 8)), stem="2026Oct27-Nov05_MA200-0063_DesMoines_S0546")
        self.build(instrument)
        before = self.put(instrument, self.rows(instrument, [3, 4, 50]), stem="2026Nov05-13_MA200-0063_DesMoines_S0547")
        result = self.build(instrument)
        self.assertEqual(("incremental", 1, 2), (result["mode"], result["inserted_rows"], result["duplicates_removed"]))
        checkpoint = snapshot(self.s3, instrument)["checkpoint"]
        counts = {entry["key"]: entry["rows"] for entry in checkpoint["objects"]}
        self.assertEqual(3, counts[before])  # rows 3 and 4 now first occur in the earlier key
        self.assertEqual(6, sum(count for key, count in counts.items() if key != before))
        self.assert_matches_full_rebuild(instrument)

    def test_modified_or_deleted_bronze_objects_fall_back_to_a_full_rebuild(self):
        instrument = "NO2-CAPS"
        first = self.put(instrument, self.rows(instrument, range(5)))
        second = self.put(instrument, self.rows(instrument, range(5, 10)))
        self.build(instrument)
        self.s3.put_object(Bucket=api.BUCKET, Key=first, Body="\n".join(self.rows(instrument, range(3))) + "\n")
        result = self.build(instrument)
        self.assertEqual(("full", f"Bronze object modified: {first}"), (result["mode"], result["full_rebuild_reason"]))
        self.assertNotIn(row(instrument, 4), self.silver(instrument))
        self.assert_matches_full_rebuild(instrument)
        del self.s3.objects[second]
        result = self.build(instrument)
        self.assertEqual(("full", f"Bronze object deleted: {second}"), (result["mode"], result["full_rebuild_reason"]))
        self.assertEqual(3, result["unique"])
        self.assert_matches_full_rebuild(instrument)
        self.put(instrument, self.rows(instrument, range(20, 22)))
        self.assertEqual("incremental", self.build(instrument)["mode"])
        self.assert_matches_full_rebuild(instrument)

    def test_excluded_test_sources_only_change_counts(self):
        instrument = "SMPS"
        self.put(instrument, self.rows(instrument, range(4)))
        excluded = self.put(instrument, self.rows(instrument, range(90, 93)), stem=EXCLUDED_SMPS_STEM, month="06")
        self.build(instrument)
        added = self.put(instrument, self.rows(instrument, range(93, 99)), stem=EXCLUDED_SMPS_STEM, month="06")
        result = self.build(instrument)
        self.assertEqual(("incremental", False, 2), (result["mode"], result["silver_changed"], result["excluded_objects"]))
        self.assertEqual(4 + 3 + 6, json.loads(self.s3.objects["_pipeline_state/v1/SMPS.json"]["Body"])["inventory"]["bronzeRows"])
        self.assert_matches_full_rebuild(instrument)
        self.s3.put_object(Bucket=api.BUCKET, Key=excluded, Body="\n".join(header_lines(instrument)) + "\n")
        del self.s3.objects[added]
        result = self.build(instrument)
        self.assertEqual(("incremental", 1), (result["mode"], result["excluded_objects"]))
        self.assert_matches_full_rebuild(instrument)

    def test_empty_batches(self):
        for instrument in ("NO2-CAPS", "BC-MA200", "SMPS"):
            with self.subTest(instrument=instrument):
                self.put(instrument, self.rows(instrument, range(4)))
                self.build(instrument)
                for rows, header in (([], False), ([], True), (["garbage line", "% comment"], False)):
                    self.put(instrument, rows, header=header)
                    result = self.build(instrument)
                    self.assertEqual(("incremental", False, 0), (
                        result["mode"], result["silver_changed"], result["incoming_rows"]))
                    self.assert_matches_full_rebuild(instrument)
                self.assertIn("garbage line", self.s3.objects[f"{instrument}/silver/{instrument}_metadata.txt"]["Body"].decode())

    def test_failures_before_publication_never_advance_state(self):
        instrument = "NO2-CAPS"
        self.put(instrument, self.rows(instrument, range(5)))
        self.build(instrument)
        before = {key: self.s3.objects[key]["Body"] for key in (
            "_pipeline_state/v1/NO2-CAPS.json", "NO2-CAPS/silver/NO2-CAPS_data.csv")}
        self.put(instrument, self.rows(instrument, range(5, 9)))
        failures = [
            mock.patch.object(builder, "download_text", side_effect=self.s3.error("PreconditionFailed", "GetObject")),
            mock.patch.object(api.observation_index, "publish", side_effect=RuntimeError("chunk upload failed")),
        ]
        for failure in failures:
            with failure, self.assertRaises(Exception):
                self.build(instrument)
            self.assertEqual(before, {key: self.s3.objects[key]["Body"] for key in before})
        result = self.build(instrument)
        self.assertEqual(("incremental", 4), (result["mode"], result["inserted_rows"]))
        self.assert_matches_full_rebuild(instrument)

    def test_interruption_after_publication_replays_instead_of_guessing(self):
        instrument = "NO2-CAPS"
        self.put(instrument, self.rows(instrument, range(5)))
        self.build(instrument)
        self.put(instrument, self.rows(instrument, range(3, 9)))
        with mock.patch.object(builder, "write_checkpoint", side_effect=RuntimeError("Lambda timed out")):
            with self.assertRaises(RuntimeError):
                self.build(instrument)
        # Silver moved on without a checkpoint: replay rather than double count.
        result = self.build(instrument)
        self.assertEqual(("full", "Silver changed after the last checkpoint"), (result["mode"], result["full_rebuild_reason"]))
        self.assertEqual((11, 9, 2), (result["rows"], result["unique"], result["duplicates"]))
        self.assert_matches_full_rebuild(instrument)
        self.put(instrument, self.rows(instrument, range(9, 11)))
        self.assertEqual("incremental", self.build(instrument)["mode"])
        self.assert_matches_full_rebuild(instrument)

    def test_view_failure_keeps_the_checkpoint_and_is_retried_without_bronze(self):
        instrument = "NO2-CAPS"
        self.put(instrument, self.rows(instrument, range(5)))
        self.build(instrument)
        self.put(instrument, self.rows(instrument, range(5, 7)))
        with mock.patch.object(api, "publish_hourly_gold", side_effect=OSError("write failed")):
            self.assertEqual("incremental", self.build(instrument)["mode"])
        state = json.loads(self.s3.objects["_pipeline_state/v1/NO2-CAPS.json"]["Body"])
        self.assertIsNone(state["views_version"])
        self.s3.calls.clear()
        retry = self.build(instrument)
        self.assertTrue(retry["skipped_unchanged"])
        self.assertEqual([], self.s3.gets("/bronze/"))
        self.assert_matches_full_rebuild(instrument)

    def test_overlapping_invocations_cannot_overwrite_each_other(self):
        instrument = "NO2-CAPS"
        self.put(instrument, self.rows(instrument, range(5)))
        self.build(instrument)
        self.put(instrument, self.rows(instrument, range(5, 8)))
        real_publish = api.observation_index.publish
        overlapping = []

        def publish_after_an_overlapping_run(*args, **kwargs):
            if not overlapping:
                overlapping.append(None)
                overlapping[0] = self.build(instrument)
            return real_publish(*args, **kwargs)

        with mock.patch.object(api.observation_index, "publish", side_effect=publish_after_an_overlapping_run):
            with self.assertRaises(ClientError) as raised:
                self.build(instrument)
        self.assertEqual("PreconditionFailed", raised.exception.response["Error"]["Code"])
        self.assertEqual("incremental", overlapping[0]["mode"])
        self.assertEqual(8, self.silver(instrument).count("\n") - 1)
        self.assert_matches_full_rebuild(instrument)
        self.put(instrument, self.rows(instrument, range(8, 10)))
        self.assertEqual("incremental", self.build(instrument)["mode"])
        self.assert_matches_full_rebuild(instrument)

    def test_initial_build_and_bootstrap_from_a_state_without_checkpoint(self):
        instrument = "NEPH-PM25"
        result = self.build(instrument)
        self.assertEqual(("full", False), (result["mode"], result["written"]))
        self.put(instrument, self.rows(instrument, range(3)))
        self.assertEqual("full", self.build(instrument)["mode"])
        self.put(instrument, self.rows(instrument, range(3, 6)))
        self.assertEqual("incremental", self.build(instrument)["mode"])
        self.assert_matches_full_rebuild(instrument)
        # States written before this change carry no checkpoint: replay once.
        state_key = "_pipeline_state/v1/NEPH-PM25.json"
        legacy = json.loads(self.s3.objects[state_key]["Body"])
        del legacy["checkpoint"]
        self.s3.put_object(Bucket=api.BUCKET, Key=state_key, Body=json.dumps(legacy))
        self.put(instrument, self.rows(instrument, range(6, 9)))
        result = self.build(instrument)
        self.assertEqual(("full", "no incremental checkpoint"), (result["mode"], result["full_rebuild_reason"]))
        self.put(instrument, self.rows(instrument, range(9, 12)))
        self.assertEqual("incremental", self.build(instrument)["mode"])
        self.assert_matches_full_rebuild(instrument)

    def test_code_change_or_damaged_checkpoint_replays(self):
        instrument = "CO2-LICOR"
        self.put(instrument, self.rows(instrument, range(4)))
        self.build(instrument)
        self.put(instrument, self.rows(instrument, range(4, 6)))
        with mock.patch.object(api, "SILVER_VIEW_CODE_VERSION", "new-reader"):
            result = self.build(instrument)
        self.assertEqual(("full", "builder or reader code changed"), (result["mode"], result["full_rebuild_reason"]))
        key = builder.checkpoint_key(instrument)
        self.put(instrument, self.rows(instrument, range(6, 8)))
        self.s3.put_object(Bucket=api.BUCKET, Key=key, Body=gzip.compress(b'{"schema_version": 1}'))
        result = self.build(instrument)
        self.assertEqual(("full", "checkpoint is missing or was replaced"), (result["mode"], result["full_rebuild_reason"]))
        self.assert_matches_full_rebuild(instrument)

    def test_smps_header_chain_and_schema_guards(self):
        instrument = "SMPS"
        source = "SMPS_3082002215003_20261101_110720"
        self.put(instrument, self.rows(instrument, range(3)), stem=source)
        self.build(instrument)
        # Later batches of a source omit the header and reuse the stored one.
        self.put(instrument, self.rows(instrument, range(3, 6)), stem=source, header=False)
        result = self.build(instrument)
        self.assertEqual(("incremental", 3), (result["mode"], result["inserted_rows"]))
        self.assert_matches_full_rebuild(instrument)
        # A new source with extra size bins changes the union schema of every row.
        wider = SMPS_COLUMNS + ["700.00", "725.00"]
        self.put(instrument, self.rows(instrument, range(6, 8), columns=wider), stem=source[:-1] + "9",
                 columns=wider)
        result = self.build(instrument)
        self.assertEqual(("full", "the SMPS column union would change"), (result["mode"], result["full_rebuild_reason"]))
        self.assert_matches_full_rebuild(instrument)
        # A batch that would precede processed batches of its own source.
        self.put(instrument, self.rows(instrument, range(8, 9)), header=False,
                 key=f"SMPS/bronze/year=2026/month=11/{source}__batch_20261100000000.txt")
        result = self.build(instrument)
        self.assertTrue(result["full_rebuild_reason"].startswith("SMPS batch precedes"))
        self.assert_matches_full_rebuild(instrument)

    def test_neph_derives_columns_for_incoming_rows_and_guards_non_canonical_rows(self):
        instrument = "NEPH-PM25"
        self.put(instrument, self.rows(instrument, range(4)))
        self.build(instrument)
        self.put(instrument, self.rows(instrument, range(4, 7)))
        self.assertEqual("incremental", self.build(instrument)["mode"])
        last = builder.split_fields(self.silver(instrument).splitlines()[-1])
        self.assertAlmostEqual((8 + 6 % 11 / 10) / 100 * 28.6 + 2.6, float(last[-1]))
        self.assert_matches_full_rebuild(instrument)
        # A tabular export with stray quotes does not survive the derived-column
        # rewrite unchanged, so it cannot be compared after derivation.
        tabular = ["Date_Time,Major State,Scat coefficient,Sample temperature,"
                   "Enclosure temperature,Relative humidity,Atmospheric pressure",
                   '2026/11/02 00:00:00,0,9.6,""" ""25.8"" """,27.7,37.9,1012.2']
        self.put(instrument, tabular, header=False)
        result = self.build(instrument)
        self.assertEqual(("full", "a NEPH-PM25 row is not in canonical form"), (result["mode"], result["full_rebuild_reason"]))
        self.assert_matches_full_rebuild(instrument)

    def test_state_read_by_the_api_stays_small(self):
        instrument = "NO2-CAPS"
        for start in range(0, 120, 3):
            self.put(instrument, self.rows(instrument, range(start, start + 3)))
        self.build(instrument)
        self.put(instrument, self.rows(instrument, range(120, 123)))
        self.build(instrument)
        state = self.s3.objects["_pipeline_state/v1/NO2-CAPS.json"]["Body"]
        self.assertLess(len(state), 2048)
        self.assertEqual(41, len(snapshot(self.s3, instrument)["checkpoint"]["objects"]))

    def test_randomized_batch_sequences_match_full_rebuilds(self):
        modes = {"incremental": 0, "full": 0, "skipped": 0}
        for instrument in builder.INSTRUMENT_IDS:
            rng = random.Random(f"silver-{instrument}")
            # Two stems interleave keys, so new objects also sort between processed ones.
            stems = [STEMS[instrument]] if instrument == "SMPS" else [STEMS[instrument], "A" + STEMS[instrument]]
            keys = []
            for step in range(16):
                with self.subTest(instrument=instrument, step=step):
                    action = rng.random() if keys else 1
                    if action < 0.08:  # retried upload: identical bytes at the same key
                        key = rng.choice(keys)
                        self.s3.put_object(Bucket=api.BUCKET, Key=key, Body=self.s3.objects[key]["Body"])
                    elif action < 0.16:  # the same bytes again under a new key
                        body = self.s3.objects[rng.choice(keys)]["Body"].decode()
                        keys.append(self.put(instrument, body.splitlines(), stem=rng.choice(stems), header=False))
                    elif action < 0.21:  # edited in place
                        key = rng.choice(keys)
                        self.s3.put_object(Bucket=api.BUCKET, Key=key,
                                           Body=self.s3.objects[key]["Body"] + row(instrument, 99).encode() + b"\n")
                    elif action < 0.25:  # deleted
                        del self.s3.objects[keys.pop(rng.randrange(len(keys)))]
                    else:  # new rows, repeats, same-time conflicts and empty batches
                        indices = [rng.randrange(40) for _ in range(rng.randrange(0, 12))]
                        rows = [row(instrument, i, variant=int(rng.random() < 0.1)) for i in indices]
                        keys.append(self.put(instrument, rows, stem=rng.choice(stems),
                                             header=instrument != "SMPS" or not keys or rng.random() < 0.2))
                    result = self.build(instrument)
                    modes["skipped" if result.get("skipped_unchanged") else result["mode"]] += 1
                    if result.get("written"):
                        self.assert_matches_full_rebuild(instrument)
        self.assertGreater(modes["incremental"], 40)
        self.assertGreater(modes["full"], 8)


if __name__ == "__main__":
    unittest.main()
