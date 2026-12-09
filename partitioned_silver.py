"""Canonical UTC-date Silver using the existing immutable chunk publication pattern.

No observation index copy or periodically consolidated CSV is written. One
conditional manifest PUT publishes prepared data, processing state and Gold.
"""
import base64
import copy
import csv
import gzip
import hashlib
import io
import json
import os
import math
import re
import uuid
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta

import observation_index as chunks

class BadRequest(ValueError):
    pass


LAYOUT = 'utc-date-row-key-1'
MANIFEST_LIMIT = 8 * 1024 * 1024


def enabled():
    return os.environ.get('SILVER_LAYOUT') == LAYOUT


def manifest_key(instrument):
    return f'{instrument}/silver/manifest.json'


def load(api, instrument, *, writer=False):
    response = api.s3_client.get_object(Bucket=api.BUCKET, Key=manifest_key(instrument))
    try:
        raw = response['Body'].read(MANIFEST_LIMIT + 1)
    finally:
        response['Body'].close()
    if len(raw) > MANIFEST_LIMIT:
        raise ValueError('Silver manifest exceeds its reader limit')
    value = json.loads(raw)
    if value.get('layout') != LAYOUT or value.get('instrument_id') != instrument:
        raise ValueError('Unsupported Silver manifest')
    if not writer and value.get('reader_version') != api.SILVER_VIEW_CODE_VERSION:
        raise ValueError('Silver reader version changed; rebuild required')
    return value, response['ETag']


def blob(api, prefix, value):
    raw = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
    if len(raw) > chunks.MAX_BODY_BYTES:
        raise ValueError('Prepared Silver/Gold chunk exceeds its reader limit')
    packed = gzip.compress(raw, mtime=0)
    packed = packed[:9] + b'\xff' + packed[10:]
    digest = hashlib.sha256(packed).hexdigest()
    key = f'{prefix}/{digest}.json.gz'
    api.s3_client.put_object(Bucket=api.BUCKET, Key=key, Body=packed,
                            ContentType='application/gzip', IfNoneMatch='*')
    return {'key': key, 'digest': digest}


def put_blob(api, prefix, value):
    try:
        return blob(api, prefix, value)
    except Exception as exc:
        # An identical immutable key can have been prepared by an earlier retry.
        if getattr(exc, 'response', {}).get('Error', {}).get('Code') not in {'PreconditionFailed', '412'}:
            raise
        raw = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
        packed = gzip.compress(raw, mtime=0)
        packed = packed[:9] + b'\xff' + packed[10:]
        digest = hashlib.sha256(packed).hexdigest()
        key = f'{prefix}/{digest}.json.gz'
        chunks.read_json(api, key, chunks.MAX_BODY_BYTES, digest)
        return {'key': key, 'digest': digest}


def read_chunk(api, instrument, date, item):
    expected = f"{instrument}/silver/date={date}/{item['digest']}.json.gz"
    if item['key'] != expected:
        raise ValueError('Invalid canonical Silver chunk key')
    records = chunks.read_json(api, expected, chunks.MAX_BODY_BYTES, item['digest'])
    if len(records) != item['count'] or not records:
        raise ValueError('Invalid canonical Silver chunk count')
    columns = item.get('_columns')
    if columns is None:
        raise ValueError('Silver schema is required')
    index = api.column_index(columns)
    previous = None
    for stamp, key, raw, owners in records:
        moment = api.datetime_for_compare(stamp)
        fields = api.split_fields(raw)
        actual = api.datetime_for_record(instrument, columns, fields, index)
        identity = api.make_row_key(instrument, api.record_timestamp(instrument, columns, fields, index), raw)
        if (moment is None or moment.date().isoformat() != date or actual != moment or identity != key
                or not isinstance(owners, list) or not owners or owners != sorted(set(owners))
                or previous is not None and (stamp, key) <= previous):
            raise ValueError('Invalid canonical Silver record')
        previous = stamp, key
    if records[0][0] != item['first'] or records[-1][0] != item['last']:
        raise ValueError('Invalid canonical Silver bounds')
    return records


def records(api, snapshot, start=None, end=None, reverse=False):
    instrument = snapshot['instrument_id']
    previous = None
    for date, partition in sorted(snapshot['partitions'].items(), reverse=reverse):
        if start is not None and date < start.date().isoformat() or end is not None and date > end.date().isoformat():
            continue
        for item in (reversed(partition['chunks']) if reverse else partition['chunks']):
            if start is not None and api.datetime_for_compare(item['last']) < start or end is not None and api.datetime_for_compare(item['first']) > end:
                continue
            rows = read_chunk(api, instrument, date, {**item, '_columns': snapshot['columns']})
            for row in (reversed(rows) if reverse else rows):
                moment = api.datetime_for_compare(row[0])
                if not api.row_matches_time_range(moment, start, end):
                    continue
                key = row[0], row[1]
                if previous is not None and ((key >= previous) if reverse else (key <= previous)):
                    raise ValueError('Overlapping canonical Silver chunks')
                previous = key
                yield row


