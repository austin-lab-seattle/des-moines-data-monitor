"""Silver builder Lambda.

Consolidates each instrument's many raw bronze batch files into a single clean
file in the silver layer. For each instrument it:

* merges every bronze object except denied test/dev sources (chronological order);
* keeps only real data rows (the same `is_data_row` logic the dashboard uses, so
  headers, comment lines, and the instrument metadata preamble are filtered out);
* drops duplicate rows (the at-least-once duplicates and any re-uploads);
* writes two objects:
    {instrument}/silver/{instrument}_data.csv      column header + unique rows
    {instrument}/silver/{instrument}_metadata.txt  preamble/header + provenance

It skips unchanged input manifests. When only new Bronze objects arrived, it
parses just those objects and merges them into the published Silver CSV in one
streaming pass, using a checkpoint of per-object row counts and parsing context
saved by the previous build (see ``build_incremental``). The result is
byte-identical to a full rebuild. Changes it cannot merge exactly (modified or
deleted source objects, code changes, schema changes, an inconsistent
checkpoint) fall back to the original full consolidation, which reuses
version-checked raw batches from private daily bundles. It also publishes
counts and the default dashboard views.
Invoke on demand from the Lambda console or the CLI:

    aws lambda invoke --function-name aq-silver-builder /dev/stdout
"""

import csv
import gzip
import hashlib
from pathlib import Path
import io
import json
import math
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import boto3

s3_client = boto3.client("s3")

BUCKET = os.environ.get("S3_BUCKET", "des-moines-data-pipeline-austinlab")
INSTRUMENT_IDS = ["BC-MA200", "CO2-LICOR", "NEPH-PM25", "NO2-CAPS", "SMPS"]
MAX_WORKERS = 16

# Duwamish nephelometer conversion copied from the field team's R import code.
# The instrument's scattering coefficient is reported in 10^-6 m^-1. The R
# workflow converts it to 10^-4 m^-1 with ``/ 10 / 10`` before applying the
# Seattle-Duwamish regression.
NEPH_BSCAT_DIVISOR = 100.0
NEPH_PM25_SLOPE = 28.6
NEPH_PM25_INTERCEPT = 2.6
NEPH_RAW_BSCAT_COLUMN = "Raw Scat coefficient (10^-6 m^-1)"
NEPH_BSCAT_COLUMN = "BScat (10^-4 m^-1)"
NEPH_PM25_COLUMN = "PM2.5 (µg/m³)"
SMPS_TOTAL_CONCENTRATION_COLUMN = "Total Concentration (#/cm³)"

EPOCH_1904 = datetime(1904, 1, 1)
NO2_CANONICAL_COLUMNS = [
    "HHMMSS", "Concentration", "Loss", "Pressure", "Temperature", "Signal",
    "Span", "Status", "LastBaseline", "Timestamp", "Instrument_Timestamp",
    "PC_minus_instrument_s",
]
NEPH_CANONICAL_COLUMNS = [
    "Date_Time", "Scat coefficient", "Sample temperature", "Enclosure temperature",
    "Relative humidity", "Atmospheric pressure", "Major State", "Minor State",
    "Instrument_Date_Time", "PC_minus_instrument_s",
]
CO2_CANONICAL_COLUMNS = [
    "System_Date_(Y-M-D)", "System_Time_(h:m:s)", "CO2_(umol_mol-1)",
    "H2O_(mmol_mol-1)", "H2O_(C)", "Cell_Temp_(C)", "Cell_Pressure_(kPa)",
    "CO2_Absorption", "H2O_Absorption", "Input_Voltage_(V)", "Raw_CO2",
    "Raw_CO2_Reference", "Raw_H2O", "Raw_H2O_Reference", "Flow_Rate_(L_min-1)",
    "Timestamp_Source",
]
SERIAL_INSTRUMENT_IDS = {"NO2-CAPS", "NEPH-PM25", "CO2-LICOR"}
SERIAL_ENVELOPE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\t(.*)$"
)
PUTTY_MARKER_RE = re.compile(r"PuTTY log (\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2})")
NEPH_RAW_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),"
    r"\s*(-?[\d.]+),\s*(-?[\d.]+),\s*(-?[\d.]+),\s*(-?[\d.]+),"
    r"\s*(-?[\d.]+),(\d+),(\d+)\s*$"
)
LICOR_XML_FIELDS = [
    "celltemp", "cellpres", "co2", "co2abs", "h2o", "h2oabs",
    "h2odewpoint", "ivolt", "raw/co2", "raw/co2ref", "raw/h2o",
    "raw/h2oref", "flowrate",
]

# The field nephelometer's PuTTY capture does not include a CSV header. Its
# current eight-field stream is the same instrument output used by the older
# seven-field export, with the scattering value first and two state fields at
# the end. Supply the schema explicitly so a PuTTY log marker is never mistaken
# for the header.
NEPH_HEADERS_BY_FIELD_COUNT = {
    7: (
        "Date_Time,Major State,Scat coefficient,Sample temperature,"
        "Enclosure temperature,Relative humidity,Atmospheric pressure"
    ),
    8: (
        "Date_Time,Scat coefficient,Sample temperature,Enclosure temperature,"
        "Relative humidity,Atmospheric pressure,Major State,Minor State"
    ),
}

# Bronze currently holds a batch of June 2026 SMPS instrument test/dev runs
# alongside the real Oct Duwamish export. Exclude those specific sources by name
# so Silver stays clean. This is a denylist, not an allowlist, so automated
# ingestion of new real data flows through with no per-file maintenance. Delete
# these entries once the test objects are cleared out of Bronze.
EXCLUDED_BRONZE_SOURCES = {
    "SMPS": {
        "2026-06-17_163506_SMPS",
        "2026-06-22_100022_SMPS",
        "2026-06-22_164514_SMPS",
        "2026-06-23_102848_SMPS",
        "SMPS_3082002215001_20260625_144825",
        "SMPS_3082002215001_20260625_173616",
        "SMPS_3082002215001_20260626_173616",
    },
}


def bronze_source_name(key):
    filename = key.rsplit("/", 1)[-1]
    return filename.split("__batch_", 1)[0]


def is_excluded_bronze_key(instrument_id, key):
    return bronze_source_name(key) in EXCLUDED_BRONZE_SOURCES.get(instrument_id, set())


def list_bronze_objects(instrument_id):
    objects = []
    for page in s3_client.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f"{instrument_id}/bronze/"):
        objects.extend(obj for obj in page.get("Contents", []) if not obj["Key"].endswith((".keep", "/")))
    return sorted(objects, key=lambda obj: obj["Key"])


def list_bronze_keys(instrument_id):
    return [obj["Key"] for obj in list_bronze_objects(instrument_id)]


def download_text(key, etag=None):
    condition = {"IfMatch": etag} if etag else {}
    body = s3_client.get_object(Bucket=BUCKET, Key=key, **condition)["Body"].read()
    return key, body.decode("utf-8", errors="replace")


def object_version(obj):
    return [obj["Key"], obj.get("ETag"), obj["Size"], obj["LastModified"].isoformat()]


