"""Hourly, per-instrument upload and observation freshness alerts.

Reading time comes from the partitioned Silver manifest's row keys, never an object's modification time.
Never-reporting instruments remain unarmed. Errors cannot clear an incident.
S3 state suppresses repeated alerts until the instrument genuinely recovers.
"""

import json
import math
import os
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import boto3



BUCKET = os.environ.get("S3_BUCKET", "des-moines-data-pipeline-austinlab")
INSTRUMENT_IDS = [
    value.strip()
    for value in os.environ.get(
        "INSTRUMENT_IDS", "BC-MA200,CO2-LICOR,NEPH-PM25,NO2-CAPS,SMPS"
    ).split(",")
    if value.strip()
]
STATE_KEY = os.environ.get(
    "UPLOAD_MONITOR_STATE_KEY", "_monitor/upload_freshness_state.json"
)
READING_TIME_VERSION = 3
SILVER_LAYOUT = "utc-date-row-key-1"
MANIFEST_LIMIT = 8 * 1024 * 1024
STALE_AFTER_HOURS = float(os.environ.get("STALE_AFTER_HOURS", "6"))
if not math.isfinite(STALE_AFTER_HOURS) or STALE_AFTER_HOURS <= 0:
    raise ValueError("STALE_AFTER_HOURS must be a positive finite number")
STALE_READING_ALERT_EXCLUSIONS = {
    instrument.strip()
    for instrument in os.environ.get("STALE_READING_ALERT_EXCLUSIONS", "").split(",")
    if instrument.strip()
}
FROM_EMAIL = os.environ.get("ALERT_FROM_EMAIL", "")
TO_EMAILS = [
    value.strip()
    for value in os.environ.get("ALERT_TO_EMAILS", "").split(",")
    if value.strip()
]
CC_EMAILS = [
    value.strip()
    for value in os.environ.get("ALERT_CC_EMAILS", "").split(",")
    if value.strip()
]

s3_client = boto3.client("s3")
ses_client = boto3.client("ses", region_name=os.environ.get("AWS_REGION", "us-west-2"))


def utc_now():
    return datetime.now(timezone.utc)


def parse_timestamp(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def newest_bronze_object(s3, instrument_id):
    newest = None
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=f"{instrument_id}/bronze/"):
        for item in page.get("Contents", []):
            if item.get("Size", 0) <= 0 or item["Key"].endswith(("/", ".keep")):
                continue
            if newest is None or item["LastModified"] > newest["LastModified"]:
                newest = item
    return newest


def latest_reading(s3, instrument_id, previous, now):
    """Newest observation time in the published partitioned Silver manifest.

    Each manifest chunk records its first and last row key (UTC observation
    time), the same values the research export uses for its latest reading.
    The pre-cutover ``{id}_data.csv`` file is no longer written, so it is not read.
    """
    response = s3.get_object(Bucket=BUCKET, Key=f"{instrument_id}/silver/manifest.json")
    body = response["Body"]
    etag = response.get("ETag")
    try:
        cached = parse_timestamp(previous.get("last_reading_at"))
        if (etag and etag == previous.get("silver_etag") and cached and cached <= now + timedelta(minutes=5)
                and previous.get("reading_time_version") == READING_TIME_VERSION):
            return cached, etag
        raw = body.read(MANIFEST_LIMIT + 1)
        if len(raw) > MANIFEST_LIMIT:
            raise ValueError("Silver manifest exceeds the monitor's reader limit")
        manifest = json.loads(raw)
        if manifest.get("layout") != SILVER_LAYOUT or manifest.get("instrument_id") != instrument_id:
            raise ValueError("Unsupported Silver manifest")
        latest = None
        future_rows = False
        for partition in (manifest.get("partitions") or {}).values():
            for chunk in partition.get("chunks") or []:
                # Row keys are UTC ISO timestamps (the layout partitions by UTC date).
                moment = parse_timestamp(chunk.get("last"))
                if moment is None:
                    continue
                if moment > now + timedelta(minutes=5):
                    future_rows = True
                    continue
                if latest is None or moment > latest:
                    latest = moment
        if latest is None:
            raise ValueError("Silver contains no valid, non-future observation timestamp")
        # Recheck future-dated rows on later runs instead of caching them forever.
        return latest, None if future_rows else etag
    finally:
        body.close()