@contextmanager
def csv_source(api, snapshot, start=None, end=None):
    with tempfile.TemporaryFile(mode='w+b') as output:
        output.write((snapshot['header'] + '\n').encode())
        for _stamp, _key, raw, _owners in records(api, snapshot, start, end):
            output.write((raw + '\n').encode())
        output.seek(0)
        yield output


def statistics(api, columns, rows):
    invalid = dict.fromkeys(columns, 0)
    numeric = set()
    count = 0
    for raw in rows:
        count += 1
        for column, value in zip(columns, api.split_fields(raw)):
            if api.is_float(value):
                numeric.add(column)
            else:
                invalid[column] += 1
    return {'rows': count, 'invalid': invalid, 'numeric': sorted(numeric)}


def prepare_gold(api, instrument, date, source, columns, numeric):
    """Use the existing sample-mean aggregator, including empty sparse metrics."""
    numeric = list(dict.fromkeys(list(numeric) +
                   [name for name in api.GOLD_MEASUREMENTS[instrument] if name in columns]))
    hourly, quarter = {}, {}
    source.seek(0)
    result = api.get_series({'queryStringParameters': {'instrument': instrument}},
        silver_text=source, materialized=hourly, quarter_hour=quarter, numeric_override=numeric)
    if result['statusCode'] != 200:
        raise ValueError('Gold aggregation failed')
    expected = set(api.GOLD_MEASUREMENTS[instrument]) & set(columns)
    if instrument == 'SMPS' and api.smps_below_20_channels(columns):
        expected.add(api.SMPS_BELOW_20_NM)
    if not expected <= set(hourly) or not expected <= set(quarter):
        raise ValueError('Gold does not cover the dashboard schema')
    return put_blob(api, f'_gold/v1/{instrument}/date={date}',
                    {'default': json.loads(result['body'])['measurement'],
                     'hourly': hourly, 'quarter': quarter})


def refresh_gold(api, instrument, *, expected_etag, expected_reader):
    """Explicit view-only migration: keep Silver chunks, sources and checkpoints."""
    snapshot, etag = load(api, instrument, writer=True)
    if etag != expected_etag or snapshot['reader_version'] != expected_reader:
        raise ValueError('Gold refresh snapshot changed; no publication')
    attempt = {'attempt_id': uuid.uuid4().hex, 'manifest_etag': etag, 'status': 'refreshing',
               'started_at': datetime.now(timezone.utc).isoformat()}
    write_refresh(api, instrument, attempt)
    revised = copy.deepcopy(snapshot)
    try:
        for date, part in sorted(snapshot['partitions'].items()):
            start = datetime.fromisoformat(date)
            end = start + timedelta(days=1) - timedelta(microseconds=1)
            with csv_source(api, snapshot, start, end) as source:
                revised['partitions'][date]['gold'] = prepare_gold(api, instrument, date, source,
                    snapshot['columns'], part['statistics']['numeric'])
        revised['reader_version'] = api.SILVER_VIEW_CODE_VERSION
        revised['generated_at'] = datetime.now(timezone.utc).isoformat()
        raw = json.dumps(revised, ensure_ascii=False, separators=(',', ':')).encode()
        if len(raw) > MANIFEST_LIMIT:
            raise ValueError('Silver manifest exceeds its reader limit')
        committed = api.s3_client.put_object(Bucket=api.BUCKET, Key=manifest_key(instrument),
            Body=raw, ContentType='application/json', CacheControl='no-store', IfMatch=etag)
    except Exception as exc:
        write_refresh(api, instrument, {**attempt, 'status': 'failed',
            'finished_at': datetime.now(timezone.utc).isoformat(), 'error_type': type(exc).__name__})
        raise
    write_refresh(api, instrument, {**attempt, 'status': 'ready', 'manifest_etag': committed['ETag'],
        'finished_at': datetime.now(timezone.utc).isoformat()})
    return {'gold_partitions': len(snapshot['partitions']), 'silver_chunks_rewritten': 0,
            'bronze_reads': 0, 'etag': committed['ETag']}


def source_metadata(api, instrument, source):
    """Read preserved preamble text for audits/recovery, outside the root."""
    value = source['metadata']
    if isinstance(value, list):
        return value  # Existing isolated candidate snapshots remain readable.
    expected = f"{instrument}/silver/metadata/{value['digest']}.json.gz"
    if value['key'] != expected:
        raise ValueError('Invalid source metadata reference')
    lines = chunks.read_json(api, expected, chunks.MAX_BODY_BYTES, value['digest'])
    if (not isinstance(lines, list) or len(lines) != value['count']
            or not all(isinstance(line, str) for line in lines)):
        raise ValueError('Invalid source metadata contents')
    return lines


def preserve_source_metadata(api, instrument, sources):
    for source in sources.values():
        if isinstance(source['metadata'], list) and source['metadata']:
            lines = source['metadata']
            source['metadata'] = {**put_blob(api, f'{instrument}/silver/metadata', lines),
                                  'count': len(lines)}


class InputRejected(ValueError):
    """An input is not checkpointed when it cannot be consumed safely."""


def refresh_key(instrument):
    return f'_pipeline_state/v1/{instrument}.partitioned-refresh.json'