def load_cached_bronze(instrument_id, objects):
    """Reuse exact source text in private daily bundles, never derived values.

    A listed key/ETag/size/time and a content digest must all match. New,
    changed or corrupt entries read Bronze conditionally. Deleted entries are
    omitted. Existing consolidate/transform functions still process every row.
    """
    groups = {}
    for obj in objects:
        groups.setdefault(obj["LastModified"].strftime("%Y-%m-%d"), []).append(obj)
    def load_group(item):
        day, source_objects = item
        # Large daily JSON bundles create several full-size decode/encode
        # buffers. Their few original objects are cheaper to read directly.
        if sum(obj["Size"] for obj in source_objects) > 16 * 1024 * 1024:
            return [download_text(obj["Key"], obj.get("ETag")) for obj in source_objects], len(source_objects)
        key = f"_processing_cache/v1/{instrument_id}/bronze-{day}.json.gz"
        cached = {}
        try:
            body = s3_client.get_object(Bucket=BUCKET, Key=key)["Body"]
            try:
                with gzip.GzipFile(fileobj=body) as compressed:
                    with io.TextIOWrapper(compressed, encoding="utf-8") as reader:
                        saved = json.load(reader)
            finally:
                body.close()
            if (isinstance(saved, dict) and saved.get("schema_version") == 1
                    and saved.get("instrument_id") == instrument_id and isinstance(saved.get("objects"), dict)):
                cached = saved.get("objects", {})
        except Exception:
            pass
        entries, texts, reads = {}, [], 0
        for obj in source_objects:
            old = cached.get(obj["Key"], {})
            if not isinstance(old, dict):
                old = {}
            text = old.get("text")
            if (old.get("version") != object_version(obj) or not isinstance(text, str)
                    or old.get("sha256") != hashlib.sha256(text.encode()).hexdigest()):
                _, text = download_text(obj["Key"], obj.get("ETag"))
                reads += 1
            entries[obj["Key"]] = {"version": object_version(obj), "text": text,
                "sha256": hashlib.sha256(text.encode()).hexdigest()}
            texts.append((obj["Key"], text))
        if entries != cached:
            try:
                bundle = io.BytesIO()
                with gzip.GzipFile(fileobj=bundle, mode="wb", mtime=0) as compressed:
                    with io.TextIOWrapper(compressed, encoding="utf-8") as writer:
                        json.dump({"schema_version": 1, "instrument_id": instrument_id, "objects": entries}, writer)
                s3_client.put_object(Bucket=BUCKET, Key=key,
                    Body=bundle.getvalue(),
                    ContentType="application/gzip")
            except Exception as exc:
                print(f"Optional Bronze bundle write failed for {instrument_id}: {exc}")
        return texts, reads
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        loaded = list(pool.map(load_group, groups.items()))
    return sorted((text for texts, _ in loaded for text in texts), key=lambda item: item[0]), sum(reads for _, reads in loaded)


# --- Row detection: mirrors lambda_api.py ---------------------------------

def clean_field(field):
    return field.strip().lstrip("\ufeff").strip('"').strip()


def split_fields(line):
    if "\t" in line:
        return [clean_field(field) for field in line.split("\t")]
    try:
        return [clean_field(field) for field in next(csv.reader([line]))]
    except csv.Error:
        return []