def load_state(s3):
    listing = s3.list_objects_v2(Bucket=BUCKET, Prefix=STATE_KEY, MaxKeys=1)
    if not any(item.get("Key") == STATE_KEY for item in listing.get("Contents", [])):
        return {}
    try:
        response = s3.get_object(Bucket=BUCKET, Key=STATE_KEY)
        return json.loads(response["Body"].read().decode("utf-8"))
    except s3.exceptions.NoSuchKey:
        return {}
    except Exception as exc:
        error_code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        if error_code in {"NoSuchKey", "404"}:
            return {}
        raise


def save_state(s3, state):
    s3.put_object(
        Bucket=BUCKET,
        Key=STATE_KEY,
        Body=json.dumps(state, indent=2).encode("utf-8"),
        ContentType="application/json",
    )


def send_email(ses, subject, text):
    if not FROM_EMAIL or not TO_EMAILS:
        raise RuntimeError("ALERT_FROM_EMAIL and ALERT_TO_EMAILS are required")
    destination = {"ToAddresses": TO_EMAILS}
    if CC_EMAILS:
        destination["CcAddresses"] = CC_EMAILS
    ses.send_email(
        Source=FROM_EMAIL,
        Destination=destination,
        Message={
            "Subject": {"Data": subject, "Charset": "UTF-8"},
            "Body": {"Text": {"Data": text, "Charset": "UTF-8"}},
        },
    )


def check_instrument(s3, instrument_id, previous, now):
    result = dict(previous)
    errors = {}
    latest_upload = parse_timestamp(previous.get("last_upload_at"))
    try:
        newest = newest_bronze_object(s3, instrument_id)
        if newest:
            latest_upload = newest["LastModified"]
            if latest_upload.tzinfo is None:
                latest_upload = latest_upload.replace(tzinfo=timezone.utc)
            if latest_upload > now + timedelta(minutes=5):
                raise ValueError("Upload timestamp is unexpectedly in the future")
            result["last_upload_key"] = newest["Key"]
    except Exception as exc:
        latest_upload = parse_timestamp(previous.get("last_upload_at"))
        errors["upload"] = str(exc)
    latest = parse_timestamp(previous.get("last_reading_at"))
    try:
        latest, etag = latest_reading(s3, instrument_id, previous, now)
        result["silver_etag"] = etag
        result["reading_time_version"] = READING_TIME_VERSION
    except Exception as exc:
        errors["reading"] = str(exc)
    armed = bool(previous.get("armed") or latest_upload or latest)
    reasons = []
    threshold = timedelta(hours=STALE_AFTER_HOURS)
    if latest_upload and now - latest_upload >= threshold:
        reasons.append("no-upload")
    stale_reading = bool(latest and now - latest >= threshold)
    stale_reading_suppressed = stale_reading and instrument_id in STALE_READING_ALERT_EXCLUSIONS
    if stale_reading and not stale_reading_suppressed:
        reasons.append("stale-reading")
    # Once uploads begin, allow six hours for the first Silver observation.
    missing_since = parse_timestamp(previous.get("reading_missing_since"))
    if armed and latest is None:
        missing_since = missing_since or now
        if now - missing_since >= threshold:
            reasons.append("reading-unavailable")
    else:
        missing_since = None
    # A failed check cannot send a false recovery, even if the other channel is fresh.
    active = bool(reasons or (previous.get("alert_active") and errors))
    result.update(
        armed=armed, alert_active=active,
        status="stale" if active else "waiting-for-first-upload" if not armed else "unknown" if errors else "healthy",
        reasons=reasons, check_errors=errors,
        stale_reading_suppressed=stale_reading_suppressed,
        last_upload_at=latest_upload.isoformat() if latest_upload else None,
        last_reading_at=latest.isoformat() if latest else None,
        reading_missing_since=missing_since.isoformat() if missing_since else None,
        updated_at=now.isoformat(),
    )
    return result