def refresh_status(api, instrument, snapshot, etag):
    try:
        response = api.s3_client.get_object(Bucket=api.BUCKET, Key=refresh_key(instrument))
        try:
            value = json.loads(response['Body'].read(16385))
        finally:
            response['Body'].close()
        if value.get('manifest_etag') != etag:
            return {'status': 'ready', 'generated_at': snapshot['generated_at']}
        if value.get('status') == 'refreshing':
            started = datetime.fromisoformat(value['started_at'])
            if (datetime.now(timezone.utc)-started).total_seconds() > 360:
                value = {**value, 'status': 'failed', 'error': 'Refresh did not finish within the writer timeout'}
        return {**value, 'generated_at': snapshot['generated_at']}
    except Exception:
        return {'status': 'unknown', 'generated_at': snapshot['generated_at'], 'error': 'Refresh status unavailable'}


def with_freshness(api, response, snapshot, etag):
    value = refresh_status(api, snapshot['instrument_id'], snapshot, etag)
    headers = {**response.get('headers', {}), 'X-Data-Freshness': value['status'],
        'X-Data-Generated-At': snapshot['generated_at'],
        'Access-Control-Expose-Headers': 'X-Data-Freshness, X-Data-Generated-At, Warning'}
    if value['status'] != 'ready':
        headers['Warning'] = '110 - "Serving last successfully published data; refresh '+value['status']+'"'
    return {**response, 'headers': headers}


def write_refresh(api, instrument, value):
    api.s3_client.put_object(Bucket=api.BUCKET, Key=refresh_key(instrument),
        Body=json.dumps(value).encode(), ContentType='application/json', CacheControl='no-store')


def validate_input_line(builder, instrument, text, key, line_number):
    """Validate data-shaped records; preserve comments/headers and legacy metadata."""
    stripped = text.strip().lstrip('\ufeff')
    if not stripped or stripped.startswith(('#', '%')):
        return
    _received, payload = builder.unwrap_serial_envelope(text)
    candidate = False
    if instrument == 'BC-MA200':
        candidate = bool(re.match(r'^"?MA\d[^,\t]*[,\t]', stripped, re.I))
    elif instrument == 'SMPS':
        candidate = bool(re.match(r'^"?\d+"?[,\t]', stripped))
    elif instrument == 'NO2-CAPS':
        candidate = bool(re.match(r'^\s*"?\d{6,}(?:\.\d+)?"?\s*[,\t]', payload))
    elif instrument in {'CO2-LICOR', 'NEPH-PM25'}:
        if '<li850' in payload or '</li850>' in payload:
            return  # XML framing remains owned by the existing serial parser.
        candidate = bool(re.match(r'^\s*"?\d{4}[-/]\d{1,2}[-/]\d{1,2}', payload))
    if not candidate:
        return
    if instrument == 'NO2-CAPS':
        # Valid nine-field warm-up frames can report NaN. The existing serial
        # parser preserves these diagnostic frames as metadata, not cleaned
        # observations. They are not truncated/malformed CSV records.
        parts = payload.split(',')
        if len(parts) == 9:
            try:
                if any(not math.isfinite(float(value.strip())) for value in parts):
                    for value in parts:float(value.strip())
                    return
            except ValueError:
                pass
    try:
        if '\t' in payload:
            fields = payload.split('\t')
        else:
            fields = next(csv.reader([payload], strict=True))
        if instrument == 'BC-MA200' and not builder.is_data_row(instrument, text):
            raise ValueError('incomplete BC observation')
        if instrument == 'SMPS' and not builder.is_data_row(instrument, text):
            raise ValueError('incomplete SMPS observation')
        minimum = {'NO2-CAPS': 9, 'CO2-LICOR': 3, 'NEPH-PM25': 3}.get(instrument, 1)
        if len(fields) < minimum:raise ValueError('missing observation columns')
    except (ValueError, csv.Error) as exc:
        raise InputRejected(f'{key}: line {line_number}: malformed or truncated observation') from exc
    return True


def build(builder, api, instrument):
    attempt = {}
    try:
        return _build(builder, api, instrument, attempt)
    except Exception as exc:
        if attempt:
            try:
                write_refresh(api, instrument, {**attempt, 'status': 'failed',
                    'finished_at': datetime.now(timezone.utc).isoformat(),
                    'error_type': type(exc).__name__, 'error': str(exc)[:1000]})
            except Exception as status_error:
                print(json.dumps({'event': 'refresh_status_write_failed', 'instrument': instrument,
                                  'error_type': type(status_error).__name__}))
        raise