def is_float(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def csv_line(fields):
    """Serialize one Silver row without adding a trailing newline."""
    output = io.StringIO(newline="")
    csv.writer(output, lineterminator="").writerow(fields)
    return output.getvalue()


def compact_number(value):
    """Return a stable, readable representation for a derived numeric value."""
    return format(value, ".12g")


def parse_local_timestamp(value):
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def format_local_timestamp(value):
    return value.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def seconds_between(received_at, instrument_time):
    return compact_number(
        (received_at.replace(tzinfo=None) - instrument_time.replace(tzinfo=None)).total_seconds()
    )


def unwrap_serial_envelope(line):
    """Return (PC time, exact raw payload) for a field-logger Bronze row."""
    match = SERIAL_ENVELOPE_RE.match(line)
    if not match:
        return None, line
    return parse_local_timestamp(match.group(1)), match.group(2)


def parse_raw_no2(payload, received_at=None):
    parts = [part.strip() for part in payload.split(",")]
    if len(parts) != 9:
        return None
    try:
        values = [float(part) for part in parts]
    except ValueError:
        return None
    if not all(math.isfinite(value) for value in values):
        return None
    # The CAPS time field has been seen as 1904-epoch seconds and, after an
    # instrument setup change, as a bare HHMMSS reading. Decode the epoch form so
    # historical rows are unchanged; otherwise keep the raw token and use the PC
    # receipt time as the reporting stamp, leaving the instrument clock blank for
    # the field team to confirm.
    try:
        epoch_time = EPOCH_1904 + timedelta(seconds=values[0])
    except (ValueError, OverflowError):
        epoch_time = None
    if epoch_time is not None and 2000 <= epoch_time.year <= 2100:
        reporting_time = received_at or epoch_time
        fields = [epoch_time.strftime("%H%M%S")] + [
            compact_number(value) for value in values[1:]
        ] + [
            format_local_timestamp(reporting_time),
            format_local_timestamp(epoch_time),
            seconds_between(reporting_time, epoch_time),
        ]
        return csv_line(NO2_CANONICAL_COLUMNS), csv_line(fields)
    if received_at is None:
        return None
    fields = [parts[0]] + [
        compact_number(value) for value in values[1:]
    ] + [
        format_local_timestamp(received_at),
        "",
        "",
    ]
    return csv_line(NO2_CANONICAL_COLUMNS), csv_line(fields)


def parse_raw_neph(payload, received_at=None):
    match = NEPH_RAW_RE.search(payload.replace("\x00", ""))
    if not match:
        return None
    try:
        instrument_time = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    reporting_time = received_at or instrument_time
    fields = [format_local_timestamp(reporting_time)] + list(match.groups()[1:]) + [
        format_local_timestamp(instrument_time),
        seconds_between(reporting_time, instrument_time),
    ]
    return csv_line(NEPH_CANONICAL_COLUMNS), csv_line(fields)


def parse_raw_licor(payload, received_at=None, timestamp_source=None):
    start = payload.find("<li850>")
    end = payload.rfind("</li850>")
    if start < 0 or end < 0 or received_at is None:
        return None
    try:
        root = ET.fromstring(payload[start:end + len("</li850>")])
    except ET.ParseError:
        return None
    data = root.find("data")
    if data is None:
        return None
    values = [data.findtext(name) for name in LICOR_XML_FIELDS]
    if any(value is None for value in values):
        return None
    by_name = dict(zip(LICOR_XML_FIELDS, (value.strip() for value in values)))
    fields = [
        received_at.strftime("%Y-%m-%d"), received_at.strftime("%H:%M:%S"),
        by_name["co2"], by_name["h2o"], by_name["h2odewpoint"],
        by_name["celltemp"], by_name["cellpres"], by_name["co2abs"],
        by_name["h2oabs"], by_name["ivolt"], by_name["raw/co2"],
        by_name["raw/co2ref"], by_name["raw/h2o"], by_name["raw/h2oref"],
        by_name["flowrate"], timestamp_source or "pc_received_at",
    ]
    return csv_line(CO2_CANONICAL_COLUMNS), csv_line(fields)


def normalize_serial_record(
    instrument_id,
    line,
    source_header=None,
    fallback_received_at=None,
    fallback_timestamp_source=None,
):
    """Normalize one serial-instrument Bronze row into a stable Silver schema."""
    received_at, payload = unwrap_serial_envelope(line)
    if received_at is None:
        received_at = fallback_received_at
    if instrument_id == "NO2-CAPS":
        raw = parse_raw_no2(payload, received_at)
        if raw:
            return raw
        fields = split_fields(payload)
        if len(fields) >= 10 and re.match(r"^\d{6}$", fields[0]) and is_float(fields[3]):
            if len(fields) >= len(NO2_CANONICAL_COLUMNS):
                return csv_line(NO2_CANONICAL_COLUMNS), csv_line(fields[:len(NO2_CANONICAL_COLUMNS)])
            instrument_stamp = fields[9]
            return csv_line(NO2_CANONICAL_COLUMNS), csv_line(
                fields[:10] + [instrument_stamp, ""]
            )
        return None
    if instrument_id == "NEPH-PM25":
        raw = parse_raw_neph(payload, received_at)
        if raw:
            return raw
        return normalize_tabular_neph(payload, source_header)
    if instrument_id == "CO2-LICOR":
        raw = parse_raw_licor(
            payload,
            received_at,
            "pc_received_at" if SERIAL_ENVELOPE_RE.match(line) else fallback_timestamp_source,
        )
        if raw:
            return raw
        return normalize_tabular_licor(payload, source_header)
    return None


def normalized_column_name(value):
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def normalize_tabular_licor(payload, source_header):
    """Map existing LI-COR tab exports into the same canonical Silver schema."""
    fields = split_fields(payload)
    columns = split_fields(source_header) if source_header else []
    if len(fields) < 3 or len(columns) != len(fields):
        return None
    if not (
        re.match(r"^\d{4}-\d{1,2}-\d{1,2}$", fields[0])
        and re.match(r"^\d{1,2}:\d{1,2}:\d{1,2}$", fields[1])
    ):
        return None
    normalized = [normalized_column_name(column) for column in columns]

    def find_value(*terms, exclude=()):
        for index, name in enumerate(normalized):
            if all(term in name for term in terms) and not any(term in name for term in exclude):
                return fields[index]
        return ""

    canonical = [
        fields[0], fields[1],
        find_value("co", "mol", exclude=("absorption", "raw")),
        find_value("h", "o", "mmol", exclude=("absorption", "raw")),
        find_value("h", "o", "c", exclude=("cell", "absorption", "raw")),
        find_value("cell", "temp"), find_value("cell", "pressure"),
        find_value("co", "absorption"), find_value("h", "o", "absorption"),
        find_value("input", "voltage"), find_value("raw", "co", exclude=("reference",)),
        find_value("raw", "co", "reference"), find_value("raw", "h", "o", exclude=("reference",)),
        find_value("raw", "h", "o", "reference"), find_value("flow", "rate"),
        "instrument_export",
    ]
    return csv_line(CO2_CANONICAL_COLUMNS), csv_line(canonical)


def normalize_tabular_neph(payload, source_header):
    """Map old seven/eight-field nephelometer exports to one Silver schema."""
    fields = split_fields(payload)
    columns = split_fields(source_header) if source_header else []
    if len(fields) < 7 or len(columns) != len(fields):
        return None
    normalized = [normalized_column_name(column) for column in columns]

    def value(*terms):
        for index, name in enumerate(normalized):
            if all(term in name for term in terms):
                return fields[index]
        return ""

    timestamp = value("date", "time")
    scat = value("scat")
    if not timestamp or not is_float(scat):
        return None
    instrument_timestamp = value("instrument", "date", "time") or timestamp
    canonical = [
        timestamp, scat, value("sample", "temp"), value("enclosure", "temp"),
        value("relative", "humidity"), value("atmospheric", "pressure"),
        value("major", "state"), value("minor", "state"), instrument_timestamp,
        value("pc", "minus", "instrument"),
    ]
    return csv_line(NEPH_CANONICAL_COLUMNS), csv_line(canonical)


def transform_silver(instrument_id, header, data_rows):
    """Apply instrument-specific cleaning and derived measurements.

    Bronze remains immutable. Transformations happen only in the consolidated
    Silver output, where their column names make the units and provenance clear.
    """
    if not header:
        return header, data_rows

    columns = split_fields(header)
    if instrument_id == "SMPS":
        columns = [
            SMPS_TOTAL_CONCENTRATION_COLUMN
            if column.lower().startswith("total concentration")
            else column
            for column in columns
        ]
        return csv_line(columns), data_rows

    if instrument_id != "NEPH-PM25":
        return header, data_rows

    try:
        scat_index = next(
            index
            for index, column in enumerate(columns)
            if column.strip().lower() in {"scat coefficient", "bscat"}
        )
    except StopIteration:
        return header, data_rows

    columns[scat_index] = NEPH_RAW_BSCAT_COLUMN
    transformed_rows = []
    for raw_line in data_rows:
        fields = split_fields(raw_line)
        if len(fields) != len(columns) or not is_float(fields[scat_index]):
            # Consolidation already guards the schema. Keep a defensive fallback
            # so one malformed value cannot prevent the full Silver rebuild.
            fields.extend(["", ""])
        else:
            bscat = float(fields[scat_index]) / NEPH_BSCAT_DIVISOR
            pm25 = (bscat * NEPH_PM25_SLOPE) + NEPH_PM25_INTERCEPT
            fields.extend([compact_number(bscat), compact_number(pm25)])
        transformed_rows.append(csv_line(fields))

    columns.extend([NEPH_BSCAT_COLUMN, NEPH_PM25_COLUMN])
    return csv_line(columns), transformed_rows


def is_data_row(instrument_id, line):
    stripped = line.strip().lstrip("\ufeff")
    if not stripped or stripped.startswith(('%', '#')):
        return False

    fields = split_fields(stripped)
    if not fields or not any(fields):
        return False

    first = fields[0]
    second = fields[1] if len(fields) > 1 else ""

    if instrument_id == "BC-MA200":
        return len(fields) > 10 and first.upper().startswith("MA") and second.isdigit()
    if instrument_id == "CO2-LICOR":
        # The Li-Cor does not zero-pad hours/minutes (e.g. 18:0:00), so accept
        # 1- or 2-digit time components.
        return (
            len(fields) >= 3
            and re.match(r"^\d{4}-\d{1,2}-\d{1,2}$", first)
            and re.match(r"^\d{1,2}:\d{1,2}:\d{1,2}$", second)
        )
    if instrument_id == "NEPH-PM25":
        return (
            len(fields) >= 3
            and re.match(
                r"^\d{4}[-/]\d{2}[-/]\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?$",
                first,
            )
            and is_float(second)
        )
    if instrument_id == "NO2-CAPS":
        return len(fields) >= 10 and re.match(r"^\d{6}$", first) and is_float(fields[3])
    if instrument_id == "SMPS":
        return (
            len(fields) > 40
            and first.isdigit()
            and re.match(r"^\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2}:\d{2}$", second)
        )
    return False


class IncrementalNotApplicable(Exception):
    """The Bronze changes cannot be merged exactly; replay the full history."""


def new_parse_state(instrument_id):
    """Parsing context that crosses Bronze object boundaries.

    SMPS carries each source's latest column header, because later batches of
    a source omit it, plus the union schema. Every other instrument fixes its
    header and field count at the first data row; ``first_data_key`` records
    the object holding that row, and ``header_at_first_row`` whether the
    header was already known there.
    """
    if instrument_id == "SMPS":
        return {"source_headers": {}, "union_columns": [], "union_first_keys": []}
    return {"header": None, "expected_fields": None, "first_data_key": None, "header_at_first_row": None}


def iter_smps_objects(ordered_texts, state, batch_size=None):
    """Yield (key, records, metadata_lines, schema_mismatches) per SMPS object.

    Records are (source_header, fields) pairs and metadata lines are every
    non-data line in order; nothing is de-duplicated here. ``state`` carries
    the per-source headers across objects and is updated in place.
    """
    source_headers = state["source_headers"]
    for key, text in ordered_texts:
        source = bronze_source_name(key)
        current_header = source_headers.get(source)
        last_nondata = None
        records, metadata, schema_mismatches = [], [], 0
        for raw in (text.splitlines() if isinstance(text, str) else text):
            if batch_size and len(records) + len(metadata) >= batch_size:
                yield key, records, metadata, schema_mismatches
                records, metadata, schema_mismatches = [], [], 0
            line = raw.rstrip("\r")
            if is_data_row("SMPS", line):
                fields = split_fields(line)
                candidate = split_fields(last_nondata) if last_nondata else []
                if len(candidate) == len(fields):
                    current_header = candidate
                    source_headers[source] = candidate
                elif current_header is None:
                    current_header = source_headers.get(source)
                if current_header is None or len(current_header) != len(fields):
                    schema_mismatches += 1
                    continue
                records.append((current_header, fields))
            elif line.strip():
                last_nondata = line
                metadata.append(line)
        yield key, records, metadata, schema_mismatches


def unify_smps_record(union_index, width, source_header, fields):
    unified = [""] * width
    for column, value in zip(source_header, fields):
        unified[union_index[column]] = value
    return csv_line(unified)


def consolidate_smps(ordered_texts, segments=None, state=None):
    """Union changing SMPS schemas instead of dropping valid rollover rows.

    SMPS exports in Bronze contain different particle-bin counts (currently 146
    and 234 fields). Incremental batches after the first also omit the header.
    Keep a header per source file, form a stable union by column name, and fill
    absent columns with blanks so all valid scans survive in one Silver CSV.
    """
    state = new_parse_state("SMPS") if state is None else state
    records = []
    metadata = []
    seen_meta = set()
    schema_mismatches = 0
    counts = {}

    for key, object_records, object_metadata, object_mismatches in iter_smps_objects(
        ordered_texts, state
    ):
        schema_mismatches += object_mismatches
        records.extend((key, source_header, fields) for source_header, fields in object_records)
        new_metadata = 0
        for line in object_metadata:
            if line not in seen_meta:
                seen_meta.add(line)
                metadata.append(line)
                new_metadata += 1
        counts[key] = {"accepted": len(object_records), "rows": 0,
                       "metadata": new_metadata, "mismatches": object_mismatches}

    union_columns = []
    union_index = {}
    union_first_keys = []
    for key, source_header, _fields in records:
        for column in source_header:
            if column not in union_index:
                union_index[column] = len(union_columns)
                union_columns.append(column)
                union_first_keys.append(key)

    data_rows = []
    seen_rows = set()
    duplicates = 0
    for key, source_header, fields in records:
        line = unify_smps_record(union_index, len(union_columns), source_header, fields)
        if line in seen_rows:
            duplicates += 1
        else:
            seen_rows.add(line)
            data_rows.append(line)
            counts[key]["rows"] += 1

    # Where each union column first appeared: an incremental batch may only
    # reuse columns that first appeared earlier, or the union order would move.
    state["union_columns"] = union_columns
    state["union_first_keys"] = union_first_keys
    if segments is not None:
        segments.update(counts)
    header = csv_line(union_columns) if union_columns else None
    return (
        header,
        data_rows,
        metadata,
        len(records),
        duplicates,
        schema_mismatches,
    )


def iter_consolidated_objects(instrument_id, ordered_texts, state, batch_size=None):
    """Yield (key, rows, metadata_lines, schema_mismatches) per non-SMPS object.

    ``rows`` are the normalized Silver lines that passed the schema check, in
    order, before de-duplication and before transform_silver. ``state`` holds
    the header and field count fixed by the first data row and is updated in
    place, so a full rebuild and an incremental batch run identical code.
    """
    for key, text in ordered_texts:
        rows, metadata = [], []
        schema_mismatches = 0

        def accept_data(row_header, row_line):
            nonlocal schema_mismatches
            fields = split_fields(row_line)
            if state["header"] is None and row_header:
                state["header"] = row_header
                state["expected_fields"] = len(split_fields(row_header))
            if state["expected_fields"] is None:
                state["expected_fields"] = len(fields)
            if state["first_data_key"] is None:
                state["first_data_key"] = key
                state["header_at_first_row"] = state["header"] is not None
            if len(fields) != state["expected_fields"]:
                schema_mismatches += 1
                return
            rows.append(row_line)

        last_nondata = None
        putty_started_at = None
        putty_xml_index = 0
        neph_clock_adjustment = None
        for raw in (text.splitlines() if isinstance(text, str) else text):
            if batch_size and len(rows) + len(metadata) >= batch_size:
                yield key, rows, metadata, schema_mismatches
                rows, metadata, schema_mismatches = [], [], 0
            line = raw.rstrip("\r")
            marker = PUTTY_MARKER_RE.search(line)
            if marker:
                putty_started_at = datetime.strptime(
                    marker.group(1), "%Y.%m.%d %H:%M:%S"
                )
                putty_xml_index = 0
                neph_clock_adjustment = None

            if instrument_id in SERIAL_INSTRUMENT_IDS:
                fallback_received_at = None
                fallback_source = None
                if instrument_id == "CO2-LICOR" and "<li850>" in line and putty_started_at:
                    # Legacy PuTTY XML has no row timestamp. A one-second cadence
                    # is the instrument's observed stream rate. Keep the source
                    # label in Silver so this inference is never mistaken for a
                    # directly observed timestamp.
                    fallback_received_at = putty_started_at + timedelta(seconds=putty_xml_index)
                    fallback_source = "inferred_from_putty_start_1s"
                    putty_xml_index += 1
                elif instrument_id == "NEPH-PM25" and putty_started_at:
                    _envelope_time, neph_payload = unwrap_serial_envelope(line)
                    neph_match = NEPH_RAW_RE.search(neph_payload.replace("\x00", ""))
                    if _envelope_time is None and neph_match:
                        instrument_time = datetime.strptime(
                            neph_match.group(1), "%Y-%m-%d %H:%M:%S"
                        )
                        if neph_clock_adjustment is None:
                            observed_delta = (putty_started_at - instrument_time).total_seconds()
                            # PuTTY markers are session-level, not exact row
                            # timestamps. Only repair unmistakable whole-hour
                            # clock errors; never add the normal few-second gap.
                            if abs(observed_delta) >= 6 * 3600:
                                neph_clock_adjustment = timedelta(
                                    hours=round(observed_delta / 3600)
                                )
                            else:
                                neph_clock_adjustment = timedelta(0)
                        fallback_received_at = instrument_time + neph_clock_adjustment
                normalized = normalize_serial_record(
                    instrument_id,
                    line,
                    source_header=last_nondata,
                    fallback_received_at=fallback_received_at,
                    fallback_timestamp_source=fallback_source,
                )
                if normalized:
                    row_header, row_line = normalized
                    accept_data(row_header, row_line)
                    continue
                if line.strip():
                    last_nondata = line
                    metadata.append(line)
                continue

            if is_data_row(instrument_id, line):
                fields = split_fields(line)
                if state["header"] is None:
                    candidate_fields = split_fields(last_nondata) if last_nondata else []
                    if len(candidate_fields) == len(fields):
                        state["header"] = last_nondata
                    elif instrument_id == "NEPH-PM25":
                        state["header"] = NEPH_HEADERS_BY_FIELD_COUNT.get(len(fields))
                    if state["header"]:
                        state["expected_fields"] = len(split_fields(state["header"]))
                accept_data(state["header"], line)
            elif line.strip():
                last_nondata = line
                metadata.append(line)
        yield key, rows, metadata, schema_mismatches


def consolidate(instrument_id, ordered_texts, segments=None, state=None):
    """Return (header, data_rows, metadata_lines, total_rows, duplicates, schema_mismatches).

    Rows and metadata lines keep their first occurrence in Bronze key order.
    When given, ``segments`` receives per-object counts of the rows and
    metadata lines first seen in that object, and ``state`` the final parsing
    context: together, the checkpoint later runs extend incrementally.
    """
    if instrument_id == "SMPS":
        return consolidate_smps(ordered_texts, segments=segments, state=state)

    state = new_parse_state(instrument_id) if state is None else state
    data_rows = []
    seen_rows = set()
    metadata = []
    seen_meta = set()
    total = 0
    duplicates = 0
    schema_mismatches = 0

    for key, rows, object_metadata, object_mismatches in iter_consolidated_objects(
        instrument_id, ordered_texts, state
    ):
        schema_mismatches += object_mismatches
        total += len(rows)
        new_rows = 0
        for row_line in rows:
            if row_line in seen_rows:
                duplicates += 1
            else:
                seen_rows.add(row_line)
                data_rows.append(row_line)
                new_rows += 1
        new_metadata = 0
        for line in object_metadata:
            if line not in seen_meta:
                seen_meta.add(line)
                metadata.append(line)
                new_metadata += 1
        if segments is not None:
            segments[key] = {"accepted": len(rows), "rows": new_rows,
                             "metadata": new_metadata, "mismatches": object_mismatches}

    return state["header"], data_rows, metadata, total, duplicates, schema_mismatches


METADATA_MARKER = "# --- header / preamble lines from bronze ---"


def metadata_body(instrument_id, preamble, stats):
    """Return the metadata sidecar; ``preamble`` holds newline-terminated Bronze lines."""
    meta_lines = [
        f"# Silver metadata for {instrument_id}",
        f"# generated_at: {datetime.now(timezone.utc).isoformat()}",
        f"# bronze_objects: {stats['objects']}",
        f"# data_rows_total: {stats['total']}",
        f"# data_rows_unique: {stats['unique']}",
        f"# duplicates_removed: {stats['duplicates']}",
        f"# expected_fields: {stats.get('expected_fields') or ''}",
        f"# schema_mismatches_skipped: {stats.get('schema_mismatches', 0)}",
        f"# excluded_objects: {stats.get('excluded_objects', 0)}",
        f"# excluded_sources: {', '.join(stats.get('excluded_sources') or []) or 'none'}",
        METADATA_MARKER,
    ]
    return "\n".join(meta_lines) + "\n" + preamble


def publish_silver(instrument_id, data_body, meta_body, data_bytes=None, if_match=None,
                   appended_rows=None, previous_rows=None):
    """Publish Silver, its chronological index and metadata; return their ETags.

    ``if_match`` makes the Silver write conditional on the version an
    incremental merge read, so an overlapping build is never overwritten by a
    merge computed from an older Silver.
    """
    import lambda_api as api
    # Finish expensive sorting/chunk uploads while the previous Silver and
    # index still match. The new manifest commits immediately after Silver,
    # rather than leaving page requests waiting for all Gold computations.
    prepared_index = api.observation_index.publish(
        api, instrument_id, data_body, None, defer_manifest=True,
        previous_etag=if_match, previous_rows=previous_rows, appended_rows=appended_rows,
    )
    if not isinstance(data_body, str):
        data_body.seek(0)
    condition = {"IfMatch": if_match} if if_match else {}
    uploaded = s3_client.put_object(
        Bucket=BUCKET,
        Key=f"{instrument_id}/silver/{instrument_id}_data.csv",
        Body=(data_body.encode("utf-8") if isinstance(data_body, str) else data_body) if data_bytes is None else data_bytes,
        ContentType="text/csv; charset=utf-8",
        **condition,
    )
    api.observation_index.commit(api, instrument_id, prepared_index, uploaded["ETag"])
    metadata = s3_client.put_object(
        Bucket=BUCKET,
        Key=f"{instrument_id}/silver/{instrument_id}_metadata.txt",
        Body=meta_body.encode("utf-8"),
        ContentType="text/plain; charset=utf-8",
    )
    return uploaded["ETag"], metadata["ETag"]


def write_silver(instrument_id, header, data_rows, metadata, stats):
    data_body = ""
    if header:
        data_body += header + "\n"
    data_body += "\n".join(data_rows) + ("\n" if data_rows else "")
    preamble = "".join(line + "\n" for line in metadata)
    silver_etag, metadata_etag = publish_silver(
        instrument_id, data_body, metadata_body(instrument_id, preamble, stats)
    )
    return data_body, silver_etag, metadata_etag


# --- Incremental checkpoint --------------------------------------------------
#
# The checkpoint lists every Bronze object a successful build consumed, with
# its version and the number of Silver rows and metadata lines it contributed
# first (its segment), plus the parsing context that crosses object
# boundaries. It is written only after Silver is published, and the state file
# that the API reads stays small because the list lives in its own object.

CHECKPOINT_SCHEMA_VERSION = 1
MISSING_OBJECT_CODES = {"404", "NoSuchKey", "NotFound"}
CONFLICT_CODES = {"PreconditionFailed", "412", "ConditionalRequestConflict", "409"}


def error_code(exc):
    return getattr(exc, "response", {}).get("Error", {}).get("Code")


def source_fingerprint(versions):
    return hashlib.sha256(json.dumps(versions).encode()).hexdigest()


def checkpoint_key(instrument_id):
    return f"_pipeline_state/v1/{instrument_id}.checkpoint.json.gz"


def checkpoint_entry(obj, included, raw_rows, counts=None):
    entry = {"key": obj["Key"], "etag": obj.get("ETag"), "size": obj["Size"],
             "modified": obj["LastModified"].isoformat(), "included": included,
             "raw_rows": raw_rows, "accepted": 0, "rows": 0, "metadata": 0, "mismatches": 0}
    entry.update(counts or {})
    return entry


def write_checkpoint(instrument_id, checkpoint):
    blob = gzip.compress(json.dumps(checkpoint, separators=(",", ":")).encode(), mtime=0)
    stored = s3_client.put_object(Bucket=BUCKET, Key=checkpoint_key(instrument_id), Body=blob,
                                  ContentType="application/gzip")
    return {"key": checkpoint_key(instrument_id), "etag": stored["ETag"],
            "sha256": hashlib.sha256(blob).hexdigest()}


def read_checkpoint(instrument_id, previous):
    reference = previous.get("checkpoint")
    if not isinstance(reference, dict) or reference.get("key") != checkpoint_key(instrument_id):
        raise IncrementalNotApplicable("no incremental checkpoint")
    try:
        blob = s3_client.get_object(Bucket=BUCKET, Key=reference["key"],
                                    IfMatch=reference["etag"])["Body"].read()
    except Exception as exc:
        if error_code(exc) in MISSING_OBJECT_CODES | CONFLICT_CODES:
            raise IncrementalNotApplicable("checkpoint is missing or was replaced") from exc
        raise
    if hashlib.sha256(blob).hexdigest() != reference.get("sha256"):
        raise IncrementalNotApplicable("checkpoint digest does not match the state")
    checkpoint = json.loads(gzip.decompress(blob))
    if (checkpoint.get("schema_version") != CHECKPOINT_SCHEMA_VERSION
            or checkpoint.get("instrument_id") != instrument_id):
        raise IncrementalNotApplicable("unsupported checkpoint")
    return checkpoint


def iter_lines(body, chunk_size=8 * 1024 * 1024):
    """Yield the newline-separated lines of a streamed S3 body."""
    pending = b""
    try:
        while True:
            chunk = body.read(chunk_size)
            if not chunk:
                break
            parts = (pending + chunk).split(b"\n")
            pending = parts.pop()
            yield from parts
    finally:
        body.close()
    if pending:
        yield pending


def merge_first_occurrences(existing, existing_segments, new_segments, emit):
    """Replay first-occurrence de-duplication over key-ordered Bronze segments.

    ``existing`` streams the published lines, already unique, which
    ``existing_segments`` ([(key, count)] in key order) attribute to the
    Bronze object that first produced them. ``new_segments`` ([(key, lines)])
    hold new objects' lines, possibly repeated. The emitted lines equal a
    first-occurrence de-duplication of all segments concatenated in key order,
    exactly what a full rebuild produces, yet only new lines are held in
    memory: each historical line is compared with them and streamed through.
    Returns {key: lines kept}.
    """
    candidates = {line for _key, lines in new_segments for line in lines}
    seen = set()
    kept = {}
    for key, is_new, payload in sorted(
        [(key, False, count) for key, count in existing_segments]
        + [(key, True, lines) for key, lines in new_segments],
        key=lambda segment: segment[0],
    ):
        count = 0
        if is_new:
            for line in payload:
                if line not in seen:
                    seen.add(line)
                    emit(line)
                    count += 1
        else:
            for _ in range(payload):
                line = next(existing, None)
                if line is None:
                    raise IncrementalNotApplicable("Silver has fewer lines than its checkpoint")
                if line in candidates:
                    if line in seen:
                        continue  # a new, earlier Bronze object now holds the first occurrence
                    seen.add(line)
                emit(line)
                count += 1
        kept[key] = count
    if next(existing, None) is not None:
        raise IncrementalNotApplicable("Silver has more lines than its checkpoint")
    return kept


def changed_bronze(instrument_id, previous_by_key, objects):
    """Return the Bronze objects to read: new ones, and changed excluded ones.

    Removing or replacing an included object's rows needs the full history,
    because another object may hold the same rows. Excluded objects only add
    to the Bronze row count, so they are simply re-counted. A re-PUT of
    identical bytes (same ETag and size, new LastModified) changes nothing.
    """
    current_by_key = {obj["Key"]: obj for obj in objects}
    reads = []
    for key, entry in previous_by_key.items():
        obj = current_by_key.get(key)
        included = not is_excluded_bronze_key(instrument_id, key)
        if obj is None:
            if included:
                raise IncrementalNotApplicable(f"Bronze object deleted: {key}")
        elif [obj.get("ETag"), obj["Size"]] != [entry["etag"], entry["size"]]:
            if included:
                raise IncrementalNotApplicable(f"Bronze object modified: {key}")
            reads.append(obj)
    return reads + [obj for obj in objects if obj["Key"] not in previous_by_key]


def parse_new_objects(instrument_id, new_texts, parse_state, included_previous):
    """Parse new Bronze objects exactly as a full rebuild would parse them.

    Returns ([(key, rows, metadata_lines, mismatches)], old_header, new_header)
    with SMPS rows already mapped onto the union schema. Raises when an object's
    position in key order would change how already processed objects parse.
    """
    if instrument_id == "SMPS":
        # Batches of a source continue its header chain, so they must follow
        # its processed batches. A batch may only use union columns that first
        # appeared in an earlier object; otherwise the column order moves.
        latest_by_source = {bronze_source_name(entry["key"]): entry["key"] for entry in included_previous}
        for key, _text in new_texts:
            if latest_by_source.get(bronze_source_name(key), "") > key:
                raise IncrementalNotApplicable(f"SMPS batch precedes processed batches of its source: {key}")
        union = parse_state["union_columns"]
        first_keys = dict(zip(union, parse_state["union_first_keys"]))
        union_index = {column: index for index, column in enumerate(union)}
        parsed = []
        for key, records, metadata, mismatches in iter_smps_objects(new_texts, parse_state):
            for source_header in {id(header): header for header, _fields in records}.values():
                if any(first_keys.get(column) is None or first_keys[column] > key for column in source_header):
                    raise IncrementalNotApplicable("the SMPS column union would change")
            parsed.append((key, [unify_smps_record(union_index, len(union), source_header, fields)
                                 for source_header, fields in records], metadata, mismatches))
        header = csv_line(union) if union else None
        return parsed, header, header

    old_header = parse_state["header"]
    fixed = (parse_state["header"], parse_state["expected_fields"])
    first_data_key = parse_state["first_data_key"]
    early = [item for item in new_texts if first_data_key is not None and item[0] < first_data_key]
    parsed = []
    if early:
        # Objects sorting before all processed data are parsed from an empty
        # context, as a full rebuild would. That is only safe if they settle
        # on the header the first data object already had at its first row,
        # so no processed object would parse differently.
        early_state = new_parse_state(instrument_id)
        parsed = list(iter_consolidated_objects(instrument_id, early, early_state))
        if early_state["first_data_key"] is not None:
            if (not parse_state["header_at_first_row"]
                    or (early_state["header"], early_state["expected_fields"]) != fixed):
                raise IncrementalNotApplicable("a new Bronze object before the first data would change the header")
            parse_state["first_data_key"] = early_state["first_data_key"]
            parse_state["header_at_first_row"] = early_state["header_at_first_row"]
    parsed += iter_consolidated_objects(instrument_id, new_texts[len(early):], parse_state)
    if first_data_key is not None and (parse_state["header"], parse_state["expected_fields"]) != fixed:
        raise IncrementalNotApplicable("the Silver header would change")
    return parsed, old_header, parse_state["header"]


def build_incremental(instrument_id, objects, previous, fingerprint, code_version, api):
    with tempfile.TemporaryFile(mode="w+b") as output:
        return _build_incremental(instrument_id, objects, previous, fingerprint, code_version, api, output)


def _build_incremental(instrument_id, objects, previous, fingerprint, code_version, api, output):
    """Merge new Bronze objects into the published Silver without replaying history.

    Only new Bronze objects are downloaded and parsed, continuing from the
    parsing context the previous build saved. The current Silver CSV and its
    metadata are then streamed once: each historical line is compared with the
    incoming lines and passed through, and new lines are placed at their Bronze
    key position, so the output is byte-identical to a full rebuild (Bronze
    key order, first occurrence wins). Duplicate detection holds only the
    incoming lines in memory. Raises IncrementalNotApplicable whenever that
    equivalence cannot be guaranteed.
    """
    checkpoint = read_checkpoint(instrument_id, previous)
    if (checkpoint.get("builder_version") != code_version
            or previous.get("builder_version") != code_version):
        raise IncrementalNotApplicable("builder or reader code changed")
    entries = checkpoint["objects"]
    if source_fingerprint([[entry["key"], entry["etag"], entry["size"], entry["modified"]]
                           for entry in entries]) != previous.get("source_fingerprint"):
        raise IncrementalNotApplicable("checkpoint does not describe the last build")
    silver_key = f"{instrument_id}/silver/{instrument_id}_data.csv"
    metadata_key = f"{instrument_id}/silver/{instrument_id}_metadata.txt"
    silver_etag = checkpoint.get("silver_etag")
    if not silver_etag or silver_etag != previous.get("silver_etag"):
        raise IncrementalNotApplicable("no published Silver to extend")
    try:
        current_etag = s3_client.head_object(Bucket=BUCKET, Key=silver_key)["ETag"]
    except Exception as exc:
        if error_code(exc) in MISSING_OBJECT_CODES:
            raise IncrementalNotApplicable("Silver is missing") from exc
        raise
    if current_etag != silver_etag:
        raise IncrementalNotApplicable("Silver changed after the last checkpoint")

    def excluded(key):
        return is_excluded_bronze_key(instrument_id, key)

    previous_by_key = {entry["key"]: entry for entry in entries}
    reads = changed_bronze(instrument_id, previous_by_key, objects)
    texts = {}
    if reads:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            texts = dict(pool.map(lambda obj: download_text(obj["Key"], obj.get("ETag")), reads))
    # Same detector as the legacy summary, including excluded test/dev sources.
    raw_rows = {key: sum(1 for line in text.splitlines() if api.is_data_row(instrument_id, line))
                for key, text in texts.items()}
    new_texts = sorted((key, text) for key, text in texts.items()
                       if key not in previous_by_key and not excluded(key))
    del texts

    included_previous = [entry for entry in entries if not excluded(entry["key"])]
    parse_state = checkpoint["parse_state"]
    parsed, old_header, new_header = parse_new_objects(instrument_id, new_texts, parse_state, included_previous)
    del new_texts

    old_post_header = transform_silver(instrument_id, old_header, [])[0]
    new_post_header = transform_silver(instrument_id, new_header, [])[0]
    new_row_segments, new_metadata_segments = [], []
    incoming_rows = incoming_mismatches = 0
    object_counts = {}
    for key, rows, metadata, mismatches in parsed:
        # Silver de-duplicates before deriving NEPH columns. Canonical rows map
        # one-to-one onto derived rows, so comparing derived rows is the same.
        if instrument_id == "NEPH-PM25" and any(csv_line(split_fields(row)) != row for row in rows):
            raise IncrementalNotApplicable("a NEPH-PM25 row is not in canonical form")
        incoming_rows += len(rows)
        incoming_mismatches += mismatches
        object_counts[key] = (len(rows), mismatches)
        transformed = transform_silver(instrument_id, new_header, rows)[1]
        new_row_segments.append((key, [row.encode("utf-8") for row in transformed]))
        new_metadata_segments.append((key, metadata))
    del parsed

    lines = iter_lines(s3_client.get_object(Bucket=BUCKET, Key=silver_key, IfMatch=silver_etag)["Body"])
    if old_post_header is not None and next(lines, None) != old_post_header.encode("utf-8"):
        raise IncrementalNotApplicable("Silver header does not match its checkpoint")
    if new_post_header is not None:
        output.write(new_post_header.encode("utf-8") + b"\n")

    # Later source segments preserve every historical source_index. Capture
    # only rows actually emitted after duplicate removal, at their CSV positions.
    old_unique = checkpoint['totals']['unique']
    last_old_key = max((entry['key'] for entry in included_previous), default='')
    appended_rows = [] if (new_post_header == old_post_header
                          and all(key > last_old_key for key, rows in new_row_segments if rows)) else None
    emitted_rows = 0
    def emit_row(line):
        nonlocal emitted_rows
        if appended_rows is not None and emitted_rows >= old_unique:
            appended_rows.append((emitted_rows, line.decode('utf-8')))
        output.write(line)
        output.write(b"\n")
        emitted_rows += 1

    old_row_segments = [(entry["key"], entry["rows"]) for entry in included_previous]
    if checkpoint["totals"]["unique"] != sum(count for _key, count in old_row_segments):
        raise IncrementalNotApplicable("checkpoint totals are inconsistent")
    row_counts = merge_first_occurrences(lines, old_row_segments, new_row_segments, emit_row)
    if any(row_counts[key] != count for key, count in old_row_segments):
        appended_rows = None
    unique = sum(row_counts.values())
    silver_changed = (new_post_header != old_post_header
                      or any(row_counts[key] != count for key, count in old_row_segments)
                      or any(row_counts[key] for key, _rows in new_row_segments))

    try:
        metadata_text = s3_client.get_object(Bucket=BUCKET, Key=metadata_key, IfMatch=checkpoint["metadata_etag"])[
            "Body"].read().decode("utf-8")
    except Exception as exc:
        if error_code(exc) in MISSING_OBJECT_CODES | CONFLICT_CODES:
            raise IncrementalNotApplicable("Silver metadata changed after the last checkpoint") from exc
        raise
    marker = "\n" + METADATA_MARKER + "\n"
    start = metadata_text.find(marker)
    if start < 0:
        raise IncrementalNotApplicable("Silver metadata has no preamble marker")
    preamble = io.StringIO()

    def emit_metadata(line):
        preamble.write(line)
        preamble.write("\n")

    metadata_counts = merge_first_occurrences(
        (line.rstrip("\n") for line in io.StringIO(metadata_text[start + len(marker):], newline="\n")),
        [(entry["key"], entry["metadata"]) for entry in included_previous],
        new_metadata_segments,
        emit_metadata,
    )
    del metadata_text

    totals = checkpoint["totals"]
    total = totals["total"] + incoming_rows
    schema_mismatches = totals["schema_mismatches"] + incoming_mismatches
    duplicates = total - unique
    included_count = sum(1 for obj in objects if not excluded(obj["Key"]))
    excluded_sources = sorted({bronze_source_name(obj["Key"]) for obj in objects if excluded(obj["Key"])})
    new_entries = []
    for obj in objects:
        key = obj["Key"]
        if key in object_counts:
            accepted, mismatches = object_counts[key]
            new_entries.append(checkpoint_entry(obj, True, raw_rows[key], {
                "accepted": accepted, "rows": row_counts[key],
                "metadata": metadata_counts[key], "mismatches": mismatches}))
        elif key in raw_rows:
            new_entries.append(checkpoint_entry(obj, False, raw_rows[key]))
        else:
            entry = {**previous_by_key[key], "etag": obj.get("ETag"), "size": obj["Size"],
                     "modified": obj["LastModified"].isoformat()}
            if not excluded(key):
                entry.update(rows=row_counts[key], metadata=metadata_counts[key])
            new_entries.append(entry)

    stats = {"objects": included_count, "total": total, "unique": unique, "duplicates": duplicates,
             "expected_fields": len(split_fields(new_post_header)) if new_post_header else None,
             "schema_mismatches": schema_mismatches, "excluded_objects": len(objects) - included_count,
             "excluded_sources": excluded_sources}
    meta_body = metadata_body(instrument_id, preamble.getvalue(), stats)
    preamble.close()
    if silver_changed:
        silver_etag, metadata_etag = publish_silver(
            instrument_id, output, meta_body, if_match=silver_etag,
            appended_rows=appended_rows, previous_rows=old_unique,
        )
    else:
        # Only duplicates or empty objects arrived: Silver, its index and the
        # prepared views stay valid; counts in the metadata still change.
        metadata_etag = s3_client.put_object(
            Bucket=BUCKET, Key=metadata_key, Body=meta_body.encode("utf-8"),
            ContentType="text/plain; charset=utf-8", IfMatch=checkpoint["metadata_etag"],
        )["ETag"]

    result = {"objects": included_count, "rows": total, "unique": unique, "duplicates": duplicates,
              "excluded_objects": len(objects) - included_count, "excluded_sources": excluded_sources,
              "written": True, "schema_mismatches": schema_mismatches}
    state = commit_state(
        instrument_id, objects, fingerprint, code_version, result,
        sum(entry["raw_rows"] for entry in new_entries), silver_etag,
        None if silver_changed else previous.get("views_version"),
        {"schema_version": CHECKPOINT_SCHEMA_VERSION, "instrument_id": instrument_id,
         "builder_version": code_version, "silver_etag": silver_etag, "metadata_etag": metadata_etag,
         "parse_state": parse_state,
         "totals": {"total": total, "unique": unique, "duplicates": duplicates,
                    "schema_mismatches": schema_mismatches},
         "objects": new_entries},
    )
    if silver_changed:
        publish_views(api, instrument_id, state, output, silver_etag)
    report = {"mode": "incremental", "bronze_reads": len(reads),
              "new_objects": len(object_counts), "incoming_rows": incoming_rows,
              "inserted_rows": unique - totals["unique"],
              "duplicates_removed": duplicates - totals["duplicates"],
              "silver_changed": silver_changed}
    print(json.dumps({"silver_build": instrument_id, **report}))
    return {**result, **report, "skipped_unchanged": False}


# --- Orchestration -----------------------------------------------------------

def put_state(instrument_id, state):
    s3_client.put_object(Bucket=BUCKET, Key=f"_pipeline_state/v1/{instrument_id}.json",
                         Body=json.dumps(state).encode(), ContentType="application/json")


def commit_state(instrument_id, objects, fingerprint, code_version, result, raw_rows,
                 silver_etag, views_version, checkpoint=None):
    """Record a published build; only now can later runs build on it.

    The state is committed before the optional dashboard views, so a failure
    there costs a view republication on the next run, never a Bronze replay.
    """
    reference = write_checkpoint(instrument_id, checkpoint) if checkpoint else None
    latest = max((obj["LastModified"] for obj in objects), default=None)
    state = {"schema_version": 1, "source_fingerprint": fingerprint, "builder_version": code_version,
        "silver_etag": silver_etag, "views_version": views_version,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "inventory": {"id": instrument_id, "name": instrument_id.replace("-", " "),
            "bronzeSize": sum(obj["Size"] for obj in objects), "bronzeRows": raw_rows,
            "silverRows": result["unique"], "lastUpdate": latest.isoformat() if latest else None},
        "result": result}
    if reference:
        state["checkpoint"] = reference
    put_state(instrument_id, state)
    return state


def publish_views(api, instrument_id, state, silver_text, silver_etag):
    try:
        api.publish_dashboard_views(instrument_id, silver_text, silver_etag, publish_index=False)
    except Exception as exc:
        print(f"Dashboard view publication failed for {instrument_id}: {exc}")
        return
    state["views_version"] = api.SILVER_VIEW_CODE_VERSION
    put_state(instrument_id, state)


def build_full(instrument_id, objects, fingerprint, code_version, api, reason):
    """Replay every Bronze object through the original consolidation."""
    all_keys = [obj["Key"] for obj in objects]
    keys = [key for key in all_keys if not is_excluded_bronze_key(instrument_id, key)]
    included = set(keys)
    excluded_sources = sorted({bronze_source_name(key) for key in all_keys if key not in included})
    texts, bronze_reads = load_cached_bronze(instrument_id, objects) if objects else ([], 0)
    # Same detector as the legacy summary, including excluded test/dev sources.
    raw_rows = {key: sum(1 for line in text.splitlines() if api.is_data_row(instrument_id, line))
                for key, text in texts}
    source_texts = [(key, text) for key, text in texts if key in included]
    result = {"objects": len(keys), "rows": 0, "unique": 0, "duplicates": 0,
        "excluded_objects": len(all_keys) - len(keys), "excluded_sources": excluded_sources, "written": False}
    silver_etag, silver_text, checkpoint = None, None, None
    if keys:
        segments, parse_state = {}, new_parse_state(instrument_id)
        header, rows, metadata, total, duplicates, mismatches = consolidate(
            instrument_id, source_texts, segments=segments, state=parse_state
        )
        del source_texts, texts
        header, rows = transform_silver(instrument_id, header, rows)
        stats = {"objects": len(keys), "total": total, "unique": len(rows), "duplicates": duplicates,
            "expected_fields": len(split_fields(header)) if header else None, "schema_mismatches": mismatches,
            "excluded_objects": len(all_keys) - len(keys), "excluded_sources": excluded_sources}
        silver_text, silver_etag, metadata_etag = write_silver(instrument_id, header, rows, metadata, stats)
        result.update(rows=total, unique=len(rows), duplicates=duplicates, schema_mismatches=mismatches, written=True)
        checkpoint = {"schema_version": CHECKPOINT_SCHEMA_VERSION, "instrument_id": instrument_id,
            "builder_version": code_version, "silver_etag": silver_etag, "metadata_etag": metadata_etag,
            "parse_state": parse_state,
            "totals": {"total": total, "unique": len(rows), "duplicates": duplicates,
                       "schema_mismatches": mismatches},
            "objects": [checkpoint_entry(obj, obj["Key"] in included, raw_rows[obj["Key"]],
                                         segments.get(obj["Key"])) for obj in objects]}
        del rows, metadata
    state = commit_state(instrument_id, objects, fingerprint, code_version, result,
                         sum(raw_rows.values()), silver_etag, None, checkpoint)
    if silver_text is not None:
        publish_views(api, instrument_id, state, silver_text, silver_etag)
    return {**result, "bronze_reads": bronze_reads, "skipped_unchanged": False,
            "mode": "full", "full_rebuild_reason": reason}


def build_instrument(instrument_id):
    import partitioned_silver
    if partitioned_silver.enabled():
        import lambda_api as api
        return partitioned_silver.build(sys.modules[__name__], api, instrument_id)
    # Package the API reader with this Lambda so there is exactly one parser
    # and aggregation implementation for both published and requested views.
    import lambda_api as api
    objects = list_bronze_objects(instrument_id)
    state_key = f"_pipeline_state/v1/{instrument_id}.json"
    fingerprint = source_fingerprint([object_version(obj) for obj in objects])
    code_version = hashlib.sha256(Path(__file__).read_bytes() + api.SILVER_VIEW_CODE_VERSION.encode()).hexdigest()
    previous = {}
    try:
        previous = json.loads(s3_client.get_object(Bucket=BUCKET, Key=state_key)["Body"].read())
    except Exception:
        pass
    if (previous.get("source_fingerprint") == fingerprint and previous.get("builder_version") == code_version):
        if not objects:
            return {**previous["result"], "skipped_unchanged": True, "bronze_reads": 0}
        try:
            current = s3_client.head_object(Bucket=BUCKET, Key=f"{instrument_id}/silver/{instrument_id}_data.csv")
            if current["ETag"] == previous.get("silver_etag"):
                if previous.get("views_version") != api.SILVER_VIEW_CODE_VERSION:
                    try:
                        body = s3_client.get_object(Bucket=BUCKET, Key=f"{instrument_id}/silver/{instrument_id}_data.csv",
                                                    IfMatch=current["ETag"])["Body"]
                        with tempfile.TemporaryFile(mode="w+b") as source:
                            try:
                                shutil.copyfileobj(body, source, 256 * 1024)
                            finally:
                                body.close()
                            api.publish_dashboard_views(instrument_id, source, current["ETag"])
                        previous["views_version"] = api.SILVER_VIEW_CODE_VERSION
                        s3_client.put_object(Bucket=BUCKET, Key=state_key,
                                             Body=json.dumps(previous).encode(), ContentType="application/json")
                    except Exception as exc:
                        print(f"Dashboard view republication failed for {instrument_id}: {exc}")
                return {**previous["result"], "skipped_unchanged": True, "bronze_reads": 0}
        except Exception:
            pass
    reason = "no previous build"
    if objects and previous:
        try:
            return build_incremental(instrument_id, objects, previous, fingerprint, code_version, api)
        except IncrementalNotApplicable as exc:
            reason = str(exc)
    print(json.dumps({"silver_build": instrument_id, "mode": "full", "reason": reason}))
    return build_full(instrument_id, objects, fingerprint, code_version, api, reason)


def lambda_handler(event, context):
    instruments = (event or {}).get("instruments", INSTRUMENT_IDS)
    if (not isinstance(instruments, list) or not instruments
            or any(name not in INSTRUMENT_IDS for name in instruments)
            or len(set(instruments)) != len(instruments)):
        raise ValueError("instruments must be a nonempty, unique list of supported IDs")
    results = {}
    for instrument_id in instruments:
        try:
            results[instrument_id] = build_instrument(instrument_id)
        except Exception as exc:
            results[instrument_id] = {"error": str(exc)}

    return {
        "statusCode": 200,
        "body": json.dumps({
            "message": "Silver build complete",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "instruments": results,
        }),
    }