def notification_text(now, instruments, alerts, recoveries):
    lines = [f"Des Moines instrument freshness check (UTC): {now.isoformat()}",
             f"Threshold: {STALE_AFTER_HOURS:g} hours. Each instrument is checked independently.", ""]
    for label, ids in [("ALERT", alerts), ("RECOVERED", recoveries)]:
        for instrument_id in ids:
            item = instruments[instrument_id]
            lines.extend([f"{label}: {instrument_id}",
                          f"Reasons: {', '.join(item['reasons']) or 'no active freshness alert'}"])
            for name in ["upload", "reading"]:
                stamp = parse_timestamp(item[f"last_{name}_at"])
                age = f" ({(now - stamp).total_seconds() / 3600:.1f} hours old)" if stamp else ""
                lines.append(f"Last confirmed {name} (UTC): {stamp.isoformat() if stamp else 'not available'}{age}")
            if item.get("check_errors"):
                lines.append("Could not verify: " + ", ".join(item["check_errors"]))
            if item.get("stale_reading_suppressed"):
                lines.append("The reading is old; stale-reading notifications are disabled for this instrument.")
            lines.append("")
    lines.extend(["For no-upload: check the field laptop, scheduled uploader, network, collector.log and credentials.",
                  "For stale-reading: check the instrument acquisition/export software and Silver rebuild.",
                  "A new upload or Silver rebuild alone does not prove new observations were collected.",
                  "This incident will not repeat hourly. A recovery email follows when the configured checks pass."])
    return "\n".join(lines)


def run_monitor(s3, ses, now=None, dry_run=False):
    now = now or utc_now()
    state = load_state(s3)
    previous = state.get("instruments", {})
    if state.get("armed") and not previous:
        # Carry over the legacy global checkpoint only for its actual instrument.
        legacy_instrument = (state.get("last_upload_key") or "").split("/")[0]
        if legacy_instrument in INSTRUMENT_IDS:
            previous = {legacy_instrument: {
                "armed": True, "last_upload_at": state.get("last_upload_at"),
                "last_upload_key": state.get("last_upload_key"),
                "alert_active": state.get("status") == "stale",
            }}
    for instrument_id in STALE_READING_ALERT_EXCLUSIONS:
        prior = previous.get(instrument_id, {})
        if prior.get("reasons") == ["stale-reading"]:
            # Retire a suppressed incident without mailing a false recovery or
            # hiding a new no-upload incident.
            previous[instrument_id] = {**prior, "alert_active": False}
    with ThreadPoolExecutor(max_workers=5) as executor:
        checks = {instrument_id: executor.submit(check_instrument, s3, instrument_id,
                  previous.get(instrument_id, {}), now) for instrument_id in INSTRUMENT_IDS}
        instruments = {instrument_id: task.result() for instrument_id, task in checks.items()}
    alerts = [key for key, item in instruments.items()
              if item["alert_active"] and not previous.get(key, {}).get("alert_active")]
    recoveries = [key for key, item in instruments.items()
                  if not item["alert_active"] and previous.get(key, {}).get("alert_active")]
    subject = ("Des Moines instrument data alert: " + ", ".join(alerts)) if alerts else "Des Moines instrument data recovered: " + ", ".join(recoveries)
    text = notification_text(now, instruments, alerts, recoveries) if alerts or recoveries else None
    if text and not dry_run:
        send_email(ses, subject, text)
    status = "stale" if any(item["alert_active"] for item in instruments.values()) else "unknown" if any(item["status"] == "unknown" for item in instruments.values()) else "healthy" if any(item["armed"] for item in instruments.values()) else "waiting-for-first-upload"
    next_state = {"version": 2, "armed": any(item["armed"] for item in instruments.values()),
                  "status": status, "instruments": instruments, "updated_at": now.isoformat()}
    if not dry_run and next_state["armed"]:
        save_state(s3, next_state)
    return {**next_state, "dry_run": dry_run, "new_alerts": alerts, "recoveries": recoveries,
            "alert_sent": bool(alerts and not dry_run), "recovery_sent": bool(recoveries and not dry_run),
            "notification_preview": text if dry_run else None}


def lambda_handler(event, context):
    result = run_monitor(s3_client, ses_client, dry_run=event.get("dry_run") is True)
    print(json.dumps(result))
    return {"statusCode": 200, "body": json.dumps(result)}