def _build(builder, api, instrument, attempt):
    """Read changed inputs, merge their UTC dates, publish once with S3 CAS."""
    try:
        previous, etag = load(api, instrument, writer=True)
    except Exception as exc:
        if getattr(exc, 'response', {}).get('Error', {}).get('Code') not in {'404', 'NoSuchKey', 'NotFound'}:
            raise
        previous, etag = {}, None
    objects = builder.list_bronze_objects(instrument)
    by_key = {o['Key']: o for o in objects}
    sources = copy.deepcopy(previous.get('sources', {}))
    changed = {key for key in set(sources) | set(by_key)
               if key not in sources or key not in by_key
               or [sources[key]['etag'], sources[key]['size']] != [by_key[key]['ETag'], by_key[key]['Size']]}
    if previous and previous.get('reader_version') != api.SILVER_VIEW_CODE_VERSION:
        changed |= set(by_key)
    if previous and not changed:
        return {'written': False, 'skipped_unchanged': True, 'bronze_reads': 0, 'partitions_written': 0}
    attempt.update(attempt_id=uuid.uuid4().hex, manifest_etag=etag, status='refreshing',
                   started_at=datetime.now(timezone.utc).isoformat())
    write_refresh(api, instrument, attempt)
    # Headers may be omitted in later SMPS batches. Reparse that source chain
    # when one of its earlier inputs changes; other source chains are untouched.
    reset_smps_sources = set()
    if instrument == 'SMPS':
        for key in changed:
            name = builder.bronze_source_name(key)
            if key in sources or any(builder.bronze_source_name(k) == name and k > key for k in sources):
                reset_smps_sources.add(name)
        changed |= {k for k in by_key if builder.bronze_source_name(k) in reset_smps_sources}
    columns = previous.get('columns')
    header_text = previous.get('header')
    if columns is None:
        # Migration only: obtain the existing union header, never legacy rows.
        response = api.s3_client.get_object(Bucket=api.BUCKET, Key=f'{instrument}/silver/{instrument}_data.csv')
        try:
            header_text = response['Body'].read(65536).decode(errors='replace').splitlines()[0]
            columns = api.split_fields(header_text)
        finally:
            response['Body'].close()
    state = copy.deepcopy(previous.get('parse_state', builder.new_parse_state(instrument)))
    for name in reset_smps_sources:
        state['source_headers'].pop(name, None)
    contexts = copy.deepcopy(previous.get('contexts', {}))
    partitions = copy.deepcopy(previous.get('partitions', {}))
    affected = {date for key in changed for date in sources.get(key, {}).get('dates', [])}
    with tempfile.TemporaryDirectory(prefix='partitioned-silver-') as directory:
        db = sqlite3.connect(directory + '/stage.sqlite')
        try:
            db.execute('PRAGMA temp_store=FILE')
            db.execute('PRAGMA cache_size=-8192')
            db.execute('CREATE TABLE observations(raw TEXT PRIMARY KEY, day TEXT, stamp TEXT, row_key TEXT UNIQUE)')
            db.execute('CREATE TABLE owners(raw TEXT, source TEXT, PRIMARY KEY(raw,source))')
            for key in sorted(changed):
                old = sources.pop(key, None)
                if key not in by_key:
                    continue
                obj = by_key[key]
                context = copy.deepcopy(contexts[old['context']] if old and instrument != 'SMPS' else state)
                if instrument == 'SMPS' and not previous:
                    context = state
                context_json = json.dumps(context, sort_keys=True)
                context_id = hashlib.sha256(context_json.encode()).hexdigest()
                contexts[context_id] = json.loads(context_json)
                source = {'etag': obj['ETag'], 'size': obj['Size'], 'modified': obj['LastModified'].isoformat(),
                          'context': context_id, 'dates': [], 'accepted': 0, 'raw_rows': 0,
                          'mismatches': 0, 'metadata': [], 'included': not builder.is_excluded_bronze_key(instrument, key)}
                dates, metadata = set(), dict()
                body = api.s3_client.get_object(Bucket=api.BUCKET, Key=key, IfMatch=obj['ETag'])['Body']
                def lines():
                    for line_number, line in enumerate(builder.iter_lines(body, chunk_size=256*1024), 1):
                        text = line.decode('utf-8', errors='replace').rstrip('\r')
                        if source['included']:
                            validate_input_line(builder, instrument, text, key, line_number)
                        source['raw_rows'] += bool(api.is_data_row(instrument, text))
                        yield text
                if not source['included']:
                    for _ in lines():
                        pass
                    sources[key] = source
                    continue
                parser = (builder.iter_smps_objects([(key, lines())], context, batch_size=1024)
                          if instrument == 'SMPS' else builder.iter_consolidated_objects(instrument, [(key, lines())], context, batch_size=1024))
                try:
                    for _, batch, preamble, mismatches in parser:
                        for unrecognized in preamble:
                            if validate_input_line(builder, instrument, unrecognized, key, 'unrecognized'):
                                raise InputRejected(f'{key}: data-shaped record could not be normalized')
                        metadata.update(dict.fromkeys(preamble))
                        if mismatches:
                            raise InputRejected(f'{key}: {mismatches} observation(s) did not match the instrument schema')
                        source['mismatches'] += mismatches
                        if instrument == 'SMPS':
                            mapping = {name: i for i, name in enumerate(columns)}
                            if any(api.clean_field(name) not in mapping for header, _fields in batch for name in header):
                                raise ValueError('SMPS schema expansion requires an explicit schema migration; publication unchanged')
                            normalized = [builder.unify_smps_record(mapping, len(columns), [api.clean_field(name) for name in header], fields) for header, fields in batch]
                        else:
                            if instrument == 'NEPH-PM25' and any(builder.csv_line(builder.split_fields(row)) != row for row in batch):
                                raise ValueError('Noncanonical NEPH input requires an explicit migration; publication unchanged')
                            header, normalized = builder.transform_silver(instrument, context['header'], batch)
                            if header and api.split_fields(header) != columns:
                                raise ValueError('Source schema changed; publication unchanged')
                        for raw in normalized:
                            fields = api.split_fields(raw)
                            moment = api.datetime_for_record(instrument, columns, fields, api.column_index(columns))
                            if moment is None:
                                raise ValueError('Accepted observation has no UTC date; publication unchanged')
                            stamp = moment.replace(tzinfo=timezone.utc).isoformat()
                            date = moment.date().isoformat()
                            row_key = api.make_row_key(instrument, api.record_timestamp(instrument, columns, fields, api.column_index(columns)), raw)
                            db.execute('INSERT OR IGNORE INTO observations VALUES(?,?,?,?)', (raw, date, stamp, row_key))
                            db.execute('INSERT OR IGNORE INTO owners VALUES(?,?)', (raw, key))
                            dates.add(date)
                            source['accepted'] += 1
                finally:
                    body.close()
                state = context
                source['dates'], source['metadata'] = sorted(dates), list(metadata)
                sources[key] = source
                affected.update(dates)
            for date in sorted(affected):
                for item in partitions.get(date, {}).get('chunks', []):
                    for stamp, row_key, raw, owners in read_chunk(api, instrument, date, {**item, '_columns': columns}):
                        surviving = [key for key in owners if key not in changed]
                        if surviving:
                            db.execute('INSERT OR IGNORE INTO observations VALUES(?,?,?,?)', (raw, date, stamp, row_key))
                            db.executemany('INSERT OR IGNORE INTO owners VALUES(?,?)', ((raw, key) for key in surviving))
            db.execute('CREATE INDEX chronological ON observations(day,stamp,row_key)')
            db.commit()
            for date in sorted(affected):
                descriptors, batch, size = [], [], 0
                def flush():
                    nonlocal batch, size
                    if not batch:
                        return
                    descriptor = put_blob(api, f'{instrument}/silver/date={date}', batch)
                    descriptors.append({**descriptor, 'count': len(batch), 'first': batch[0][0], 'last': batch[-1][0]})
                    batch, size = [], 0
                with tempfile.TemporaryFile(mode='w+b') as output:
                    output.write((csv_line(columns) + '\n').encode())
                    for raw, stamp, key in db.execute('SELECT raw,stamp,row_key FROM observations WHERE day=? ORDER BY stamp,row_key', (date,)):
                        owners = [o[0] for o in db.execute('SELECT source FROM owners WHERE raw=? ORDER BY source', (raw,))]
                        record = [stamp, key, raw, owners]
                        row_size = len(json.dumps(record, ensure_ascii=False).encode()) + 2
                        if batch and (size + row_size > chunks.CHUNK_BYTES or len(batch) >= 1024):
                            flush()
                        batch.append(record)
                        size += row_size
                        output.write((raw + '\n').encode())
                    flush()
                    if not descriptors:
                        partitions.pop(date, None)
                        continue
                    output.seek(0)
                    next(api.iter_silver_lines(output), None)
                    stats = statistics(api, columns, (raw for (raw,) in db.execute('SELECT raw FROM observations WHERE day=?', (date,))))
                    gold = prepare_gold(api, instrument, date, output, columns, stats['numeric'])
                    partitions[date] = {'chunks': descriptors, 'statistics': stats, 'gold': gold}
        finally:
            db.close()
    numeric = {name for p in partitions.values() for name in p['statistics']['numeric']}
    unique = sum(p['statistics']['rows'] for p in partitions.values())
    accepted = sum(s['accepted'] for s in sources.values())
    used_contexts = {s['context'] for s in sources.values()}
    totals = {'unique': unique, 'total': accepted, 'duplicates': accepted - unique,
              'schema_mismatches': sum(s['mismatches'] for s in sources.values())}
    stats = {**totals, 'objects': sum(s['included'] for s in sources.values()),
             'expected_fields': len(columns), 'excluded_objects': sum(not s['included'] for s in sources.values()),
             'excluded_sources': sorted({builder.bronze_source_name(k) for k,s in sources.items() if not s['included']})}
    # Preserve exact per-source lines using the existing immutable blob writer.
    # Unchanged references are reused; API/Gold do not consume this preamble.
    preserve_source_metadata(api, instrument, sources)
    snapshot = {'layout': LAYOUT, 'schema_version': 1, 'instrument_id': instrument, 'columns': columns, 'header': header_text,
                'partitions': partitions, 'sources': sources, 'parse_state': state,
                'contexts': {k: contexts[k] for k in used_contexts},
                'numeric_columns': [c for c in columns if c in numeric], 'totals': totals,
                'metadata': builder.metadata_body(instrument, '', stats),
                'reader_version': api.SILVER_VIEW_CODE_VERSION,
                'generated_at': datetime.now(timezone.utc).isoformat(),
                'inventory': {'id': instrument, 'name': instrument.replace('-', ' '),
                    'bronzeSize': sum(o['Size'] for o in objects),
                    'bronzeRows': sum(s['raw_rows'] for s in sources.values()), 'silverRows': unique,
                    'lastUpdate': max((o['LastModified'].isoformat() for o in objects), default=None)}}
    raw = json.dumps(snapshot, ensure_ascii=False, separators=(',', ':')).encode()
    if len(raw) > MANIFEST_LIMIT:
        raise ValueError('Silver manifest exceeds its reader limit; publication unchanged')
    condition = {'IfMatch': etag} if etag else {'IfNoneMatch': '*'}
    committed = api.s3_client.put_object(Bucket=api.BUCKET, Key=manifest_key(instrument), Body=raw,
                            ContentType='application/json', CacheControl='no-store', **condition)
    try:
        write_refresh(api, instrument, {**attempt, 'manifest_etag': committed['ETag'], 'status': 'ready',
            'finished_at': datetime.now(timezone.utc).isoformat()})
    except Exception as status_error:
        print(json.dumps({'event': 'refresh_status_write_failed_after_commit', 'instrument': instrument,
                          'error_type': type(status_error).__name__}))
    return {'written': True, 'mode': 'partitioned', 'unique': unique, 'duplicates': totals['duplicates'],
            'incoming_rows': sum(sources[k]['accepted'] for k in changed if k in sources),
            'bronze_reads': sum(k in by_key for k in changed), 'partitions_written': len(affected),
            'affected_dates': sorted(affected)}


def observations(api, event):
    params = api.query_params(event)
    instrument = params.get('instrument') or params.get('instrument_id')
    if not api.is_valid_instrument(instrument):
        return api.response(400, {'error': 'Invalid or missing instrument'})
    try:
        order = params.get('order', 'asc')
        if order not in {'asc', 'desc'}:
            raise BadRequest('order must be asc or desc')
        limit = min(max(integer(params.get('limit', 100) or 100), 1), 500)
        start, end = api.datetime_for_compare(params.get('start')), api.datetime_for_compare(params.get('end'))
        validate_range(api, params, start, end)
        snapshot, etag = load(api, instrument)
        public_bounds = event.get('_public_time_bounds')
        requested = public_bounds['requested'] if public_bounds else [params.get('start'), params.get('end')]
        bounds = [params.get('start'), params.get('end')]
        cursor, after = params.get('cursor'), None
        token = None
        if cursor not in (None, '', 0, '0'):
            try:
                token = json.loads(base64.urlsafe_b64decode(str(cursor) + '=' * (-len(str(cursor)) % 4)))
            except Exception:
                return api.response(409, {'error': 'Legacy or invalid cursor. Restart from the first page.', 'restart_cursor': 0})
            if not isinstance(token, dict) or token.get('v') != LAYOUT or token.get('etag') != etag:
                return api.response(409, {'error': 'Readings or query changed. Restart from the first page.', 'restart_cursor': 0})
            bounds = token.get('bounds')
            if (not isinstance(bounds, list) or len(bounds) != 2
                    or any(value is not None and (not isinstance(value, str)
                        or api.datetime_for_compare(value) is None) for value in bounds)):
                return api.response(409, {'error': 'Legacy or invalid cursor. Restart from the first page.', 'restart_cursor': 0})
            start, end = (api.datetime_for_compare(value) for value in bounds)
            if public_bounds:
                lower, upper = (api.datetime_for_compare(value) for value in public_bounds['allowed'])
                if start is None or end is None or start < lower or end > upper:
                    return api.response(409, {'error': 'Readings or query changed. Restart from the first page.', 'restart_cursor': 0})
            validate_range(api, dict(zip(('start', 'end'), bounds)), start, end)
        scope = hashlib.sha256(json.dumps([instrument, *bounds, order, limit, requested]).encode()).hexdigest()
        if token is not None:
            if token.get('scope') != scope:
                return api.response(409, {'error': 'Readings or query changed. Restart from the first page.', 'restart_cursor': 0})
            after = token.get('after')
            if (not isinstance(after, list) or len(after) != 2 or not all(isinstance(v, str) for v in after)
                    or api.datetime_for_compare(after[0]) is None or len(after[1]) != 32):
                raise BadRequest('Invalid pagination cursor')
        selected, count = [], 0
        count_only = str(params.get('count_only', '')).lower() in {'1', 'true', 'yes'}
        query_start, query_end = start, end
        if after is not None:
            boundary = api.datetime_for_compare(after[0])
            if order == 'asc':
                query_start = max(start, boundary) if start else boundary
            else:
                query_end = min(end, boundary) if end else boundary
        for record in records(api, snapshot, query_start, query_end, reverse=order == 'desc'):
            key = record[0], record[1]
            if after is not None and ((key >= tuple(after)) if order == 'desc' else (key <= tuple(after))):
                continue
            if count_only:
                count += 1
            else:
                selected.append(record)
                if len(selected) > limit:
                    break
        if count_only:
            return api.response(200, {'instrument_id': instrument, 'count': count})
        flags, corrections = (api.read_review_objects(instrument, kind, strict=True) for kind in ('flags', 'corrections'))
        rows = []
        for stamp, row_key, raw, _owners in selected[:limit]:
            fields = api.split_fields(raw)
            row = api.annotated_silver_record(instrument, snapshot['columns'], fields, None, raw,
                api.record_timestamp(instrument, snapshot['columns'], fields, api.column_index(snapshot['columns'])),
                api.datetime_for_compare(stamp), flags, corrections)
            if row['row_key'] != row_key:
                raise ValueError('Observation identity mismatch')
            rows.append(row)
        next_cursor = None
        if len(selected) > limit:
            last = selected[limit - 1]
            token = {'v': LAYOUT, 'etag': etag, 'scope': scope, 'bounds': bounds,
                     'after': [last[0], last[1]]}
            next_cursor = base64.urlsafe_b64encode(json.dumps(token, separators=(',', ':')).encode()).decode().rstrip('=')
        return with_freshness(api, api._view_response(api.response(200, {'instrument_id': instrument, 'columns': snapshot['columns'],
            'rows': rows, 'next_cursor': next_cursor, 'review_object_count': len(flags) + len(corrections)}), 'partitioned'), snapshot, etag)
    except BadRequest as exc:
        return api.response(400, {'error': str(exc)})
    except Exception:
        return chunks.unavailable(api)


def series(api, event):
    params = api.query_params(event)
    instrument = params.get('instrument') or params.get('instrument_id')
    if not api.is_valid_instrument(instrument):
        return api.response(400, {'error': 'Invalid or missing instrument'})
    try:
        start, end = api.datetime_for_compare(params.get('start')), api.datetime_for_compare(params.get('end'))
        validate_range(api, params, start, end)
        width = integer(params.get('bucket_minutes', 60))
        if width not in {1, 5, 15, 60}:
            raise BadRequest('bucket_minutes must be one of 1, 5, 15, or 60')
        snapshot, _etag = load(api, instrument)
        numeric = snapshot['numeric_columns']
        options = api.series_measurement_options(instrument, snapshot['columns'], numeric)
        measurement = params.get('measurement') or api.pick_default_measurement(instrument, options)
        if measurement and ((measurement not in numeric and measurement not in options)
                            or 'hhmmss' in measurement.lower()):
            raise BadRequest('Unknown, non-numeric, or time-only measurement')
        payload = None
        if width in {15, 60} and measurement in api.GOLD_MEASUREMENTS[instrument]:
            points, usable, invalid = [], True, 0
            for date, part in sorted(snapshot['partitions'].items()):
                if start is not None and date < start.date().isoformat() or end is not None and date > end.date().isoformat():
                    continue
                gold = part['gold']
                expected = f"_gold/v1/{instrument}/date={date}/{gold['digest']}.json.gz"
                if gold['key'] != expected:
                    raise ValueError('Invalid Gold identity')
                materialized = chunks.read_json(api, expected, chunks.MAX_BODY_BYTES, gold['digest'])
                metric = materialized['quarter' if width == 15 else 'hourly'].get(measurement)
                if metric is None:
                    usable = False
                    break
                payload = metric['payload']
                if measurement == api.SMPS_BELOW_20_NM:
                    invalid += payload['skipped_invalid_measurement']
                for point in payload['series']:
                    # Aggregator bounds are already UTC, unlike naive caller
                    # timestamps, which the API interprets in the site timezone.
                    first, last = [datetime.fromisoformat(t.replace('Z', '+00:00'))
                                   for t in metric['bounds'][point['t']]]
                    first, last = [t.astimezone(timezone.utc).replace(tzinfo=None) if t.tzinfo else t
                                   for t in (first, last)]
                    if start is not None and last < start or end is not None and first > end:
                        continue
                    if start is not None and first < start or end is not None and last > end:
                        usable = False
                        break
                    points.append(point)
                if not usable:
                    break
            if usable and payload is not None:
                payload = {**payload, 'series': points, 'plotted_rows': sum(p['n'] for p in points),
                           'skipped_invalid_measurement': invalid}
            else:
                payload = None
        if payload is None:
            api.log_request_diagnostic(event, 'dashboard_query_execution', measurement=measurement,
                                       execution_path='computed')
            with csv_source(api, snapshot, start, end) as source:
                result = api.get_series(event, silver_text=source, numeric_override=numeric)
            if result['statusCode'] != 200:
                return result
            payload = json.loads(result['body'])
            if measurement == api.SMPS_BELOW_20_NM and payload['measurement'] is None:
                payload.update(measurement=measurement, bucket_minutes=width, aggregation='sample_mean',
                               plotted_rows=0, skipped_invalid_measurement=0)
            cache = 'partitioned'
        else:
            api.log_request_diagnostic(event, 'dashboard_query_execution', measurement=measurement,
                                       execution_path='gold')
            cache = 'gold-partitioned'
        if measurement != api.SMPS_BELOW_20_NM:
            payload['skipped_invalid_measurement'] = sum(
                p['statistics']['invalid'].get(measurement, 0) for p in snapshot['partitions'].values())
        payload.update(measurements=options, source_rows=snapshot['totals']['unique'],
            skipped_schema_mismatch=0,
            skipped_no_timestamp=0)
        return with_freshness(api, api._view_response(api.response(200, payload), cache), snapshot, _etag)
    except BadRequest as exc:
        return api.response(400, {'error': str(exc)})
    except Exception:
        return chunks.unavailable(api)


def export_csv(api, event):
    params = api.query_params(event)
    instrument = params.get('instrument') or params.get('instrument_id')
    if not api.is_valid_instrument(instrument):
        return api.response(400, {'error': 'Invalid or missing instrument'})
    try:
        snapshot, _etag = load(api, instrument)
        start, end = api.datetime_for_compare(params.get('start')), api.datetime_for_compare(params.get('end'))
        validate_range(api, params, start, end)
        latest = max((api.datetime_for_compare(c['last']) for p in snapshot['partitions'].values() for c in p['chunks']), default=None)
        if latest is None:
            return api.response(404, {'error': 'Silver data has no observations', 'instrument_id': instrument})
        if end is None:
            end = latest if start is None else min(latest, start + timedelta(days=api.EXPORT_DEFAULT_DAYS))
        if start is None:
            start = end - timedelta(days=api.EXPORT_DEFAULT_DAYS)
        if start > end:
            raise BadRequest('start must be before or equal to end')
        if end - start > timedelta(days=api.EXPORT_MAX_DAYS):
            return api.response(400, {'error': f'Export window cannot exceed {api.EXPORT_MAX_DAYS} days', 'max_days': api.EXPORT_MAX_DAYS})
        exclusions = api.export_flag_exclusions(instrument)
        keys, ranges = exclusions
        count = excluded = 0
        filename = f'{instrument}_observations_{start:%Y%m%d}_{end:%Y%m%d}.csv'
        key = f'{instrument}/exports/{api.uuid.uuid4()}.csv'
        with tempfile.TemporaryFile(mode='w+b') as output:
            output.write((snapshot['header'] + '\n').encode())
            for stamp, row_key, raw, _owners in records(api, snapshot, start, end):
                moment = api.datetime_for_compare(stamp)
                if row_key in keys or any(low <= moment <= high for low, high in ranges):
                    excluded += 1
                    continue
                count += 1
                if count > api.EXPORT_MAX_ROWS:
                    return api.response(413, {'error': f'Export exceeds the {api.EXPORT_MAX_ROWS:,}-row limit; request a narrower date range',
                                              'max_rows': api.EXPORT_MAX_ROWS, 'max_days': api.EXPORT_MAX_DAYS})
                output.write((raw + '\n').encode())
            if exclusions != api.export_flag_exclusions(instrument):
                return api.response(409, {'error': 'Review flags changed while preparing this export. Please try again.'})
            size = output.tell()
            output.seek(0)
            api.s3_client.put_object(Bucket=api.BUCKET, Key=key, Body=output, ContentType='text/csv; charset=utf-8',
                ContentDisposition=f'attachment; filename="{filename}"', Tagging='generated-export=true',
                Metadata={'instrument-id': instrument, 'start': start.isoformat(), 'end': end.isoformat(), 'rows': str(count)})
        url = api.s3_client.generate_presigned_url('get_object', Params={'Bucket': api.BUCKET, 'Key': key,
            'ResponseContentDisposition': f'attachment; filename="{filename}"', 'ResponseContentType': 'text/csv'}, ExpiresIn=api.EXPORT_URL_TTL_SECONDS)
        return api.response(200, {'instrument_id': instrument, 'filename': filename, 'bytes': size,
            'columns': len(snapshot['columns']), 'rows': count, 'start': start.isoformat(), 'end': end.isoformat(),
            'default_days': api.EXPORT_DEFAULT_DAYS, 'max_days': api.EXPORT_MAX_DAYS, 'max_rows': api.EXPORT_MAX_ROWS,
            'skipped_schema_mismatch': 0, 'skipped_no_timestamp': 0, 'excluded_flagged': excluded,
            'expires_in_seconds': api.EXPORT_URL_TTL_SECONDS, 'url': url})
    except BadRequest as exc:
        return api.response(400, {'error': str(exc)})
    except Exception:
        return chunks.unavailable(api)


def csv_line(columns):
    output = io.StringIO(newline='')
    csv.writer(output, lineterminator='').writerow(columns)
    return output.getvalue()


def research_manifest(api, instrument):
    snapshot, etag = load(api, instrument)
    # Pin canonical chunk references directly into the existing export job.
    # This is request metadata, not a second observation dataset.
    manifest = {'version': api.SILVER_VIEW_CODE_VERSION, 'silver_etag': etag, 'layout': LAYOUT,
                'instrument_id': instrument, 'columns': snapshot['columns'],
                'partitions': snapshot['partitions']}
    return manifest, etag


def integer(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise BadRequest('Invalid numeric query parameter')


def validate_range(api, params, start, end):
    try:
        api.validate_time_range(params.get('start'), params.get('end'), start, end)
    except (TypeError, ValueError) as exc:
        raise BadRequest(str(exc)) from exc
