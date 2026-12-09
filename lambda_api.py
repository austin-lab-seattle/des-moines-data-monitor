import csv
import base64
import gzip
import hmac
import hashlib
import heapq
import html
import io
import json
import logging
import math
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import boto3
import api_usage
import observation_index
import public_data_policy
import sys

s3_client = boto3.client("s3")
dynamodb_client = boto3.client("dynamodb")
ses_client = boto3.client("ses")
request_logger = logging.getLogger("dashboard.requests")
request_logger.setLevel(logging.INFO)

BUCKET = os.environ.get("S3_BUCKET", "des-moines-data-pipeline-austinlab")
INSTRUMENT_IDS = ["BC-MA200", "CO2-LICOR", "NEPH-PM25", "NO2-CAPS", "SMPS"]
ENABLE_COST_KPI = os.environ.get("ENABLE_COST_KPI") == "1"
ENABLE_API_KEY_REGISTRATION = os.environ.get("ENABLE_API_KEY_REGISTRATION") == "1"
ENABLE_EMAIL_LINK_APPROVAL = os.environ.get("ENABLE_EMAIL_LINK_APPROVAL") == "1"
PUBLIC_API_KEY_REQUIRED = os.environ.get("PUBLIC_API_KEY_REQUIRED") == "1"
ACCESS_REQUESTS_TABLE = os.environ.get("ACCESS_REQUESTS_TABLE", "AQApiAccessRequests")
API_KEYS_TABLE = os.environ.get("API_KEYS_TABLE", "AQApiKeys")
RATE_LIMITS_TABLE = os.environ.get("RATE_LIMITS_TABLE", "AQApiRateLimits")
ADMIN_AUDIT_TABLE = os.environ.get("ADMIN_AUDIT_TABLE", "AQAdminAudit")
API_KEY_HASH_PEPPER = os.environ.get("API_KEY_HASH_PEPPER")
ACCESS_REQUEST_FROM_EMAIL = os.environ.get("ACCESS_REQUEST_FROM_EMAIL")
ACCESS_REQUEST_APPROVERS = tuple(dict.fromkeys(
    email.strip().lower() for email in os.environ.get("ACCESS_REQUEST_APPROVERS", "").split(",") if email.strip()
))
TEAM_CONSOLE_URL = os.environ.get("TEAM_CONSOLE_URL", "").rstrip("/")
API_ROUTES = {
    "summary": "/air-quality/v1/summary",
    "timeseries": "/air-quality/v1/timeseries",
    "observations": "/air-quality/v1/observations",
    "observations_export": "/air-quality/v1/observations/export",
    "flights": "/air-quality/v1/flights",
    "access_requests": "/air-quality/v1/access-requests",
    "verify_access": "/air-quality/v1/access-requests/verify",
    "email_decision": "/air-quality/v1/access-requests/email-decision",
}
KEYED_API_ROUTES = {
    "summary": "/air-quality/v1/keyed/summary",
    "timeseries": "/air-quality/v1/keyed/timeseries",
    "observations": "/air-quality/v1/keyed/observations",
    "observations_export": "/air-quality/v1/keyed/observations/export",
}
INTERNAL_API_ROUTES = {
    "access_requests": "/air-quality/internal/v1/access-requests",
    "access_decision": "/air-quality/internal/v1/access-requests/decision",
    "api_users": "/air-quality/internal/v1/api-users",
    "api_users_revoke": "/air-quality/internal/v1/api-users/revoke",
    "observations": "/air-quality/internal/v1/observations",
    "flags": "/air-quality/internal/v1/flags",
    "corrections": "/air-quality/internal/v1/corrections",
    "audit": "/air-quality/internal/v1/audit",
}
LEGACY_API_ROUTES = {
    "summary": "/metrics",
    "timeseries": "/series",
    "observations": "/silver-records",
    "observations_export": "/silver-download",
}

# Inventory counts come from builder snapshots. Upload metadata can be shared
# for one minute without relisting Bronze independently in each runtime.
INVENTORY_TTL_SECONDS = 60
COST_TTL_SECONDS = 3600
_inventory_cache = {"data": None, "ts": 0.0}
_latest_upload_cache = {"data": None, "ts": 0.0}
_weather_cache = {"data": None, "ts": 0.0}
_cost_cache = {"data": None, "ts": 0.0}
# Cache only small response bodies, never the growing Silver CSVs. Every hit
# requires the current S3 ETag and (for recent records) current review content.
_silver_view_cache = OrderedDict()
_missing_silver_cache = {}
MISSING_SILVER_TTL_SECONDS = 60
SILVER_VIEW_CACHE_ENTRIES = 16
SILVER_VIEW_CACHE_MAX_BODY_BYTES = 512 * 1024
REVIEW_LATEST_LIMIT = 50
REVIEW_SNAPSHOT_MAX_BYTES = 64 * 1024
EXPLORER_PAGE_SIZE = 100
EXPLORER_CACHE_MAX_BYTES = 2 * 1024 * 1024
SILVER_VIEW_CODE_VERSION = hashlib.sha256(Path(__file__).read_bytes()
    + Path(observation_index.__file__).read_bytes()
    + Path(__file__).with_name("partitioned_silver.py").read_bytes()
    + os.environ.get("DATA_TIMEZONE", "America/Los_Angeles").encode()).hexdigest()

LOCAL_TIMEZONE = ZoneInfo(os.environ.get("DATA_TIMEZONE", "America/Los_Angeles"))


def iter_s3_objects(prefix):
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        for object_summary in page.get("Contents", []):
            key = object_summary["Key"]
            if key.endswith(".keep") or key.endswith("/"):
                continue
            yield object_summary


def response(status_code, payload=None, extra_headers=None):
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
        "Access-Control-Allow-Headers": "content-type,authorization",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    return {
        "statusCode": status_code,
        "headers": headers,
        "body": "" if payload is None else json.dumps(payload),
    }


def access_response(status_code, payload=None):
    """Response for the one public POST route used to request API access."""
    return response(
        status_code,
        payload,
        {"Access-Control-Allow-Methods": "GET,POST,OPTIONS"},
    )


def request_base_url(event):
    headers = normalized_headers(event)
    host = headers.get("host")
    if not host:
        return ""
    scheme = headers.get("x-forwarded-proto") or "https"
    return f"{scheme}://{host}"


def redirect_response(event, canonical_path):
    query = event.get("rawQueryString") or ""
    location = f"{request_base_url(event)}{canonical_path}"
    if query:
        location = f"{location}?{query}"
    return response(
        308,
        {"message": "Endpoint moved", "location": location},
        {"Location": location},
    )


def parse_body(event):
    raw_body = event.get("body") or "{}"
    try:
        return json.loads(raw_body)
    except json.JSONDecodeError:
        return None


def get_route(event):
    request_context = event.get("requestContext", {})
    http_context = request_context.get("http", {})
    method = http_context.get("method") or event.get("httpMethod") or "GET"
    path = event.get("rawPath") or http_context.get("path") or event.get("path") or API_ROUTES["summary"]
    return method.upper(), path.rstrip("/") or "/"


def route_matches(path, *routes):
    return any(path == route or path.endswith(route) for route in routes)


def legacy_route_target(path):
    for name, legacy_path in LEGACY_API_ROUTES.items():
        if route_matches(path, legacy_path):
            return API_ROUTES[name]
    return None


def query_params(event):
    return event.get("queryStringParameters") or {}


def normalized_headers(event):
    return {key.lower(): value for key, value in (event.get("headers") or {}).items()}


TEAM_ROLES = {"Admin", "Reviewer", "AccessManager", "ApiApprover", "Viewer"}


def _claim_groups(value):
    """Normalize API Gateway's Cognito groups claim into a set."""
    if isinstance(value, list):
        return {group for group in value if isinstance(group, str)}
    if not isinstance(value, str) or not value.strip():
        return set()
    text = value.strip()
    if text.startswith("["):
        if not text.endswith("]"):
            return set()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return {group for group in parsed if isinstance(group, str)}
        except json.JSONDecodeError:
            pass
        text = text[1:-1].strip()
    if not text:
        return set()
    if "," in text:
        groups = [group.strip().strip("'\"") for group in text.split(",")]
        return set(groups) if all(re.fullmatch(r"[\w.:-]+", group) for group in groups) else set()
    # HTTP API authorizers can flatten an array as "[Admin ApiApprover]".
    # Only accept a whitespace-flattened list composed entirely of our known
    # roles. Never turn an unknown group named "Not Admin" into Admin access.
    groups = text.split()
    if len(groups) > 1:
        return set(groups) if set(groups) <= TEAM_ROLES else set()
    return {text} if re.fullmatch(r"[\w.:-]+", text) else set()


def team_identity(event):
    """Trust claims only after an API Gateway JWT authorizer has verified them."""
    claims = (
        event.get("requestContext", {})
        .get("authorizer", {})
        .get("jwt", {})
        .get("claims", {})
    )
    subject = str(claims.get("sub") or "").strip()
    email = normalize_email(claims.get("email"))
    groups = _claim_groups(claims.get("cognito:groups") or claims.get("groups"))
    roles = groups & TEAM_ROLES
    if not subject or not email:
        return None
    return {"subject": subject, "email": email, "roles": roles}


def require_team_role(event, allowed_roles):
    identity = team_identity(event)
    if not identity:
        return None, response(401, {"error": "Team sign-in required"})
    if not identity["roles"].intersection(set(allowed_roles)):
        return None, response(403, {"error": "Your team role does not allow this action"})
    return identity, None


EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
API_KEY_PATTERN = re.compile(r"^aqk_([a-z0-9]{16})_([A-Za-z0-9_-]{32,})$")
VERIFICATION_TOKEN_PATTERN = re.compile(r"^aqv_([0-9a-f-]{36})_([A-Za-z0-9_-]{32,})$")
EMAIL_APPROVAL_TOKEN_PATTERN = re.compile(r"^aqa_([0-9a-f-]{36})_([A-Za-z0-9_-]{43})$")
ACCESS_REQUEST_WINDOW_SECONDS = 24 * 60 * 60
ACCESS_REQUEST_RETENTION_SECONDS = 90 * 24 * 60 * 60
VERIFICATION_WINDOW_SECONDS = 30 * 60
APPROVAL_WINDOW_SECONDS = 7 * 24 * 60 * 60
EMAIL_APPROVAL_WINDOW_SECONDS = 24 * 60 * 60
PER_MINUTE_LIMIT = int(os.environ.get("API_RATE_LIMIT_PER_MINUTE", "30"))
PER_DAY_LIMIT = int(os.environ.get("API_RATE_LIMIT_PER_DAY", "5000"))
EXPORTS_PER_DAY_LIMIT = int(os.environ.get("API_EXPORT_LIMIT_PER_DAY", "20"))
EXPORT_DEFAULT_DAYS = int(os.environ.get("API_EXPORT_DEFAULT_DAYS", "14"))
EXPORT_MAX_DAYS = int(os.environ.get("API_EXPORT_MAX_DAYS", "31"))
EXPORT_MAX_ROWS = int(os.environ.get("API_EXPORT_MAX_ROWS", "250000"))
EXPORT_URL_TTL_SECONDS = 300
READ_SCOPES = {
    "summary": "read:summary",
    "timeseries": "read:timeseries",
    "observations": "read:observations",
    "observations_export": "read:export",
}


def ddb_string(item, name, default=None):
    value = (item or {}).get(name)
    if not value:
        return default
    return value.get("S", default)


def ddb_number(item, name, default=None):
    value = (item or {}).get(name)
    if not value:
        return default
    try:
        return int(value.get("N"))
    except (TypeError, ValueError):
        return default


def ddb_string_list(item, name):
    return (item or {}).get(name, {}).get("SS", [])


def normalize_email(value):
    email = str(value or "").strip().lower()
    return email if len(email) <= 254 and EMAIL_PATTERN.fullmatch(email) else None


def limit_text(value, maximum):
    return str(value or "").strip()[:maximum]


def access_registration_ready():
    console = urllib.parse.urlsplit(TEAM_CONSOLE_URL)
    return bool(ENABLE_API_KEY_REGISTRATION and API_KEY_HASH_PEPPER and ACCESS_REQUEST_FROM_EMAIL
                and ACCESS_REQUEST_APPROVERS and all(normalize_email(email) for email in ACCESS_REQUEST_APPROVERS)
                and console.scheme == "https" and console.netloc and not console.query and not console.fragment)


def key_hash(raw_key):
    if not API_KEY_HASH_PEPPER:
        return None
    return hmac.new(
        API_KEY_HASH_PEPPER.encode("utf-8"),
        raw_key.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verification_email(request, raw_token, event):
    recipient = ddb_string(request, "email")
    name = ddb_string(request, "name") or "researcher"
    console = urllib.parse.urlsplit(TEAM_CONSOLE_URL)
    # Never build security links from caller-controlled Host/proxy headers.
    origin = f"{console.scheme}://{console.netloc}"
    verification_url = f"{origin}{API_ROUTES['verify_access']}?token={raw_token}"
    text = (
        f"Hello {name},\n\n"
        "Verify your email address so the research team can review your request for a read-only Des Moines Air Quality API key.\n\n"
        f"Verify email: {verification_url}\n\n"
        "This link expires in 30 minutes and can be used once. If you did not request an API key, ignore this message.\n"
    )
    return {
        "Source": ACCESS_REQUEST_FROM_EMAIL,
        "Destination": {"ToAddresses": [recipient]},
        "Message": {
            "Subject": {"Data": "Verify your Des Moines Air Quality API request", "Charset": "UTF-8"},
            "Body": {"Text": {"Data": text, "Charset": "UTF-8"}},
        },
    }


def key_delivery_email(request, raw_key, key_id):
    recipient = ddb_string(request, "email")
    name = ddb_string(request, "name") or "researcher"
    text = (
        f"Hello {name},\n\nYour verified request has been approved by the research team. Here is your personal read-only Des Moines Air Quality API key.\n\n"
        f"API key: {raw_key}\nKey ID: {key_id}\n\n"
        "Send the key only in the x-api-key request header. Store it in a secret manager or environment variable. "
        "Do not put it in a URL, repository, notebook, screenshot, or shared document.\n\n"
        "This key cannot change or flag observations.\n"
    )
    return {
        "Source": ACCESS_REQUEST_FROM_EMAIL,
        "Destination": {"ToAddresses": [recipient]},
        "Message": {
            "Subject": {"Data": "Your Des Moines Air Quality API key", "Charset": "UTF-8"},
            "Body": {"Text": {"Data": text, "Charset": "UTF-8"}},
        },
    }


def find_recent_access_request(email):
    result = dynamodb_client.query(
        TableName=ACCESS_REQUESTS_TABLE,
        IndexName="email-created-at-index",
        KeyConditionExpression="email = :email",
        ExpressionAttributeValues={":email": {"S": email}},
        ScanIndexForward=False,
        Limit=1,
    )
    items = result.get("Items") or []
    return items[0] if items else None


def create_access_request(event):
    """Verify email ownership before placing a request in the human-review queue."""
    if not access_registration_ready():
        return access_response(503, {"error": "API access registration is not available"})

    payload = parse_body(event)
    if not isinstance(payload, dict):
        return access_response(400, {"error": "Invalid JSON body"})

    email = normalize_email(payload.get("email"))
    name = limit_text(payload.get("name"), 120)
    organization = limit_text(payload.get("organization"), 160)
    use_case = limit_text(payload.get("use_case"), 1000)
    if not email or not name or not use_case:
        return access_response(400, {
            "error": "Name, email, and intended use are required",
        })

    now = datetime.now(timezone.utc)
    now_epoch = int(now.timestamp())
    try:
        recent_request = find_recent_access_request(email)
        recent_created = ddb_number(recent_request, "created_at_epoch", 0) or 0
        recent_status = ddb_string(recent_request, "status")
        recent_verification_expiry = (
            ddb_number(recent_request, "verification_expires_epoch", 0) or 0
        )
        if recent_request and recent_status == "ACTIVE":
            return access_response(202, {
                "message": (
                    "A personal API key has already been issued to this address. "
                    "Contact the project team if it must be revoked or replaced."
                ),
            })
        if recent_request and recent_status in {"PENDING_APPROVAL", "APPROVING"} and now_epoch < (ddb_number(recent_request, "approval_expires_epoch", 0) or 0):
            return access_response(202, {"message": "Your verified request is awaiting research-team approval."})
        if (
            recent_request
            and now_epoch - recent_created < ACCESS_REQUEST_WINDOW_SECONDS
            and recent_status == "PENDING_VERIFICATION"
            and recent_verification_expiry > now_epoch
        ):
            return access_response(202, {
                "message": "Check your email for the verification link.",
            })
    except Exception as exc:
        print(f"Could not check API access request state: {exc}")
        return access_response(503, {"error": "API access registration is temporarily unavailable"})

    request_id = str(uuid.uuid4())
    raw_token = f"aqv_{request_id}_{secrets.token_urlsafe(32)}"
    item = {
        "request_id": {"S": request_id},
        "email": {"S": email},
        "name": {"S": name},
        "organization": {"S": organization},
        "use_case": {"S": use_case},
        "status": {"S": "PENDING_VERIFICATION"},
        "verification_token_hash": {"S": key_hash(raw_token)},
        "verification_expires_epoch": {"N": str(now_epoch + VERIFICATION_WINDOW_SECONDS)},
        "approval_expires_epoch": {"N": str(now_epoch + APPROVAL_WINDOW_SECONDS)},
        "created_at": {"S": now.isoformat()},
        "created_at_epoch": {"N": str(now_epoch)},
        "ttl": {"N": str(now_epoch + ACCESS_REQUEST_RETENTION_SECONDS)},
    }
    try:
        dynamodb_client.put_item(
            TableName=ACCESS_REQUESTS_TABLE,
            Item=item,
            ConditionExpression="attribute_not_exists(request_id)",
        )
        ses_client.send_email(**verification_email(item, raw_token, event))
    except Exception as exc:
        print(f"Could not create API access request: {exc}")
        return access_response(503, {"error": "API access registration is temporarily unavailable"})

    return access_response(202, {
        "message": "Check your email and open the verification link within 30 minutes.",
    })


def verify_access_request(event):
    if not access_registration_ready():
        return access_response(503, {"error": "API access registration is not available"})
    try:
        body = event.get("body") or ""
        if event.get("isBase64Encoded"):
            body = base64.b64decode(body, validate=True).decode("utf-8")
        raw_token = str(urllib.parse.parse_qs(body).get("token", [""])[0]).strip()
    except (ValueError, UnicodeError):
        return access_response(400, {"error": "Invalid verification submission"})
    match = VERIFICATION_TOKEN_PATTERN.fullmatch(raw_token)
    if not match:
        return access_response(400, {"error": "Invalid verification link"})

    request_id = match.group(1)
    now = datetime.now(timezone.utc)
    now_epoch = int(now.timestamp())
    try:
        result = dynamodb_client.get_item(
            TableName=ACCESS_REQUESTS_TABLE,
            Key={"request_id": {"S": request_id}},
            ConsistentRead=True,
        )
        request = result.get("Item")
        expected_hash = ddb_string(request, "verification_token_hash")
        if (
            not request
            or ddb_string(request, "status") not in {"PENDING_VERIFICATION", "PENDING_APPROVAL"}
            or not expected_hash
            or now_epoch > (ddb_number(request, "verification_expires_epoch", 0) or 0)
            or not hmac.compare_digest(key_hash(raw_token), expected_hash)
        ):
            return access_response(400, {"error": "Verification link is invalid or expired"})

        # Claim notification delivery. Retain the verification hash until SES
        # accepts the notification so a failed send can be retried safely.
        try:
            dynamodb_client.update_item(
                TableName=ACCESS_REQUESTS_TABLE, Key={"request_id": {"S": request_id}},
                UpdateExpression="SET #status = :pending, verified_at = if_not_exists(verified_at, :now), notification_lease_until = :lease, approval_expires_epoch = if_not_exists(approval_expires_epoch, :expires)",
                ConditionExpression="(#status = :unverified OR #status = :pending) AND verification_token_hash = :hash AND attribute_not_exists(notification_sent_at) AND (attribute_not_exists(notification_lease_until) OR notification_lease_until < :epoch)",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":pending": {"S": "PENDING_APPROVAL"}, ":unverified": {"S": "PENDING_VERIFICATION"},
                    ":now": {"S": now.isoformat()}, ":epoch": {"N": str(now_epoch)}, ":lease": {"N": str(now_epoch + 60)}, ":hash": {"S": expected_hash},
                    ":expires": {"N": str((ddb_number(request, "created_at_epoch", now_epoch) or now_epoch) + APPROVAL_WINDOW_SECONDS)}},
            )
        except Exception as exc:
            if getattr(exc, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return access_response(202, {"message": "Verification is already processing. Please retry shortly if needed."})
            raise
        try:
            if ENABLE_EMAIL_LINK_APPROVAL:
                request = prepare_email_approval(request_id, now_epoch)
                for recipient in ACCESS_REQUEST_APPROVERS:
                    ses_client.send_email(**approval_notification_email(request, recipient))
            else:
                ses_client.send_email(**approval_notification_email(request))
        except Exception:
            dynamodb_client.update_item(
                TableName=ACCESS_REQUESTS_TABLE, Key={"request_id": {"S": request_id}},
                UpdateExpression="SET notification_status = :failed REMOVE notification_lease_until",
                ExpressionAttributeValues={":failed": {"S": "FAILED"}},
            )
            raise
        dynamodb_client.update_item(
            TableName=ACCESS_REQUESTS_TABLE, Key={"request_id": {"S": request_id}},
            UpdateExpression="SET notification_sent_at = :now, notification_status = :sent REMOVE verification_token_hash, notification_lease_until",
            ExpressionAttributeValues={":now": {"S": now.isoformat()}, ":sent": {"S": "SENT"}},
        )
    except Exception:
        # Never include request bodies, verification tokens or keys in logs.
        print("API access verification/notification failed")
        return access_response(503, {"error": "Team notification could not be completed. Retry this verification link while it remains valid, or contact the team to check your request status."})

    return access_response(200, {
        "message": "Email verified. The research team has been notified. Your key will be emailed only after approval."
    })


def email_approval_token(request, recipient, decision):
    # A stored nonce lets notification retries reproduce the same links without
    # storing bearer credentials. The server-only pepper and a separate HMAC
    # domain are required to derive them; nonce + stored hashes are not enough.
    material = json.dumps(["email-approval-v1", ddb_string(request, "request_id"),
        ddb_string(request, "email_approval_nonce"), recipient, decision], separators=(",", ":"))
    secret = hmac.new(API_KEY_HASH_PEPPER.encode(), material.encode(), hashlib.sha256).digest()
    return f"aqa_{ddb_string(request, 'request_id')}_{base64.urlsafe_b64encode(secret).decode().rstrip('=')}"


def prepare_email_approval(request_id, epoch):
    request = dynamodb_client.get_item(TableName=ACCESS_REQUESTS_TABLE,
        Key={"request_id": {"S": request_id}}, ConsistentRead=True).get("Item")
    if ddb_string(request, "status") != "PENDING_APPROVAL" or not ddb_string(request, "verified_at"):
        raise ValueError("Request is no longer awaiting approval")
    if ddb_string(request, "email_approval_nonce"):
        # Never rotate already-delivered links during a partial SES retry.
        return request
    request["email_approval_nonce"] = {"S": secrets.token_urlsafe(32)}
    expires = min(epoch + EMAIL_APPROVAL_WINDOW_SECONDS, ddb_number(request, "approval_expires_epoch", 0) or 0)
    tokens = {}
    for recipient in ACCESS_REQUEST_APPROVERS:
        for decision in ("approve", "reject"):
            tokens[key_hash(email_approval_token(request, recipient, decision))] = {"M": {
                "recipient": {"S": recipient}, "decision": {"S": decision}, "expires": {"N": str(expires)}}}
    dynamodb_client.update_item(TableName=ACCESS_REQUESTS_TABLE, Key={"request_id": {"S": request_id}},
        UpdateExpression="SET email_approval_nonce = :nonce, email_approval_tokens = :tokens, email_approval_expires = :expires",
        ConditionExpression="#status = :pending AND attribute_exists(verified_at) AND approval_expires_epoch > :epoch AND attribute_not_exists(email_approval_nonce)",
        ExpressionAttributeNames={"#status": "status"}, ExpressionAttributeValues={
            ":nonce": request["email_approval_nonce"], ":tokens": {"M": tokens}, ":expires": {"N": str(expires)},
            ":pending": {"S": "PENDING_APPROVAL"}, ":epoch": {"N": str(epoch)}})
    request["email_approval_tokens"] = {"M": tokens}
    request["email_approval_expires"] = {"N": str(expires)}
    return request


def approval_notification_email(request, recipient=None):
    request_id = ddb_string(request, "request_id")
    url = f"{TEAM_CONSOLE_URL}?request_id={urllib.parse.quote(request_id)}"
    details = [("Name", "name"), ("Email", "email"), ("Organization", "organization"), ("Intended use", "use_case")]
    text = "A verified researcher has requested a read-only Des Moines Air Quality API key.\n\n"
    text += "\n".join(f"{label}: {ddb_string(request, field, '')}" for label, field in details)
    text += f"\n\nReview, approve or reject: {url}\n\nTeam sign-in and confirmation are required. Opening this link does not approve access. This request expires seven days after submission."
    rows = "".join(f"<dt><b>{label}</b></dt><dd>{html.escape(ddb_string(request, field, ''))}</dd>" for label, field in details)
    if recipient is not None:
        console = urllib.parse.urlsplit(TEAM_CONSOLE_URL)
        origin = f"{console.scheme}://{console.netloc}"
        links = {decision: f"{origin}{API_ROUTES['email_decision']}?token={email_approval_token(request, recipient, decision)}"
            for decision in ("approve", "reject")}
        expires = datetime.fromtimestamp(ddb_number(request, "email_approval_expires"), timezone.utc).strftime("%b %d, %Y %H:%M UTC")
        text = "A verified researcher has requested a read-only Des Moines Air Quality API key.\n\n"
        text += "\n".join(f"{label}: {ddb_string(request, field, '')}" for label, field in details)
        text += (f"\n\nApprove: {links['approve']}\nReject: {links['reject']}\n\n"
            f"No sign-in is required. Review the details and confirm your decision on the next page. Links expire {expires} and can be used once. "
            "Opening a link does not approve or reject. Do not forward this email: anyone holding a link can use it. "
            f"The key is sent only to the verified requester. Team Console fallback: {url}")
        return {"Source": ACCESS_REQUEST_FROM_EMAIL, "Destination": {"ToAddresses": [recipient]},
            "Message": {"Subject": {"Data": "Approval requested: Des Moines Air Quality API access", "Charset": "UTF-8"},
                "Body": {"Text": {"Data": text, "Charset": "UTF-8"}, "Html": {"Data":
                    f'<h2>API access request</h2><p>Email ownership verified. No key has been issued.</p><dl>{rows}</dl>'
                    f'<p><a href="{html.escape(links["approve"], quote=True)}">Approve access</a> &nbsp; '
                    f'<a href="{html.escape(links["reject"], quote=True)}">Reject access</a></p>'
                    f'<p>No sign-in required. Confirm on the next page. Links expire {expires} and can be used once. Opening a link cannot decide access.</p>'
                    f'<p><b>Do not forward:</b> anyone holding a link can use it.</p><p><a href="{html.escape(url, quote=True)}">Team Console fallback</a></p>',
                    "Charset": "UTF-8"}}}}
    return {"Source": ACCESS_REQUEST_FROM_EMAIL, "Destination": {"ToAddresses": list(ACCESS_REQUEST_APPROVERS)},
        "Message": {"Subject": {"Data": "Approval requested: Des Moines Air Quality API access", "Charset": "UTF-8"},
            "Body": {"Text": {"Data": text, "Charset": "UTF-8"}, "Html": {"Data":
                f'<h2>API access request</h2><p>Email ownership verified. No key has been issued.</p><dl>{rows}</dl><p><a href="{html.escape(url, quote=True)}">Review / Approve / Reject</a></p><p>Team sign-in and explicit confirmation are required. Opening this email or link cannot approve access.</p>', "Charset": "UTF-8"}}}}


def require_access_approver(event):
    identity, denied = require_team_role(event, {"Admin", "AccessManager", "ApiApprover"})
    if denied:
        return None, denied
    claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
    if identity["email"] not in ACCESS_REQUEST_APPROVERS or str(claims.get("email_verified")).lower() != "true":
        return None, response(403, {"error": "Only configured approvers with a verified team account can review access requests"})
    return identity, None


def access_request_public_fields(item):
    return {field: ddb_string(item, field, "") for field in (
        "request_id", "name", "email", "organization", "use_case", "status", "created_at", "verified_at", "approved_by", "approved_at", "rejected_by", "rejected_at")} | {
        "expires_at": datetime.fromtimestamp(ddb_number(item, "approval_expires_epoch", 0) or 0, timezone.utc).isoformat(),
        "actionable": ddb_string(item, "status") == "PENDING_APPROVAL" and bool(ddb_string(item, "verified_at"))
            and time.time() < (ddb_number(item, "approval_expires_epoch", 0) or 0)}


def verification_page(event, result=None):
    # Email scanners may open GET links. Neither GET nor a preview sends mail,
    # verifies ownership, changes status or issues a key.
    if result is None:
        token = str(query_params(event).get("token") or "")
        if not VERIFICATION_TOKEN_PATTERN.fullmatch(token):
            result = access_response(400, {"error": "Invalid verification link"})
        else:
            body = f'<h1>Confirm your email</h1><p>Submit below to verify email ownership and send your request to the research team. No API key is issued until a team member approves.</p><form method="post" action="{API_ROUTES["verify_access"]}"><input type="hidden" name="token" value="{html.escape(token, quote=True)}"><button type="submit">Verify email and request review</button></form>'
    if result is not None:
        payload = json.loads(result["body"])
        body = f'<h1>API access request</h1><p>{html.escape(payload.get("message") or payload.get("error") or "Request processed")}</p>'
    return {"statusCode": result["statusCode"] if result else 200,
        "headers": {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'", "X-Content-Type-Options": "nosniff"},
        "body": f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Des Moines API access</title></head><body>{body}</body></html>'}


def email_decision_page(event):
    """Possession of a scoped email link is authority, not proof of identity.

    GET only previews; an explicit POST is required even for email scanners.
    No Cognito session is required and no supplied email/request/decision is
    trusted: those values come exclusively from the stored token authority.
    """
    status, message, content = 400, "This approval link is invalid, expired or already used.", ""
    try:
        if not ENABLE_EMAIL_LINK_APPROVAL or not access_registration_ready():
            status, message = 503, "Email approval is unavailable. Use the Team Console instead."
        else:
            method = event.get("requestContext", {}).get("http", {}).get("method", "GET").upper()
            if method not in {"GET", "POST"}:
                return response(405, {"error": "Method not allowed"})
            if method == "POST":
                raw_body = event.get("body") or ""
                if len(raw_body) > 4096:
                    raise ValueError("Oversized submission")
                if event.get("isBase64Encoded"):
                    raw_body = base64.b64decode(raw_body, validate=True).decode("utf-8")
                submitted = urllib.parse.parse_qs(raw_body, max_num_fields=8)
                token = submitted.get("token", [""])[0]
            else:
                token = str(query_params(event).get("token") or "")
            match = EMAIL_APPROVAL_TOKEN_PATTERN.fullmatch(token)
            if match:
                request_id, token_hash = match.group(1), key_hash(token)
                request = dynamodb_client.get_item(TableName=ACCESS_REQUESTS_TABLE,
                    Key={"request_id": {"S": request_id}}, ConsistentRead=True).get("Item")
                authority = (request or {}).get("email_approval_tokens", {}).get("M", {}).get(token_hash, {}).get("M", {})
                recipient, decision = ddb_string(authority, "recipient"), ddb_string(authority, "decision")
                epoch = int(time.time())
                valid = (ddb_string(request, "status") == "PENDING_APPROVAL" and ddb_string(request, "verified_at")
                    and recipient in ACCESS_REQUEST_APPROVERS and decision in {"approve", "reject"}
                    and epoch < (ddb_number(authority, "expires", 0) or 0)
                    and epoch < (ddb_number(request, "approval_expires_epoch", 0) or 0))
                if valid and method == "GET":
                    status, message = 200, "Review the request and confirm your decision. No sign-in is required."
                    details = [("Name", "name"), ("Verified email", "email"), ("Organization", "organization"), ("Intended use", "use_case")]
                    rows = "".join(f'<dt>{label}</dt><dd>{html.escape(ddb_string(request, field, ""))}</dd>' for label, field in details)
                    action = "Approve" if decision == "approve" else "Reject"
                    explanation = ("A read-only API key will be emailed only to the verified requester above."
                        if decision == "approve" else "No API key will be issued.")
                    content = (f'<dl>{rows}</dl><p>{explanation}</p><p>This link was sent to {html.escape(recipient)}. '
                        'Possession of the link authorizes this decision; do not forward it.</p>'
                        f'<form method="post" action="{API_ROUTES["email_decision"]}">'
                        f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
                        f'<button type="submit">Confirm: {action} access</button></form>')
                elif valid:
                    source_ip = str(event.get("requestContext", {}).get("http", {}).get("sourceIp") or "unknown")
                    limited = increment_rate_counter(f"email-approval:{key_hash(source_ip)}:{epoch // 60}", 30,
                        epoch + 120, max(1, 60 - epoch % 60))
                    # Audit the link recipient as such, never as a verified
                    # Cognito person or MFA-authenticated account.
                    identity = {"email": recipient, "subject": f"email-link:{recipient}", "roles": set()}
                    result = limited or decide_access_request({"body": json.dumps({"request_id": request_id, "decision": decision})},
                        identity, email_authority=token_hash)
                    status = result["statusCode"]
                    payload = json.loads(result["body"])
                    message = payload.get("message") or payload.get("error") or "Request processed."
                    if status >= 500:
                        message += " If this link no longer works, use the Team Console to review the request."
    except (ValueError, UnicodeError, TypeError):
        pass
    except Exception:
        # Do not log the event, link, form, request details or bearer token.
        status, message = 503, "Email approval is temporarily unavailable. No key is returned here."
        print("Email approval could not be completed; secrets omitted")
    style = "body{margin:0;background:#eef5f8;color:#152633;font:17px/1.6 system-ui,sans-serif}main{max-width:640px;margin:6vh auto;padding:32px;background:white;border:1px solid #ccdfe8;border-radius:18px}h1{color:#10677e;font-size:30px}dt{font-weight:700;color:#365565}dd{margin:0 0 16px;overflow-wrap:anywhere;white-space:pre-wrap}button{background:#087e9c;color:white;border:0;border-radius:8px;padding:14px 22px;font:700 17px system-ui;cursor:pointer}a{color:#10677e}small{color:#557080}@media(max-width:700px){main{margin:20px;padding:24px}}"
    return {"statusCode": status, "headers": {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"},
        "body": '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>Des Moines API access</title><style>{style}</style></head><body><main><small>Des Moines Air | Research API</small>'
            f'<h1>API access decision</h1><p>{html.escape(message)}</p>{content}'
            f'<p><a href="{html.escape(TEAM_CONSOLE_URL, quote=True)}">Open Team Console</a></p></main></body></html>'}


def get_access_requests(event, identity):
    request_id = str(query_params(event).get("request_id") or "").strip()
    if request_id and not re.fullmatch(r"[0-9a-f-]{36}", request_id):
        return response(400, {"error": "Invalid request ID"})
    try:
        if request_id:
            item = dynamodb_client.get_item(TableName=ACCESS_REQUESTS_TABLE, Key={"request_id": {"S": request_id}}, ConsistentRead=True).get("Item")
            items = [item] if item else []
        else:
            items = query_by_status(ACCESS_REQUESTS_TABLE, "PENDING_APPROVAL")
        return response(200, {"requests": [access_request_public_fields(item) for item in items],
            "viewer": {"email": identity["email"], "roles": sorted(identity["roles"]), "can_approve": True}}, {"Cache-Control": "no-store"})
    except Exception:
        return response(503, {"error": "Access requests could not be loaded"})


def decide_access_request(event, identity, email_authority=None):
    payload = parse_body(event)
    if not isinstance(payload, dict):
        return response(400, {"error": "Invalid JSON body"})
    request_id = str(payload.get("request_id") or "")
    decision = payload.get("decision")
    if not re.fullmatch(r"[0-9a-f-]{36}", request_id) or decision not in {"approve", "reject"}:
        return response(400, {"error": "A valid request ID and approve/reject decision are required"})
    if not access_registration_ready():
        return response(503, {"error": "Access approval is not configured"})
    now = datetime.now(timezone.utc)
    epoch = int(now.timestamp())
    audit_id = None
    claimed = False
    key_id = None
    try:
        request = dynamodb_client.get_item(TableName=ACCESS_REQUESTS_TABLE, Key={"request_id": {"S": request_id}}, ConsistentRead=True).get("Item")
        if not request:
            return response(404, {"error": "Access request not found"})
        if ddb_string(request, "status") != "PENDING_APPROVAL" or not ddb_string(request, "verified_at"):
            return response(409, {"error": "Only verified requests awaiting approval can be decided"})
        if epoch >= (ddb_number(request, "approval_expires_epoch", 0) or 0):
            return response(410, {"error": "This request has expired. The researcher must submit a new request"})
        audit_id = begin_audit_event(identity, f"{decision.upper()}_API_REQUEST", request_id,
            {"authorization_method": "email_link", "identity_verified": False} if email_authority else None)
        if not audit_id:
            return response(503, {"error": "Audit logging is unavailable; no change was made"})
        condition = "#status = :pending AND attribute_exists(verified_at) AND approval_expires_epoch > :epoch"
        values = {":pending": {"S": "PENDING_APPROVAL"}, ":epoch": {"N": str(epoch)}, ":now": {"S": now.isoformat()}, ":actor": {"S": identity["email"]}}
        names = {"#status": "status"}
        if email_authority:
            # Check token authority inside the same conditional claim that
            # inserts the key. A pre-read alone cannot prevent revoke/race use.
            names["#email_token"] = email_authority
            condition += " AND email_approval_tokens.#email_token.recipient = :actor AND email_approval_tokens.#email_token.decision = :decision AND email_approval_tokens.#email_token.#expires > :epoch"
            names["#expires"] = "expires"
            values[":decision"] = {"S": decision}
        if decision == "reject":
            dynamodb_client.update_item(TableName=ACCESS_REQUESTS_TABLE, Key={"request_id": {"S": request_id}},
                UpdateExpression="SET #status = :rejected, rejected_by = :actor, rejected_at = :now REMOVE verification_token_hash, email_approval_tokens",
                ConditionExpression=condition, ExpressionAttributeNames=names,
                ExpressionAttributeValues=values | {":rejected": {"S": "REJECTED"}})
            finish_audit_event(audit_id, "SUCCEEDED")
            return response(200, {"message": "Request rejected. No key was issued", "audit_id": audit_id})
        key_id = secrets.token_hex(8)
        raw_key = f"aqk_{key_id}_{secrets.token_urlsafe(32)}"
        key_item = {"key_id": {"S": key_id}, "key_hash": {"S": key_hash(raw_key)}, "status": {"S": "PENDING_DELIVERY"},
            "request_id": {"S": request_id}, "email": {"S": ddb_string(request, "email")}, "scopes": {"SS": list(READ_SCOPES.values())},
            "created_at": {"S": now.isoformat()}, "created_at_epoch": {"N": str(epoch)}}
        dynamodb_client.transact_write_items(TransactItems=[
            {"Put": {"TableName": API_KEYS_TABLE, "Item": key_item, "ConditionExpression": "attribute_not_exists(key_id)"}},
            {"Update": {"TableName": ACCESS_REQUESTS_TABLE, "Key": {"request_id": {"S": request_id}},
                "UpdateExpression": "SET #status = :issuing, approved_by = :actor, approved_at = :now, key_id = :key_id REMOVE verification_token_hash, email_approval_tokens",
                "ConditionExpression": condition, "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values | {":issuing": {"S": "APPROVING"}, ":key_id": {"S": key_id}}}},
        ])
        claimed = True
        ses_client.send_email(**key_delivery_email(request, raw_key, key_id))
        dynamodb_client.transact_write_items(TransactItems=[
            {"Update": {"TableName": API_KEYS_TABLE, "Key": {"key_id": {"S": key_id}}, "UpdateExpression": "SET #status = :active",
                "ConditionExpression": "#status = :delivery", "ExpressionAttributeNames": {"#status": "status"},
                "ExpressionAttributeValues": {":active": {"S": "ACTIVE"}, ":delivery": {"S": "PENDING_DELIVERY"}}}},
            {"Update": {"TableName": ACCESS_REQUESTS_TABLE, "Key": {"request_id": {"S": request_id}}, "UpdateExpression": "SET #status = :active",
                "ConditionExpression": "#status = :issuing AND key_id = :key_id", "ExpressionAttributeNames": {"#status": "status"},
                "ExpressionAttributeValues": {":active": {"S": "ACTIVE"}, ":issuing": {"S": "APPROVING"}, ":key_id": {"S": key_id}}}},
        ])
        finish_audit_event(audit_id, "SUCCEEDED")
        return response(200, {"message": "Request approved. The read-only key was emailed to the verified requester", "key_id": key_id, "audit_id": audit_id})
    except Exception as exc:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        if claimed:
            # A network timeout may hide a successful activation. Read back
            # before cleanup; never revoke an unrelated or already active key.
            try:
                current = dynamodb_client.get_item(TableName=API_KEYS_TABLE, Key={"key_id": {"S": key_id}}, ConsistentRead=True).get("Item")
                if ddb_string(current, "status") == "ACTIVE":
                    finish_audit_event(audit_id, "SUCCEEDED")
                    return response(200, {"message": "Request approved and key delivery accepted", "key_id": key_id, "audit_id": audit_id})
                dynamodb_client.transact_write_items(TransactItems=[
                    {"Update": {"TableName": API_KEYS_TABLE, "Key": {"key_id": {"S": key_id}}, "UpdateExpression": "SET #status = :revoked, revocation_reason = :reason",
                        "ConditionExpression": "#status = :delivery", "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {":revoked": {"S": "REVOKED"}, ":delivery": {"S": "PENDING_DELIVERY"}, ":reason": {"S": "DELIVERY_FAILED"}}}},
                    {"Update": {"TableName": ACCESS_REQUESTS_TABLE, "Key": {"request_id": {"S": request_id}}, "UpdateExpression": "SET #status = :pending REMOVE key_id, approved_at, approved_by",
                        "ConditionExpression": "#status = :issuing AND key_id = :key_id", "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {":pending": {"S": "PENDING_APPROVAL"}, ":issuing": {"S": "APPROVING"}, ":key_id": {"S": key_id}}}},
                ])
            except Exception:
                print("API approval delivery needs operator reconciliation; no pending-delivery key can authenticate")
        if audit_id:
            finish_audit_event(audit_id, "FAILED", "Access decision failed; secrets omitted")
        status = 409 if code in {"ConditionalCheckFailedException", "TransactionCanceledException"} else 503
        return response(status, {"error": "The request changed or delivery failed. Refresh before retrying; no raw key is returned"})


def public_api_key(event):
    headers = normalized_headers(event)
    key = headers.get("x-api-key", "")
    authorization = headers.get("authorization", "")
    if not key and authorization.lower().startswith("bearer "):
        key = authorization[7:].strip()
    return str(key).strip()


def increment_rate_counter(counter_id, limit, ttl, retry_after):
    try:
        dynamodb_client.update_item(
            TableName=RATE_LIMITS_TABLE,
            Key={"counter_id": {"S": counter_id}},
            UpdateExpression="SET #ttl = :ttl ADD request_count :one",
            ConditionExpression="attribute_not_exists(request_count) OR request_count < :limit",
            ExpressionAttributeNames={"#ttl": "ttl"},
            ExpressionAttributeValues={
                ":ttl": {"N": str(ttl)},
                ":one": {"N": "1"},
                ":limit": {"N": str(limit)},
            },
        )
        return None
    except Exception as exc:
        error_code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        if error_code == "ConditionalCheckFailedException":
            return response(
                429,
                {"error": "API rate limit exceeded"},
                {"Retry-After": str(retry_after)},
            )
        print(f"Could not update API rate counter: {exc}")
        return response(503, {"error": "API rate limiting is temporarily unavailable"})


def enforce_rate_limit(key_id, required_scope):
    now = datetime.now(timezone.utc)
    now_epoch = int(now.timestamp())
    minute_bucket = now_epoch // 60
    result = increment_rate_counter(
        f"{key_id}:minute:{minute_bucket}",
        PER_MINUTE_LIMIT,
        now_epoch + 120,
        max(1, 60 - (now_epoch % 60)),
    )
    if result:
        return result

    day_bucket = now.strftime("%Y-%m-%d")
    day_limit = EXPORTS_PER_DAY_LIMIT if required_scope == READ_SCOPES["observations_export"] else PER_DAY_LIMIT
    counter_type = "exports" if required_scope == READ_SCOPES["observations_export"] else "requests"
    result = increment_rate_counter(
        f"{key_id}:{counter_type}:{day_bucket}",
        day_limit,
        now_epoch + (2 * 24 * 60 * 60),
        24 * 60 * 60,
    )
    if result:
        return result
    try:
        dynamodb_client.update_item(
            TableName=API_KEYS_TABLE,
            Key={"key_id": {"S": key_id}},
            UpdateExpression="SET last_used_at = :now, last_used_at_epoch = :epoch",
            ExpressionAttributeValues={
                ":now": {"S": now.isoformat()},
                ":epoch": {"N": str(now_epoch)},
            },
        )
    except Exception as exc:
        # Authentication and rate limiting succeeded; usage metadata is useful
        # for operators but must not make an otherwise valid research request fail.
        print(f"Could not update API key last-used metadata: {exc}")
    return None


def require_public_api_access(event, required_scope, force=False):
    """Validate an issued API key when key enforcement is explicitly enabled."""
    supplied_key = public_api_key(event)
    if not PUBLIC_API_KEY_REQUIRED and not force and not supplied_key:
        return None
    if not API_KEY_HASH_PEPPER:
        print("Public API key enforcement enabled without API_KEY_HASH_PEPPER")
        return response(503, {"error": "API key authentication is not configured"})

    if not supplied_key:
        return response(401, {"error": "API key required"})
    match = API_KEY_PATTERN.fullmatch(supplied_key)
    if not match:
        return response(403, {"error": "Invalid API key"})

    key_id = match.group(1)
    try:
        result = dynamodb_client.get_item(
            TableName=API_KEYS_TABLE,
            Key={"key_id": {"S": key_id}},
            ConsistentRead=True,
        )
        item = result.get("Item")
    except Exception as exc:
        print(f"Could not validate public API key: {exc}")
        return response(503, {"error": "API key authentication is temporarily unavailable"})

    expected_hash = ddb_string(item, "key_hash")
    if (
        not item
        or ddb_string(item, "status") != "ACTIVE"
        or not expected_hash
        or not hmac.compare_digest(key_hash(supplied_key), expected_hash)
        or required_scope not in ddb_string_list(item, "scopes")
    ):
        return response(403, {"error": "Invalid API key"})
    limited = enforce_rate_limit(key_id, required_scope)
    if limited is None:
        event['_api_usage'] = {'key_id': key_id, 'email': ddb_string(item, 'email', ''),
                               'scope': required_scope, 'at': datetime.now(timezone.utc).isoformat()}
    return limited


# --- Row detection: which lines are real data rows vs headers and comments ---

def clean_field(field):
    return field.strip().lstrip("\ufeff").strip('"').strip().replace("cm�", "cm³")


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


def is_data_row(instrument_id, line):
    stripped = line.strip().lstrip("\ufeff")
    if not stripped or stripped.startswith(('%', '#')):
        return False

    # New field-laptop captures preserve the exact serial payload in a simple
    # Bronze envelope: PC_Date_Time<TAB>Raw_Line. Unwrap only for row counting;
    # the Silver builder owns parsing and transformation.
    envelope = re.match(
        r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?\t(.*)$",
        stripped,
    )
    payload = envelope.group(1) if envelope else stripped

    if instrument_id == "CO2-LICOR" and "<li850>" in payload and "</li850>" in payload:
        return True
    if instrument_id == "NEPH-PM25" and re.search(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\s*-?[\d.]+,",
        payload.replace("\x00", ""),
    ):
        return True
    if instrument_id == "NO2-CAPS":
        # Raw CAPS wire data is nine numeric fields. The leading time token's
        # format is not assumed (seen as 1904-epoch seconds and as HHMMSS); the
        # nine numeric fields are signature enough. Normalized rows are handled
        # by the HHMMSS branch below.
        raw_fields = [field.strip() for field in payload.split(",")]
        if len(raw_fields) == 9 and all(is_float(field) for field in raw_fields):
            return True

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


def parse_datetime_value(value, prefer_month_first=False):
    if value is None:
        return None
    cleaned = str(value).strip().strip('"')
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError:
        pass

    base_formats = [
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S.%f",
        "%Y/%m/%d %H:%M:%S",
    ]
    slash_formats = [
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%d/%m/%Y %H:%M:%S.%f",
        "%d/%m/%Y %H:%M:%S",
    ] if prefer_month_first else [
        "%d/%m/%Y %H:%M:%S.%f",
        "%d/%m/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
    ]
    # SMPS exports use slash dates. Avoid six failed ISO strptime attempts per
    # row while preserving the established day-first/fallback precedence.
    if re.match(r"^\d{1,2}/\d{1,2}/\d{4}\s", cleaned):
        fractional = "." in cleaned
        formats = [fmt for fmt in slash_formats if ("%f" in fmt) == fractional] + base_formats
    elif re.match(r"^\d{4}/\d{1,2}/\d{1,2}\s", cleaned):
        formats = base_formats[-2:] + base_formats[:-2] + slash_formats
    else:
        formats = base_formats + slash_formats
    for fmt in formats:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    return None


def datetime_for_compare(value, prefer_month_first=False):
    parsed = parse_datetime_value(value, prefer_month_first=prefer_month_first)
    if parsed is None:
        return None
    # Instrument files use Pacific local wall time while browser/API callers
    # commonly send explicit UTC offsets. Normalize both to naive UTC before
    # filtering; comparing aware UTC to naive local time shifts ranges by 7/8h.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=LOCAL_TIMEZONE)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def instrument_prefers_month_first(instrument_id):
    # Elena's CSV import uses lubridate order="dmY HMS" for
    # ``DateTime Sample Start``.  Trying month-first first silently turns an
    # ambiguous value such as 11/08/2026 into November 8 instead of August 11.
    # The generic parser still falls back to month-first when day-first is
    # impossible, which keeps older US-formatted files readable.
    return False


def datetime_for_instrument(instrument_id, value):
    return datetime_for_compare(
        value,
        prefer_month_first=instrument_prefers_month_first(instrument_id),
    )


def column_index(columns):
    return {column.strip().lower(): index for index, column in enumerate(columns)}


def first_existing(index, names):
    for name in names:
        if name.lower() in index:
            return index[name.lower()]
    return None


def value_at(fields, index):
    if index is None or index >= len(fields):
        return None
    return fields[index]


def record_timestamp(instrument_id, columns, fields, index=None):
    if index is None:
        index = column_index(columns)
    if instrument_id == "BC-MA200":
        direct = value_at(fields, first_existing(index, ["Date / time local"]))
        if direct:
            return direct
        date_value = value_at(fields, first_existing(index, ["Date local (yyyy/MM/dd)"]))
        time_value = value_at(fields, first_existing(index, ["Time local (hh:mm:ss)"]))
        return f"{date_value} {time_value}" if date_value and time_value else None

    if instrument_id == "CO2-LICOR":
        date_value = value_at(fields, first_existing(index, ["System_Date_(Y-M-D)"]))
        time_value = value_at(fields, first_existing(index, ["System_Time_(h:m:s)"]))
        return f"{date_value} {time_value}" if date_value and time_value else None

    if instrument_id == "NEPH-PM25":
        return value_at(fields, first_existing(index, ["Date_Time"]))

    if instrument_id == "NO2-CAPS":
        return value_at(fields, first_existing(index, ["Timestamp"]))

    if instrument_id == "SMPS":
        return value_at(fields, first_existing(index, ["DateTime Sample Start"]))

    return None


def make_row_key(instrument_id, timestamp_raw, raw_line):
    raw = f"{instrument_id}|{timestamp_raw or ''}|{raw_line}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def datetime_for_record(instrument_id, columns, fields, index=None):
    if index is None:
        index = column_index(columns)
    raw = record_timestamp(instrument_id, columns, fields, index)
    if instrument_id == "BC-MA200":
        # MA200 local timestamps are computed from the device's configured
        # offset, which does not automatically follow daylight saving time.
        offset_text = value_at(fields, index.get("timezone offset (mins)"))
        try:
            offset = timezone(timedelta(minutes=int(offset_text)))
        except (TypeError, ValueError, OverflowError):
            pass  # Legacy exports can omit the device offset.
        else:
            parsed = parse_datetime_value(raw)
            if parsed is not None:
                return (parsed if parsed.tzinfo else parsed.replace(tzinfo=offset)).astimezone(timezone.utc).replace(tzinfo=None)
    return datetime_for_instrument(instrument_id, raw)


def is_valid_instrument(instrument_id):
    return instrument_id in INSTRUMENT_IDS


def count_data_rows(instrument_id, s3_key):
    obj = s3_client.get_object(Bucket=BUCKET, Key=s3_key)
    raw = obj["Body"].read().decode("utf-8", errors="replace")
    return sum(1 for line in raw.splitlines() if is_data_row(instrument_id, line))


def get_silver_rows(instrument_id):
    """Read the consolidated row count from the silver metadata sidecar (cheap)."""
    try:
        body = s3_client.get_object(
            Bucket=BUCKET,
            Key=f"{instrument_id}/silver/{instrument_id}_metadata.txt",
        )["Body"].read().decode("utf-8", errors="replace")
        for line in body.splitlines():
            if line.startswith("# data_rows_unique:"):
                return int(line.split(":", 1)[1].strip())
    except Exception:
        return None
    return None


def get_silver_text(instrument_id, expected_etag=None):
    import partitioned_silver
    if partitioned_silver.enabled():
        raise RuntimeError("Consolidated Silver is rollback-only; use canonical partitions")
    key = f"{instrument_id}/silver/{instrument_id}_data.csv"
    condition = {"IfMatch": expected_etag} if expected_etag else {}
    return s3_client.get_object(Bucket=BUCKET, Key=key, **condition)["Body"].read().decode("utf-8", errors="replace")


def read_review_objects(instrument_id, review_type, *, strict=False):
    items = []
    prefix = f"{instrument_id}/{review_type}/"
    for object_summary in iter_s3_objects(prefix):
        try:
            body = s3_client.get_object(Bucket=BUCKET, Key=object_summary["Key"])["Body"].read()
            item = json.loads(body.decode("utf-8"))
            item["_s3_key"] = object_summary["Key"]
            items.append(item)
        except Exception as exc:
            if strict:
                raise
            print(f"Could not read review object {object_summary['Key']}: {exc}")
    return items


def row_matches_time_range(row_time, start_time, end_time):
    if row_time is None:
        return False
    if start_time is not None and row_time < start_time:
        return False
    if end_time is not None and row_time > end_time:
        return False
    return True


def validate_time_range(start_raw, end_raw, start_time, end_time):
    if start_raw and start_time is None:
        raise ValueError("Invalid start timestamp")
    if end_raw and end_time is None:
        raise ValueError("Invalid end timestamp")
    if start_time is not None and end_time is not None and start_time > end_time:
        raise ValueError("start must be before or equal to end")


def review_item_applies_to_row(item, row):
    if item.get("status", "active") != "active":
        return False

    row_keys = set(item.get("row_keys") or [])
    if item.get("row_key"):
        row_keys.add(item["row_key"])
    if row["row_key"] in row_keys:
        return True

    if item.get("scope") == "time_range":
        start_time = datetime_for_compare(item.get("start_time") or item.get("start"))
        end_time = datetime_for_compare(item.get("end_time") or item.get("end"))
        return row_matches_time_range(row["timestamp_compare"], start_time, end_time)

    return False


def review_status(row_flags, row_corrections):
    return "corrected" if row_corrections else "flagged" if row_flags else "normal"


def iter_silver_lines(source):
    """Read text or a rewindable builder CSV file without loading that file."""
    if isinstance(source, str):
        lines = source.splitlines()
    else:
        source.seek(0)
        lines = ((raw.decode("utf-8") if isinstance(raw, bytes) else raw).rstrip("\r\n") for raw in source)
    for line in lines:
        if line.strip():
            yield line


def parse_silver_records(instrument_id, start_raw=None, end_raw=None, limit=100, cursor=0, order="asc",
                         silver_text=None, review_items=None):
    import partitioned_silver
    if partitioned_silver.enabled() and silver_text is None:
        result = partitioned_silver.observations(sys.modules[__name__], {"queryStringParameters": {
            "instrument": instrument_id, "start": start_raw, "end": end_raw,
            "limit": limit, "cursor": cursor, "order": order}})
        if result['statusCode'] != 200:
            raise ValueError(json.loads(result['body'])['error'])
        value = json.loads(result['body'])
        return value['columns'], value['rows'], value['next_cursor'], value['review_object_count']
    if order not in {"asc", "desc"}:
        raise ValueError("order must be asc or desc")
    text = get_silver_text(instrument_id) if silver_text is None else silver_text
    lines = iter_silver_lines(text)
    header = next(lines, None)
    if header is None:
        return [], [], None, 0

    columns = split_fields(header)
    start_time = datetime_for_compare(start_raw)
    end_time = datetime_for_compare(end_raw)
    validate_time_range(start_raw, end_raw, start_time, end_time)
    rows = []
    limit = min(max(int(limit or 100), 1), 500)
    cursor = max(int(cursor or 0), 0)

    flags, corrections = review_items if review_items is not None else (
        read_review_objects(instrument_id, "flags"), read_review_objects(instrument_id, "corrections"))
    timestamp_index = column_index(columns)
    valid_count = 0
    def candidates():
        nonlocal valid_count
        for source_index, raw_line in enumerate(lines):
            fields = split_fields(raw_line)
            if len(fields) != len(columns):
                continue
            timestamp_raw = record_timestamp(instrument_id, columns, fields, timestamp_index)
            timestamp_compare = datetime_for_record(instrument_id, columns, fields, timestamp_index)
            if not row_matches_time_range(timestamp_compare, start_time, end_time):
                continue
            valid_count += 1
            yield timestamp_compare, source_index, raw_line, fields, timestamp_raw
    # Bronze batches are sorted by source filename, NOT necessarily observation
    # time. Paginate only after chronological sorting, preserving source identity.
    # A one/eight-row request need not allocate and sort every parsed record.
    # Inspect every timestamp, keeping only the requested chronological prefix.
    key = lambda row: (row[0], row[1])
    if cursor + limit <= 5000:
        select = heapq.nlargest if order == "desc" else heapq.nsmallest
        source_rows = select(cursor + limit, candidates(), key=key)
    else:
        source_rows = sorted(candidates(), key=key, reverse=order == "desc")

    for timestamp_compare, source_index, raw_line, fields, timestamp_raw in source_rows[cursor:]:

        rows.append(annotated_silver_record(instrument_id, columns, fields, source_index,
                                            raw_line, timestamp_raw, timestamp_compare, flags, corrections))

        if len(rows) >= limit:
            break

    next_cursor = cursor + len(rows) if cursor + len(rows) < valid_count else None
    return columns, rows, next_cursor, len(flags) + len(corrections)


def annotated_silver_record(instrument, columns, fields, source_index, raw, timestamp, moment, flags, corrections):
    row = {"row_key": make_row_key(instrument, timestamp, raw), "source_index": source_index,
           "timestamp": timestamp, "timestamp_iso": moment.replace(tzinfo=timezone.utc).isoformat(),
           "timestamp_compare": moment, "values": dict(zip(columns, fields)), "raw": raw}
    row["flags"] = [item for item in flags if review_item_applies_to_row(item, row)]
    row["corrections"] = [item for item in corrections if review_item_applies_to_row(item, row)]
    row["status"] = review_status(row["flags"], row["corrections"])
    del row["timestamp_compare"]
    return row


def publish_observation_index(instrument, silver_text, etag):
    observation_index.publish(sys.modules[__name__], instrument, silver_text, etag)


def get_observation_page(event):
    import partitioned_silver
    if partitioned_silver.enabled():
        return partitioned_silver.observations(sys.modules[__name__], event)
    return observation_index.read(sys.modules[__name__], event)


def count_silver_records(instrument_id, start_raw=None, end_raw=None):
    """Count data rows in a time window without the heavier flag/correction join."""
    import partitioned_silver
    if partitioned_silver.enabled():
        result = partitioned_silver.observations(sys.modules[__name__], {'queryStringParameters': {
            'instrument': instrument_id, 'start': start_raw, 'end': end_raw, 'count_only': 'true'}})
        if result['statusCode'] != 200:
            raise ValueError(json.loads(result['body'])['error'])
        return json.loads(result['body'])['count']
    text = get_silver_text(instrument_id)
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return 0
    start_time = datetime_for_compare(start_raw)
    end_time = datetime_for_compare(end_raw)
    validate_time_range(start_raw, end_raw, start_time, end_time)
    columns = split_fields(lines[0])
    timestamp_index = column_index(columns)
    count = 0
    for raw_line in lines[1:]:
        fields = split_fields(raw_line)
        if len(fields) != len(columns):
            continue
        moment = datetime_for_record(instrument_id, columns, fields, timestamp_index)
        if row_matches_time_range(moment, start_time, end_time):
            count += 1
    return count


def get_silver_records(event, silver_text=None, review_items=None):
    params = query_params(event)
    instrument_id = params.get("instrument") or params.get("instrument_id")
    if not is_valid_instrument(instrument_id):
        return response(400, {"error": "Invalid or missing instrument"})

    # The Flag Range dialog previews how many records a window covers before
    # committing, so answer that cheaply without building full row objects.
    if str(params.get("count_only", "")).lower() in ("1", "true", "yes"):
        try:
            count = count_silver_records(instrument_id, params.get("start"), params.get("end"))
        except ValueError as exc:
            return response(400, {"error": str(exc)})
        except s3_client.exceptions.NoSuchKey:
            return response(404, {"error": "Records not found", "instrument_id": instrument_id})
        except Exception as exc:
            print(f"Silver count error: {exc}")
            return response(500, {"error": "Could not count records"})
        return response(200, {"instrument_id": instrument_id, "count": count})

    try:
        columns, rows, next_cursor, review_count = parse_silver_records(
            instrument_id,
            params.get("start"),
            params.get("end"),
            params.get("limit", 100),
            params.get("cursor", 0),
            params.get("order", "asc"),
            silver_text=silver_text,
            review_items=review_items,
        )
    except ValueError as exc:
        return response(400, {"error": str(exc)})
    except s3_client.exceptions.NoSuchKey:
        return response(404, {"error": "Records not found", "instrument_id": instrument_id})
    except Exception as exc:
        print(f"Silver records error: {exc}")
        return response(500, {"error": "Could not read records"})

    return response(200, {
        "instrument_id": instrument_id,
        "columns": columns,
        "rows": rows,
        "next_cursor": next_cursor,
        "review_object_count": review_count,
    })


def get_review_items(event, review_type):
    params = query_params(event)
    instrument_id = params.get("instrument") or params.get("instrument_id")
    if not is_valid_instrument(instrument_id):
        return response(400, {"error": "Invalid or missing instrument"})
    items = read_review_objects(instrument_id, review_type)
    return response(200, {"instrument_id": instrument_id, review_type: items})


def review_snapshot_key(instrument):
    return f"_dashboard_cache/v1/{instrument}/review-latest.json"


def review_row_summary(instrument, row):
    column = GOLD_MEASUREMENTS[instrument][0]
    return {**{key: row[key] for key in ("row_key", "timestamp", "timestamp_iso")},
            "values": {column: row.get("values", {}).get(column)}}


def publish_review_snapshot(instrument, etag, rows):
    snapshot = {"version": SILVER_VIEW_CODE_VERSION, "instrument_id": instrument, "silver_etag": etag,
                "rows": [review_row_summary(instrument, row) for row in rows]}
    s3_client.put_object(Bucket=BUCKET, Key=review_snapshot_key(instrument),
                         Body=json.dumps(snapshot).encode(), ContentType="application/json", CacheControl="no-store")


def read_review_snapshot(instrument, etag):
    try:
        body = s3_client.get_object(Bucket=BUCKET, Key=review_snapshot_key(instrument))["Body"]
        raw = body.read(REVIEW_SNAPSHOT_MAX_BYTES + 1)
        if len(raw) > REVIEW_SNAPSHOT_MAX_BYTES:
            return None
        snapshot = json.loads(raw)
        rows = snapshot["rows"]
        if (snapshot["version"] == SILVER_VIEW_CODE_VERSION and snapshot["instrument_id"] == instrument
                and snapshot["silver_etag"] == etag and isinstance(rows, list)
                and len(rows) <= REVIEW_LATEST_LIMIT
                and all(isinstance(row["row_key"], str) and isinstance(row["timestamp"], str)
                        and datetime_for_compare(row["timestamp_iso"]) is not None for row in rows)):
            return rows
    except Exception:
        pass  # Older deployments and damaged optional snapshots can read Silver directly.
    return None


def get_latest_review_records(event):
    headers = {"Cache-Control": "private, no-store"}
    params = query_params(event)
    instrument = params.get("instrument") or params.get("instrument_id")
    if not is_valid_instrument(instrument):
        return response(400, {"error": "Invalid or missing instrument"}, headers)
    if (set(params) - {"instrument", "instrument_id", "view", "limit", "order"}
            or str(params.get("limit", REVIEW_LATEST_LIMIT)) != str(REVIEW_LATEST_LIMIT)
            or params.get("order", "desc") != "desc"):
        return response(400, {"error": "Record review only supports the latest 50 rows"}, headers)

    import partitioned_silver
    if partitioned_silver.enabled():
        selected = partitioned_silver.observations(sys.modules[__name__], {'queryStringParameters': {
            'instrument': instrument, 'limit': REVIEW_LATEST_LIMIT, 'order': 'desc'}})
        if selected['statusCode'] != 200:
            return selected
        rows = json.loads(selected['body'])['rows']
        return _view_response(response(200, {'instrument_id': instrument, 'rows': [
            {**review_row_summary(instrument, row), 'status': row['status'],
             'excluded_from_export': bool(row['flags'])} for row in rows]}, headers), 'partitioned')
    silver_key = f"{instrument}/silver/{instrument}_data.csv"
    try:
        for attempt in range(2):
            etag = s3_client.head_object(Bucket=BUCKET, Key=silver_key)["ETag"]
            rows = read_review_snapshot(instrument, etag)
            source = "review-snapshot"
            if rows is not None:
                break
            try:
                silver = get_silver_text(instrument, expected_etag=etag)
            except Exception as exc:
                if attempt == 0 and getattr(exc, "response", {}).get("Error", {}).get("Code") == "PreconditionFailed":
                    continue
                raise
            _, parsed, _, _ = parse_silver_records(instrument, limit=REVIEW_LATEST_LIMIT, order="desc",
                                                  silver_text=silver, review_items=([], []))
            rows = [review_row_summary(instrument, row) for row in parsed]
            source = "review-silver"
            try:
                publish_review_snapshot(instrument, etag, rows)
            except Exception as exc:
                print(f"Could not publish record review snapshot for {instrument}: {exc}")
            break
    except Exception as exc:
        if (isinstance(exc, s3_client.exceptions.NoSuchKey)
                or getattr(exc, "response", {}).get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}):
            return response(404, {"error": "Records not found", "instrument_id": instrument}, headers)
        print(f"Could not load Silver records for review for {instrument}: {exc}")
        return response(503, {"error": "Could not load review records. Try refreshing."}, headers)

    # Annotations are deliberately read after Silver selection, including when
    # the small snapshot is reused. A flag never invalidates the Silver rows.
    try:
        flags = read_review_objects(instrument, "flags", strict=True)
        corrections = read_review_objects(instrument, "corrections", strict=True)
        result = []
        for row in rows:
            candidate = {**row, "timestamp_compare": datetime_for_compare(row["timestamp_iso"])}
            flagged = any(review_item_applies_to_row(item, candidate) for item in flags)
            status = review_status(flagged, any(review_item_applies_to_row(item, candidate) for item in corrections))
            result.append({**review_row_summary(instrument, row), "status": status, "excluded_from_export": flagged})
    except Exception as exc:
        print(f"Could not load review annotations for {instrument}: {exc}")
        return response(503, {"error": "Could not load current review flags. Try refreshing."}, headers)
    return _view_response(response(200, {"instrument_id": instrument, "rows": result}, headers), source)


def write_review_item(event, review_type, identity):
    payload = parse_body(event)
    if payload is None:
        return response(400, {"error": "Invalid JSON body"})

    instrument_id = payload.get("instrument_id") or payload.get("instrument")
    if not is_valid_instrument(instrument_id):
        return response(400, {"error": "Invalid or missing instrument_id"})

    now = datetime.now(timezone.utc)
    review_id = f"{review_type[:-1]}_{now.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:10]}"
    item = {
        "id": review_id,
        "type": review_type[:-1],
        "instrument_id": instrument_id,
        "status": payload.get("status", "active"),
        "scope": payload.get("scope", "selected_rows"),
        "reason": payload.get("reason", ""),
        "notes": payload.get("notes", ""),
        "created_at": now.isoformat(),
        "created_by": identity["email"],
        "created_by_subject": identity["subject"],
    }

    for key in [
        "row_key",
        "row_keys",
        "timestamp",
        "start_time",
        "end_time",
        "original_values",
        "corrected_values",
    ]:
        if key in payload:
            item[key] = payload[key]

    if review_type == "flags":
        if not limit_text(item.get("reason"), 500):
            return response(400, {"error": "A flag reason is required"})
        if item["scope"] == "time_range" and (not item.get("start_time") or not item.get("end_time")):
            return response(400, {"error": "Time range flags require start_time and end_time"})
        if item["scope"] != "time_range" and not (item.get("row_key") or item.get("row_keys")):
            return response(400, {"error": "Selected row flags require row_key or row_keys"})

    if review_type == "corrections":
        if not item.get("row_key") or not item.get("corrected_values"):
            return response(400, {"error": "Corrections require row_key and corrected_values"})

    key = (
        f"{instrument_id}/{review_type}"
        f"/year={now.strftime('%Y')}"
        f"/month={now.strftime('%m')}"
        f"/{review_id}.json"
    )
    audit_id = begin_audit_event(
        identity,
        f"CREATE_{review_type[:-1].upper()}",
        review_id,
        {"instrument_id": instrument_id, "scope": item["scope"]},
    )
    if not audit_id:
        return response(503, {"error": "The audit log is unavailable; no change was made"})
    try:
        s3_client.put_object(
            Bucket=BUCKET,
            Key=key,
            Body=json.dumps(item, indent=2).encode("utf-8"),
            ContentType="application/json",
        )
    except Exception as exc:
        finish_audit_event(audit_id, "FAILED", str(exc))
        print(f"Could not write review item: {exc}")
        return response(500, {"error": "Could not save the review annotation"})
    finish_audit_event(audit_id, "SUCCEEDED")
    item["_s3_key"] = key
    item["audit_id"] = audit_id
    return response(201, item)


def begin_audit_event(identity, action, target_id, details=None):
    now = datetime.now(timezone.utc)
    audit_id = str(uuid.uuid4())
    item = {
        "audit_id": {"S": audit_id},
        "audit_scope": {"S": "ADMIN"},
        "created_at": {"S": now.isoformat()},
        "created_at_epoch": {"N": str(int(now.timestamp()))},
        "actor_email": {"S": identity["email"]},
        "actor_subject": {"S": identity["subject"]},
        "action": {"S": action},
        "target_id": {"S": str(target_id)},
        "result": {"S": "PENDING"},
    }
    if details:
        item["details"] = {"S": json.dumps(details, separators=(",", ":"), sort_keys=True)}
    try:
        dynamodb_client.put_item(
            TableName=ADMIN_AUDIT_TABLE,
            Item=item,
            ConditionExpression="attribute_not_exists(audit_id)",
        )
        return audit_id
    except Exception as exc:
        print(f"Could not begin admin audit event: {exc}")
        return None


def finish_audit_event(audit_id, result, error=None):
    now = datetime.now(timezone.utc).isoformat()
    expression = "SET #result = :result, completed_at = :completed_at"
    values = {
        ":result": {"S": result},
        ":completed_at": {"S": now},
    }
    if error:
        expression += ", error_message = :error"
        values[":error"] = {"S": limit_text(error, 500)}
    try:
        dynamodb_client.update_item(
            TableName=ADMIN_AUDIT_TABLE,
            Key={"audit_id": {"S": audit_id}},
            UpdateExpression=expression,
            ExpressionAttributeNames={"#result": "result"},
            ExpressionAttributeValues=values,
        )
        return True
    except Exception as exc:
        print(f"Could not finish admin audit event {audit_id}: {exc}")
        return False


def query_by_status(table_name, status, limit=100):
    params = dict(TableName=table_name, IndexName="status-created-at-index",
        KeyConditionExpression="#status = :status", ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":status": {"S": status}}, ScanIndexForward=False, Limit=limit)
    items = []
    while True:
        result = dynamodb_client.query(**params)
        items.extend(result.get("Items") or [])
        if not result.get("LastEvaluatedKey"):
            return items
        params["ExclusiveStartKey"] = result["LastEvaluatedKey"]


def rate_counter_value(key_id, counter_type, day_bucket):
    result = dynamodb_client.get_item(
        TableName=RATE_LIMITS_TABLE,
        Key={"counter_id": {"S": f"{key_id}:{counter_type}:{day_bucket}"}},
        ConsistentRead=False,
    )
    return ddb_number(result.get("Item"), "request_count", 0) or 0


def get_team_api_users(event, identity):
    try:
        items = query_by_status(API_KEYS_TABLE, "ACTIVE") + query_by_status(API_KEYS_TABLE, "REVOKED")
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        usage_today = datetime.now(timezone.utc).astimezone(api_usage.DAY_TIMEZONE).date()
        keys = []
        users = {}
        for item in sorted(items, key=lambda value: ddb_number(value, "created_at_epoch", 0), reverse=True):
            key_id = ddb_string(item, "key_id", "")
            request_id = ddb_string(item, "request_id", "")
            organization = ""
            if request_id:
                request = dynamodb_client.get_item(
                    TableName=ACCESS_REQUESTS_TABLE,
                    Key={"request_id": {"S": request_id}},
                ).get("Item")
                organization = ddb_string(request, "organization", "")
            email = ddb_string(item, 'email', '')
            user_id = api_usage.subject_id(email, key_id)
            keys.append({
                "key_id": key_id,
                "email": ddb_string(item, "email", ""),
                "organization": organization,
                "status": ddb_string(item, "status", "UNKNOWN"),
                "scopes": ddb_string_list(item, "scopes"),
                "created_at": ddb_string(item, "created_at"),
                "last_used_at": ddb_string(item, "last_used_at"),
                "requests_today": rate_counter_value(key_id, "requests", today),
                "exports_today": rate_counter_value(key_id, "exports", today),
                'user_id': user_id,
                'usage': api_usage.read_usage(dynamodb_client, RATE_LIMITS_TABLE, 'key', key_id, usage_today.isoformat()),
            })
            user = users.setdefault(user_id, {'user_id': user_id, 'email': email, 'organization': organization,
                'active_keys': 0, 'revoked_keys': 0, 'last_used_at': None})
            user['active_keys' if ddb_string(item, 'status') == 'ACTIVE' else 'revoked_keys'] += 1
            stamp = ddb_string(item, 'last_used_at')
            if stamp and (not user['last_used_at'] or stamp > user['last_used_at']):
                user['last_used_at'] = stamp
        for user_id, user in users.items():
            user['usage'] = api_usage.read_usage(dynamodb_client, RATE_LIMITS_TABLE, 'user', user_id, usage_today.isoformat())
            tracked_last = (user['usage']['lifetime'] or {}).get('last_used_at')
            if tracked_last and (not user['last_used_at'] or tracked_last > user['last_used_at']):
                user['last_used_at'] = tracked_last
        params = query_params(event)
        history = None
        if params.get('user_id'):
            user_id = params['user_id']
            if user_id not in users:
                return response(404, {'error': 'API user not found'})
            try:
                days = int(params.get('days', 30))
            except (TypeError, ValueError):
                return response(400, {'error': 'days must be 7, 30, or 90'})
            if days not in {7, 30, 90}:
                return response(400, {'error': 'days must be 7, 30, or 90'})
            lifetime = users[user_id]['usage']['lifetime']
            history = {'user_id': user_id, 'email': users[user_id]['email'],
                'rows': api_usage.read_history(dynamodb_client, RATE_LIMITS_TABLE, user_id, days, usage_today,
                    lifetime.get('tracking_since') if lifetime else None)}
        return response(200, {
            "keys": keys,
            'users': list(users.values()), 'history': history,
            'usage_day': usage_today.isoformat(), 'usage_timezone': str(api_usage.DAY_TIMEZONE), 'quota_timezone': 'UTC',
            'usage_definition': 'Authenticated requests admitted by quota, including errors. Exports count CSV links prepared, not completed downloads. Totals cover recorded usage only; older expired quota counters cannot reconstruct lifetime history.',
            "limits": {
                "requests_per_minute": PER_MINUTE_LIMIT,
                "requests_per_day": PER_DAY_LIMIT,
                "exports_per_day": EXPORTS_PER_DAY_LIMIT,
            },
            "viewer": {"email": identity["email"], "roles": sorted(identity["roles"])},
        })
    except Exception as exc:
        print(f"Could not list API users: {exc}")
        return response(500, {"error": "Could not load API users"})


def revoke_team_api_key(event, identity):
    payload = parse_body(event)
    if payload is None:
        return response(400, {"error": "Invalid JSON body"})
    key_id = str(payload.get("key_id") or "").strip().lower()
    reason = limit_text(payload.get("reason"), 500)
    if not re.fullmatch(r"[a-f0-9]{16}", key_id) or not reason:
        return response(400, {"error": "A valid key ID and revocation reason are required"})
    try:
        key_item = dynamodb_client.get_item(
            TableName=API_KEYS_TABLE,
            Key={"key_id": {"S": key_id}},
            ConsistentRead=True,
        ).get("Item")
        if not key_item:
            return response(404, {"error": "API key not found"})
        if ddb_string(key_item, "status") != "ACTIVE":
            return response(409, {"error": "API key is not active"})
        audit_id = begin_audit_event(identity, "REVOKE_API_KEY", key_id, {"reason": reason})
        if not audit_id:
            return response(503, {"error": "The audit log is unavailable; no change was made"})
        now = datetime.now(timezone.utc).isoformat()
        dynamodb_client.update_item(
            TableName=API_KEYS_TABLE,
            Key={"key_id": {"S": key_id}},
            UpdateExpression=(
                "SET #status = :revoked, revoked_at = :now, "
                "revocation_reason = :reason, revoked_by = :actor"
            ),
            ConditionExpression="#status = :active",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":active": {"S": "ACTIVE"},
                ":revoked": {"S": "REVOKED"},
                ":now": {"S": now},
                ":reason": {"S": reason},
                ":actor": {"S": identity["email"]},
            },
        )
        request_id = ddb_string(key_item, "request_id")
        if request_id:
            dynamodb_client.update_item(
                TableName=ACCESS_REQUESTS_TABLE,
                Key={"request_id": {"S": request_id}},
                UpdateExpression="SET #status = :revoked, revoked_at = :now",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":revoked": {"S": "REVOKED"}, ":now": {"S": now}},
            )
        finish_audit_event(audit_id, "SUCCEEDED")
        return response(200, {"message": "API key revoked", "key_id": key_id, "audit_id": audit_id})
    except Exception as exc:
        if "audit_id" in locals() and audit_id:
            finish_audit_event(audit_id, "FAILED", str(exc))
        print(f"Could not revoke API key: {exc}")
        return response(500, {"error": "Could not revoke API key"})


def get_admin_audit(event, identity):
    try:
        result = dynamodb_client.query(
            TableName=ADMIN_AUDIT_TABLE,
            IndexName="scope-created-at-index",
            KeyConditionExpression="audit_scope = :scope",
            ExpressionAttributeValues={":scope": {"S": "ADMIN"}},
            ScanIndexForward=False,
            Limit=100,
        )
        events = []
        for item in result.get("Items") or []:
            events.append({
                "audit_id": ddb_string(item, "audit_id"),
                "created_at": ddb_string(item, "created_at"),
                "completed_at": ddb_string(item, "completed_at"),
                "actor_email": ddb_string(item, "actor_email"),
                "action": ddb_string(item, "action"),
                "target_id": ddb_string(item, "target_id"),
                "result": ddb_string(item, "result"),
            })
        return response(200, {
            "events": events,
            "viewer": {"email": identity["email"], "roles": sorted(identity["roles"])},
        })
    except Exception as exc:
        print(f"Could not read admin audit log: {exc}")
        return response(500, {"error": "Could not load the audit log"})


SERIES_DEFAULT_MEASUREMENT = {
    "SMPS": "Total Concentration",
    "NEPH-PM25": "PM2.5",
    "CO2-LICOR": "CO2",
    "NO2-CAPS": "NO2",
    "BC-MA200": "BC",
}

# Bound Gold to the primary measurements and the SMPS size metrics already
# exposed by the dashboard. Other research measurements remain queryable.
SMPS_BELOW_20_NM = 'Particle number below 20 nm (#/cm³)'
SMPS_CHANNEL_LOG_WIDTH = 1 / 64

GOLD_MEASUREMENTS = {'BC-MA200': ('Datum ID',
              'Session ID',
              'Data format version',
              'Firmware version',
              'App version',
              'Timezone offset (mins)',
              'GPS lat (ddmm.mmmmm)',
              'GPS long (dddmm.mmmmm)',
              'GPS speed (km/h)',
              'GPS sat count',
              'Timebase (s)',
              'Battery remaining (%)',
              'Accel X',
              'Accel Y',
              'Accel Z',
              'Tape position',
              'Sample RH (%)',
              'Sample dewpoint (C)',
              'UV Sen1',
              'UV Sen2',
              'UV Ref',
              'UV ATN1',
              'UV ATN2',
              'UV K',
              'Blue Sen1',
              'Blue Sen2',
              'Blue Ref',
              'Blue ATN1',
              'Blue ATN2',
              'Blue K',
              'Green Sen1',
              'Green Sen2',
              'Green Ref',
              'Green ATN1',
              'Green ATN2',
              'Green K',
              'Red Sen1',
              'Red Sen2',
              'Red Ref',
              'Red ATN1',
              'Red ATN2',
              'Red K',
              'IR Sen1',
              'IR Sen2',
              'IR Ref',
              'IR ATN1',
              'IR ATN2',
              'IR K',
              'UV BC1',
              'UV BC2',
              'UV BCc',
              'Blue BC1',
              'Blue BC2',
              'Blue BCc',
              'Green BC1',
              'Green BC2',
              'Green BCc',
              'Red BC1',
              'Red BC2',
              'Red BCc',
              'IR BC1',
              'IR BC2',
              'IR BCc',
              'UV BC1 smoothed  (ng/m^3)',
              'UV BCc smoothed  (ng/m^3)',
              'Blue BC1 smoothed  (ng/m^3)',
              'Blue BCc smoothed  (ng/m^3)',
              'IR BC1 smoothed  (ng/m^3)',
              'IR BCc smoothed  (ng/m^3)',
              'Cref',
              'AAE biomass',
              'AAE fossil fuel',
              'Biomass BCc  (ng/m^3)',
              'Fossil fuel BCc  (ng/m^3)',
              'AAE',
              'BB (%)',
              'Delta-C  (ng/m^3)',
              'Pump drive',
              'WiFi RSSI'),
 'CO2-LICOR': ('CO2_(umol_mol-1)',
               'H2O_(mmol_mol-1)',
               'H2O_(C)',
               'CO2_Absorption',
               'H2O_Absorption',
               'Raw_CO2',
               'Raw_CO2_Reference',
               'Raw_H2O',
               'Raw_H2O_Reference'),
 'NEPH-PM25': ('BScat (10^-4 m^-1)', 'PM2.5 (µg/m³)'),
 'NO2-CAPS': ('Concentration', 'Loss', 'Signal', 'Span', 'LastBaseline'),
 'SMPS': ('Median (nm)',
          'Mean (nm)',
          'Geo. Mean (nm)',
          'Mode (nm)',
          'Geo. Std. Dev',
          'Total Concentration (#/cm³)',
          SMPS_BELOW_20_NM)}
GOLD_MAX_BODY_BYTES = 8 * 1024 * 1024


def numeric_columns(columns, data_lines):
    # Sparse columns from rollover/schema unions may be empty in the first 25
    # records. A finite reading anywhere makes the measurement available.
    present = [False] * len(columns)
    remaining = set(range(len(columns)))
    for raw_line in data_lines:
        fields = split_fields(raw_line)
        if len(fields) != len(columns):
            continue
        for index in tuple(remaining):
            if is_float(fields[index]):
                present[index] = True
                remaining.remove(index)
        if not remaining:
            break
    return [columns[index] for index in range(len(columns)) if present[index]]


# Instrument-setting and diagnostic columns are numeric but not science
# measurements, and the SMPS export carries ~100 particle-size bins whose headers
# are bare diameters. Both only clutter the chart's measurement picker, so filter
# them out and leave the meaningful quantities (concentrations, sizes, coefficients).
MEASUREMENT_BLOCKLIST = (
    "flow", "voltage", "temp", "pressure", "humidity", "viscosity", "free path",
    "dma", "ramping", "transit", "adjustment", "dilution", "density", "sheath",
    "impactor", "size", "scan", "polarity", "direction", "neutralizer",
    "classifier", "detector", "communication", "status", "state", "reserved", "d50",
    "inlet", "counting", "channel", "retrace", "pc_minus", "raw ", "hhmmss",
)


def is_measurement_column(name):
    """True for real measurements; False for size-bin diameters and diagnostics."""
    if is_float(name):  # a bare-number header is a particle-size bin, not a measurement
        return False
    lowered = name.lower()
    return not any(term in lowered for term in MEASUREMENT_BLOCKLIST)


def smps_below_20_channels(columns):
    """Map 64-channel/decade SMPS bin centers to log-widths below 20 nm."""
    width = SMPS_CHANNEL_LOG_WIDTH
    cutoff = math.log10(20)
    centers = sorted((math.log10(float(name)), i) for i, name in enumerate(columns)
                     if is_float(name) and float(name) > 0)
    channels = [(center, i) for center, i in centers if center - width / 2 < cutoff]
    if (not channels or channels[-1][0] + width / 2 < cutoff
            or any(not math.isclose(right - left, width, abs_tol=0.001)
                   for (left, _), (right, _) in zip(channels, channels[1:]))):
        return []
    # The export reports dN/dlog10(Dp). Assume constant density within the
    # channel containing the cutoff, and integrate only its overlap.
    return [(i, min(width, cutoff - center + width / 2)) for center, i in channels]


def series_measurement_options(instrument, columns, numeric):
    options = [column for column in numeric if is_measurement_column(column)]
    if instrument == 'SMPS' and smps_below_20_channels(columns):
        options.append(SMPS_BELOW_20_NM)
    return options


def pick_default_measurement(instrument_id, options):
    if instrument_id == "BC-MA200" and "IR BCc" in options:
        return "IR BCc"
    hint = SERIES_DEFAULT_MEASUREMENT.get(instrument_id, "")
    if hint:
        for column in options:
            if hint.lower() in column.lower():
                return column
    return options[0] if options else None


def get_series(event, silver_text=None, materialized=None, quarter_hour=None, numeric_override=None):
    """Bucketed mean of one measurement over time, computed on demand from silver."""
    params = query_params(event)
    instrument_id = params.get("instrument") or params.get("instrument_id")
    if not is_valid_instrument(instrument_id):
        return response(400, {"error": "Invalid or missing instrument"})

    try:
        text = get_silver_text(instrument_id) if silver_text is None else silver_text
    except s3_client.exceptions.NoSuchKey:
        return response(404, {"error": "Silver data not found", "instrument_id": instrument_id})
    except Exception as exc:
        print(f"Series error: {exc}")
        return response(500, {"error": "Could not read silver data"})

    if isinstance(text, str):
        lines = [line for line in text.splitlines() if line.strip()]
        header = lines[0] if len(lines) >= 2 else None
        data_lines = lines[1:]
    else:
        lines = iter_silver_lines(text)
        header = next(lines, None)
        if next(lines, None) is None:
            header = None
        data_lines = iter_silver_lines(text)
        next(data_lines, None)
    if header is None:
        return response(200, {"instrument_id": instrument_id, "measurement": None, "measurements": [], "series": []})

    columns = split_fields(header)
    timestamp_index = column_index(columns)
    numeric = numeric_columns(columns, data_lines) if numeric_override is None else numeric_override
    if not isinstance(text, str):
        data_lines = iter_silver_lines(text)
        next(data_lines, None)
    # The picker shows only meaningful measurements, but any numeric column can
    # still be requested directly by name via ?measurement=.
    options = series_measurement_options(instrument_id, columns, numeric)
    measurement = params.get("measurement")
    if measurement and ((measurement not in numeric and measurement not in options)
                        or "hhmmss" in measurement.lower()):
        return response(400, {"error": "Unknown, non-numeric, or time-only measurement"})
    if not measurement:
        measurement = pick_default_measurement(instrument_id, options)
    if measurement is None:
        return response(200, {"instrument_id": instrument_id, "measurement": None, "measurements": options, "series": []})

    start_time = datetime_for_compare(params.get("start"))
    end_time = datetime_for_compare(params.get("end"))
    try:
        validate_time_range(params.get("start"), params.get("end"), start_time, end_time)
    except ValueError as exc:
        return response(400, {"error": str(exc)})
    try:
        bucket_minutes = int(params.get("bucket_minutes", 60))
    except (TypeError, ValueError):
        return response(400, {"error": "bucket_minutes must be one of 1, 5, 15, or 60"})
    if bucket_minutes not in {1, 5, 15, 60}:
        return response(400, {"error": "bucket_minutes must be one of 1, 5, 15, or 60"})

    measurements = [measurement]
    if materialized is not None:
        measurements.extend(name for name in GOLD_MEASUREMENTS[instrument_id]
                            if (name in columns or name == SMPS_BELOW_20_NM and name in options)
                            and name != measurement)
    indices = {name: columns.index(name) for name in measurements if name != SMPS_BELOW_20_NM}
    sub20_channels = smps_below_20_channels(columns) if SMPS_BELOW_20_NM in measurements else []
    buckets = {name: {} for name in measurements}
    bounds = {name: {} for name in measurements}
    quarter_buckets = {name: {} for name in measurements} if quarter_hour is not None else None
    quarter_bounds = {name: {} for name in measurements} if quarter_hour is not None else None
    skipped_schema_mismatch = 0
    skipped_invalid = dict.fromkeys(measurements, 0)
    skipped_timestamp = dict.fromkeys(measurements, 0)
    expected_fields = len(columns)
    source_rows = 0
    for raw_line in data_lines:
        source_rows += 1
        fields = split_fields(raw_line)
        if len(fields) != expected_fields:
            skipped_schema_mismatch += 1
            continue
        values = {}
        for name, index in indices.items():
            if is_float(fields[index]):
                values[name] = float(fields[index])
            else:
                skipped_invalid[name] += 1
        if sub20_channels:
            if all(is_float(fields[index]) for index, _ in sub20_channels):
                values[SMPS_BELOW_20_NM] = math.fsum(float(fields[index]) * width
                                                   for index, width in sub20_channels)
            else:
                skipped_invalid[SMPS_BELOW_20_NM] += 1
        if not values:
            continue
        moment = datetime_for_record(instrument_id, columns, fields, timestamp_index)
        if moment is None:
            for name in values:
                skipped_timestamp[name] += 1
            continue
        if not row_matches_time_range(moment, start_time, end_time):
            continue
        bucket_minute = (moment.minute // bucket_minutes) * bucket_minutes
        bucket = moment.replace(
            minute=bucket_minute,
            second=0,
            microsecond=0,
            tzinfo=timezone.utc,
        ).isoformat().replace("+00:00", "Z")
        if quarter_hour is not None:
            quarter_bucket = moment.replace(minute=moment.minute // 15 * 15, second=0, microsecond=0,
                                            tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        for name, value in values.items():
            buckets[name].setdefault(bucket, []).append(value)
            if materialized is not None:
                first, last = bounds[name].get(bucket, (moment, moment))
                bounds[name][bucket] = (min(first, moment), max(last, moment))
            if quarter_hour is not None:
                quarter_buckets[name].setdefault(quarter_bucket, []).append(value)
                first, last = quarter_bounds[name].get(quarter_bucket, (moment, moment))
                quarter_bounds[name][quarter_bucket] = (min(first, moment), max(last, moment))

    # Explicit sample mean; no fabricated zeroes or interpolation for empty
    # buckets. Scale before fsum to avoid overflow of otherwise finite means.
    def series_result(name, width, grouped):
        series = [{"t": hour, "v": round(math.fsum(value / len(values) for value in values), 3), "n": len(values)}
                  for hour, values in sorted(grouped.items())]
        return {
            "instrument_id": instrument_id,
            "measurement": name,
            "measurements": options,
            "bucket_minutes": width,
            "aggregation": "sample_mean",
            "series": series,
            "source_rows": source_rows,
            "plotted_rows": sum(point["n"] for point in series),
            "skipped_schema_mismatch": skipped_schema_mismatch,
            "skipped_invalid_measurement": skipped_invalid[name],
            "skipped_no_timestamp": skipped_timestamp[name],
        }

    results = {name: series_result(name, bucket_minutes, buckets[name]) for name in measurements}
    for target, width, target_bounds, grouped in (
        (materialized, bucket_minutes, bounds, buckets), (quarter_hour, 15, quarter_bounds, quarter_buckets)
    ):
        if target is not None:
            for name in measurements:
                if name in GOLD_MEASUREMENTS[instrument_id]:
                    target[name] = {
                        "payload": results[name] if target is materialized else series_result(name, width, grouped[name]),
                        "bounds": {hour: [first.isoformat(), last.isoformat()]
                                   for hour, (first, last) in target_bounds[name].items()},
                    }
    return response(200, results[measurement])


def hourly_gold_key(instrument):
    return f"_gold/v1/{instrument}/hourly.json.gz"


def quarter_hour_gold_key(instrument):
    return f"_gold/v1/{instrument}/quarter-hour.json.gz"


def get_series_gold(instrument, etag, params):
    """Use Gold when the date range doesn't cut through a bucket's samples."""
    requested = params.get("measurement")
    if requested and requested not in GOLD_MEASUREMENTS[instrument]:
        return None
    try:
        width = int(params.get("bucket_minutes", 60))
        if width not in {15, 60}:
            return None
        start = datetime_for_compare(params.get("start"))
        end = datetime_for_compare(params.get("end"))
        validate_time_range(params.get("start"), params.get("end"), start, end)
        key = quarter_hour_gold_key(instrument) if width == 15 else hourly_gold_key(instrument)
        body = s3_client.get_object(Bucket=BUCKET, Key=key)["Body"]
        try:
            blob = body.read(GOLD_MAX_BODY_BYTES + 1)
        finally:
            body.close()
        if len(blob) > GOLD_MAX_BODY_BYTES:
            return None
        with gzip.GzipFile(fileobj=io.BytesIO(blob)) as bundle:
            raw = bundle.read(GOLD_MAX_BODY_BYTES + 1)
        if len(raw) > GOLD_MAX_BODY_BYTES:
            return None
        view = json.loads(raw)
        if (view["version"] != SILVER_VIEW_CODE_VERSION or view["silver_etag"] != etag
                or view["instrument_id"] != instrument):
            return None
        measurement = requested or view["default"]
        metric = view["metrics"][measurement]
        payload = metric["payload"]
        if (payload["instrument_id"] != instrument or payload["measurement"] != measurement
                or payload["bucket_minutes"] != width or payload["aggregation"] != "sample_mean"):
            return None
        if start is None and end is None:
            return response(200, payload)
        series = []
        for point in payload["series"]:
            first, last = (datetime.fromisoformat(stamp) for stamp in metric["bounds"][point["t"]])
            if (start is not None and last < start) or (end is not None and first > end):
                continue
            if (start is not None and first < start) or (end is not None and last > end):
                return None
            series.append(point)
        return response(200, {**payload, "series": series, "plotted_rows": sum(p["n"] for p in series)})
    except Exception:
        # An absent or unusable Gold view leaves the exact Silver query available.
        return None


def get_cached_silver_view(event, kind):
    import partitioned_silver
    if partitioned_silver.enabled():
        return (partitioned_silver.series if kind == "series" else partitioned_silver.observations)(sys.modules[__name__], event)
    """Reuse small results only while their source and review versions match.

    Authorization/rate limiting stays in the route handler before this call.
    S3 HEAD on every request prevents a warm cache hiding a new Silver rebuild.
    A conditional GET prevents associating a result with a different version.
    """
    handler = get_series if kind == "series" else get_silver_records
    params = query_params(event)
    instrument = params.get("instrument") or params.get("instrument_id")
    if not is_valid_instrument(instrument):
        return handler(event)
    missing_at = _missing_silver_cache.get(instrument)
    if missing_at is not None and 0 <= time.time() - missing_at < MISSING_SILVER_TTL_SECONDS:
        return _view_response(response(404, {"error": "Silver data not found", "instrument_id": instrument}), "missing-cached")
    if kind == "records":
        try:
            limit = int(params.get("limit", EXPLORER_PAGE_SIZE))
            recent = (params.get("order") == "desc" and int(params.get("cursor", 0)) == 0
                      and (1 <= limit <= 8 or limit == EXPLORER_PAGE_SIZE)
                      and not any(params.get(k) for k in ("start", "end", "count_only")))
        except (TypeError, ValueError):
            recent = False
        if not recent:
            return handler(event)
    # Fixed object names bound shared writes. Normalize an explicit cursor=0
    # so the explorer and the scheduled builder address the same first page.
    slot = None
    if kind == "records" and set(params) <= {"instrument", "instrument_id", "order", "limit", "cursor"}:
        if limit in {1, 8, EXPLORER_PAGE_SIZE}:
            slot = f"recent-{limit}"
            params = {"instrument": instrument, "order": "desc", "limit": str(limit)}
    elif kind == "series" and set(params) <= {"instrument", "instrument_id"}:
        slot = "series-default"
    max_shared_bytes = EXPLORER_CACHE_MAX_BYTES if slot == f"recent-{EXPLORER_PAGE_SIZE}" else SILVER_VIEW_CACHE_MAX_BODY_BYTES
    shared_key = f"_dashboard_cache/v1/{instrument}/{slot}.json" if slot else None
    try:
        etag = s3_client.head_object(Bucket=BUCKET, Key=f"{instrument}/silver/{instrument}_data.csv")["ETag"]
        _missing_silver_cache.pop(instrument, None)
        reviews = None
        review_version = ""
        if kind == "records":
            reviews = (read_review_objects(instrument, "flags"), read_review_objects(instrument, "corrections"))
            review_version = hashlib.sha256(json.dumps(reviews, sort_keys=True).encode()).hexdigest()
        key = (SILVER_VIEW_CODE_VERSION, kind, instrument, etag, review_version, json.dumps(params, sort_keys=True))
        if key in _silver_view_cache:
            _silver_view_cache.move_to_end(key)
            return _view_response(_silver_view_cache[key], "memory")
        if kind == "series":
            gold = get_series_gold(instrument, etag, params)
            if gold is not None:
                if len(gold["body"].encode()) <= SILVER_VIEW_CACHE_MAX_BODY_BYTES:
                    _remember_silver_view(key, gold)
                return _view_response(gold, "gold")
        if shared_key:
            try:
                cache_text = s3_client.get_object(Bucket=BUCKET, Key=shared_key)["Body"].read(2 * max_shared_bytes + 8192)
                saved = json.loads(cache_text)
                cached = saved.get("result", {})
                if saved.get("key") == list(key) and cached.get("statusCode") == 200:
                    payload = json.loads(cached["body"])
                    if payload.get("instrument_id") == instrument:
                        if len(cached["body"].encode()) <= SILVER_VIEW_CACHE_MAX_BODY_BYTES:
                            _remember_silver_view(key, cached)
                        return _view_response(cached, "shared")
            except Exception:
                pass  # An absent/invalid optional cache falls back to Silver.
        text = get_silver_text(instrument, expected_etag=etag)
    except Exception as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            _missing_silver_cache[instrument] = time.time()
            return _view_response(response(404, {"error": "Silver data not found", "instrument_id": instrument}), "missing-source")
        # A missing source, failed HEAD/review read or concurrent rebuild must
        # never serve an older cached value as a successful fresh response.
        print(f"Silver view cache bypass for {instrument}: {exc}")
        return handler(event)
    kwargs = {"silver_text": text}
    if kind == "records":
        kwargs["review_items"] = reviews
    result = handler(event, **kwargs)
    if result["statusCode"] == 200:
        size = len(result["body"].encode())
        if size <= SILVER_VIEW_CACHE_MAX_BODY_BYTES:
            _remember_silver_view(key, result)
        if shared_key and size <= max_shared_bytes:
            try:
                s3_client.put_object(Bucket=BUCKET, Key=shared_key,
                    Body=json.dumps({"key": key, "result": result}).encode(),
                    ContentType="application/json", CacheControl="no-store")
            except Exception as exc:
                print(f"Optional Silver view cache write failed for {instrument}: {exc}")
    return _view_response(result, "computed")


def _view_response(result, cache_status):
    return {**result, "headers": {**result.get("headers", {}), "X-Data-Cache": cache_status}}


def _remember_silver_view(key, result):
    _silver_view_cache[key] = result
    _silver_view_cache.move_to_end(key)
    while len(_silver_view_cache) > SILVER_VIEW_CACHE_ENTRIES:
        _silver_view_cache.popitem(last=False)


def publish_dashboard_views(instrument, silver_text, etag, *, publish_index=True):
    """Prepare the exact API responses in the builder, using the same readers.

    Review fingerprints and source/code versions retain normal invalidation.
    No alternate aggregation implementation or rounding is introduced here.
    """
    reviews = (read_review_objects(instrument, "flags"), read_review_objects(instrument, "corrections"))
    version = hashlib.sha256(json.dumps(reviews, sort_keys=True).encode()).hexdigest()
    params = {"instrument": instrument, "order": "desc", "limit": str(EXPLORER_PAGE_SIZE)}
    recent = get_silver_records({"queryStringParameters": params}, silver_text=silver_text, review_items=reviews)
    views = []
    if recent["statusCode"] == 200:
        payload = json.loads(recent["body"])
        rows = payload["rows"]
        for limit in (EXPLORER_PAGE_SIZE, 8, 1):
            subset = {**payload, "rows": rows[:limit],
                      "next_cursor": limit if len(rows) > limit else payload["next_cursor"]}
            views.append(("records", {**params, "limit": str(limit)}, f"recent-{limit}", version, response(200, subset)))
    params = {"instrument": instrument}
    metrics, detail = {}, {}
    default = get_series({"queryStringParameters": params}, silver_text=silver_text, materialized=metrics, quarter_hour=detail)
    views.append(("series", params, "series-default", "", default))
    published = 0
    for kind, params, slot, review_version, result in views:
        limit = EXPLORER_CACHE_MAX_BYTES if slot == f"recent-{EXPLORER_PAGE_SIZE}" else SILVER_VIEW_CACHE_MAX_BODY_BYTES
        if result["statusCode"] != 200 or len(result["body"].encode()) > limit:
            continue
        key = (SILVER_VIEW_CODE_VERSION, kind, instrument, etag, review_version, json.dumps(params, sort_keys=True))
        s3_client.put_object(Bucket=BUCKET, Key=f"_dashboard_cache/v1/{instrument}/{slot}.json",
            Body=json.dumps({"key": key, "result": result}).encode(), ContentType="application/json", CacheControl="no-store")
        published += 1
    publish_hourly_gold(instrument, etag, json.loads(default["body"]).get("measurement"), metrics)
    publish_series_gold(quarter_hour_gold_key(instrument), instrument, etag,
                        json.loads(default["body"]).get("measurement"), detail)
    if recent["statusCode"] == 200:
        publish_review_snapshot(instrument, etag, rows[:REVIEW_LATEST_LIMIT])
    if publish_index:
        publish_observation_index(instrument, silver_text, etag)
    return published


def publish_hourly_gold(instrument, etag, default_measurement, metrics):
    publish_series_gold(hourly_gold_key(instrument), instrument, etag, default_measurement, metrics)


def publish_series_gold(key, instrument, etag, default_measurement, metrics):
    raw = json.dumps({"version": SILVER_VIEW_CODE_VERSION, "instrument_id": instrument,
                      "silver_etag": etag, "default": default_measurement, "metrics": metrics},
                     separators=(",", ":")).encode()
    if len(raw) > GOLD_MAX_BODY_BYTES:
        raise ValueError(f"Gold series exceeds the size limit for {instrument}")
    s3_client.put_object(Bucket=BUCKET, Key=key,
                         Body=gzip.compress(raw, mtime=0), ContentType="application/gzip")


def get_observations_export(event):
    import partitioned_silver
    if partitioned_silver.enabled():
        return partitioned_silver.export_csv(sys.modules[__name__], event)
    """Build a bounded, filtered Silver CSV and return a short-lived S3 URL."""
    params = query_params(event)
    instrument_id = params.get("instrument") or params.get("instrument_id")
    if not is_valid_instrument(instrument_id):
        return response(400, {"error": "Invalid or missing instrument"})

    try:
        text = get_silver_text(instrument_id)
    except s3_client.exceptions.NoSuchKey:
        return response(404, {"error": "Silver data not found", "instrument_id": instrument_id})
    except Exception as exc:
        print(f"Export read error: {exc}")
        return response(500, {"error": "Could not read Silver data"})

    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return response(404, {"error": "Silver data has no observations", "instrument_id": instrument_id})

    columns = split_fields(lines[0])
    timestamp_index = column_index(columns)
    expected_fields = len(columns)
    start_raw = params.get("start")
    end_raw = params.get("end")
    start_time = datetime_for_compare(start_raw)
    end_time = datetime_for_compare(end_raw)
    if start_raw and start_time is None:
        return response(400, {"error": "Invalid start timestamp; use ISO 8601"})
    if end_raw and end_time is None:
        return response(400, {"error": "Invalid end timestamp; use ISO 8601"})

    latest_time = None
    if end_time is None:
        for raw_line in lines[1:]:
            fields = split_fields(raw_line)
            if len(fields) != expected_fields:
                continue
            moment = datetime_for_record(instrument_id, columns, fields, timestamp_index)
            if moment is not None and (latest_time is None or moment > latest_time):
                latest_time = moment
        if latest_time is None:
            return response(422, {"error": "Silver data has no usable timestamps"})
        end_time = latest_time if start_time is None else min(
            latest_time,
            start_time + timedelta(days=EXPORT_DEFAULT_DAYS),
        )
    if start_time is None:
        start_time = end_time - timedelta(days=EXPORT_DEFAULT_DAYS)
    if start_time > end_time:
        return response(400, {"error": "start must be before or equal to end"})
    if end_time - start_time > timedelta(days=EXPORT_MAX_DAYS):
        return response(400, {
            "error": f"Export window cannot exceed {EXPORT_MAX_DAYS} days",
            "max_days": EXPORT_MAX_DAYS,
        })

    try:
        exclusions = export_flag_exclusions(instrument_id)
    except Exception as exc:
        print(f"Could not verify export flags for {instrument_id}: {exc}")
        return response(503, {"error": "Could not verify review flags for this export. Please try again."})
    excluded_keys, excluded_ranges = exclusions
    export_lines = [lines[0]]
    skipped_schema_mismatch = 0
    skipped_no_timestamp = 0
    excluded_flagged = 0
    for raw_line in lines[1:]:
        fields = split_fields(raw_line)
        if len(fields) != expected_fields:
            skipped_schema_mismatch += 1
            continue
        moment = datetime_for_record(instrument_id, columns, fields, timestamp_index)
        if moment is None:
            skipped_no_timestamp += 1
            continue
        if row_matches_time_range(moment, start_time, end_time):
            if (any(start <= moment <= end for start, end in excluded_ranges)
                    or excluded_keys and make_row_key(
                        instrument_id, record_timestamp(instrument_id, columns, fields, timestamp_index), raw_line
                    ) in excluded_keys):
                excluded_flagged += 1
                continue
            export_lines.append(raw_line)
            if len(export_lines) - 1 > EXPORT_MAX_ROWS:
                return response(413, {
                    "error": (
                        f"Export exceeds the {EXPORT_MAX_ROWS:,}-row limit; "
                        "request a narrower date range"
                    ),
                    "max_rows": EXPORT_MAX_ROWS,
                    "max_days": EXPORT_MAX_DAYS,
                })

    start_label = start_time.strftime("%Y%m%d")
    end_label = end_time.strftime("%Y%m%d")
    filename = f"{instrument_id}_observations_{start_label}_{end_label}.csv"
    export_body = ("\n".join(export_lines) + "\n").encode("utf-8")
    export_id = str(uuid.uuid4())
    key = f"{instrument_id}/exports/{export_id}.csv"
    try:
        current_exclusions = export_flag_exclusions(instrument_id)
    except Exception as exc:
        print(f"Could not recheck export flags for {instrument_id}: {exc}")
        return response(503, {"error": "Could not verify review flags for this export. Please try again."})
    if exclusions != current_exclusions:
        return response(409, {"error": "Review flags changed while preparing this export. Please try again."})
    try:
        s3_client.put_object(
            Bucket=BUCKET,
            Key=key,
            Body=export_body,
            ContentType="text/csv; charset=utf-8",
            ContentDisposition=f'attachment; filename="{filename}"',
            Tagging="generated-export=true",
            Metadata={
                "instrument-id": instrument_id,
                "start": start_time.isoformat(),
                "end": end_time.isoformat(),
                "rows": str(len(export_lines) - 1),
            },
        )
        url = s3_client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": BUCKET,
                "Key": key,
                "ResponseContentDisposition": f'attachment; filename="{filename}"',
                "ResponseContentType": "text/csv",
            },
            ExpiresIn=EXPORT_URL_TTL_SECONDS,
        )
    except Exception as exc:
        print(f"Export write error: {exc}")
        return response(500, {"error": "Could not prepare the filtered export"})

    return response(200, {
        "instrument_id": instrument_id,
        "filename": filename,
        "bytes": len(export_body),
        "columns": len(columns),
        "rows": len(export_lines) - 1,
        "start": start_time.isoformat(),
        "end": end_time.isoformat(),
        "default_days": EXPORT_DEFAULT_DAYS,
        "max_days": EXPORT_MAX_DAYS,
        "max_rows": EXPORT_MAX_ROWS,
        "skipped_schema_mismatch": skipped_schema_mismatch,
        "skipped_no_timestamp": skipped_no_timestamp,
        "excluded_flagged": excluded_flagged,
        "expires_in_seconds": EXPORT_URL_TTL_SECONDS,
        "url": url,
    })


def export_flag_exclusions(instrument_id):
    keys = set()
    ranges = set()
    for flag in read_review_objects(instrument_id, "flags", strict=True):
        if flag.get("status", "active") != "active":
            continue
        row_keys = flag.get("row_keys") or []
        row_key = flag.get("row_key")
        if (not isinstance(row_keys, list) or any(not isinstance(key, str) for key in row_keys)
                or row_key is not None and not isinstance(row_key, str)):
            raise ValueError("Review flag has invalid row keys")
        keys.update(row_keys)
        if row_key:
            keys.add(row_key)
        if flag.get("scope") == "time_range":
            start = datetime_for_compare(flag.get("start_time") or flag.get("start"))
            end = datetime_for_compare(flag.get("end_time") or flag.get("end"))
            if start is None or end is None or start > end:
                raise ValueError("Review flag has an invalid time range")
            ranges.add((start, end))
        elif not row_key and not row_keys:
            raise ValueError("Review flag is missing a row key")
    return keys, ranges


def get_latest_upload():
    """Actual Bronze upload time from S3 metadata, without counting/reading rows."""
    now = time.time()
    if _latest_upload_cache["data"] is not None and now - _latest_upload_cache["ts"] < INVENTORY_TTL_SECONDS:
        return response(200, _latest_upload_cache["data"])
    try:
        saved = json.loads(s3_client.get_object(Bucket=BUCKET, Key="_dashboard_cache/v1/latest-upload.json")["Body"].read())
        payload = saved.get("payload", {})
        instrument, stamp = payload.get("instrument_id"), payload.get("uploaded_at")
        valid_upload = (instrument is None and stamp is None) or (
            instrument in INSTRUMENT_IDS and isinstance(stamp, str)
            and datetime.fromisoformat(stamp.replace("Z", "+00:00")).tzinfo is not None)
        valid_counts = all(payload.get(k) is None or (isinstance(payload[k], int)
            and not isinstance(payload[k], bool) and payload[k] >= 0) for k in ("upload_rows", "upload_bytes"))
        if (saved.get("version") == SILVER_VIEW_CODE_VERSION and valid_upload and valid_counts
                and {"instrument_id", "uploaded_at", "upload_rows", "upload_bytes"} <= payload.keys()
                and 0 <= now - saved["checked_at"] < INVENTORY_TTL_SECONDS):
            _latest_upload_cache.update(data=payload, ts=saved["checked_at"])
            return response(200, payload)
    except Exception:
        pass
    try:
        def latest_for(instrument):
            latest = max(iter_s3_objects(f"{instrument}/bronze/"), key=lambda obj: obj["LastModified"], default=None)
            return instrument, latest
        with ThreadPoolExecutor(max_workers=len(INSTRUMENT_IDS)) as pool:
            updates = list(pool.map(latest_for, INSTRUMENT_IDS))
        available = [(instrument, stamp) for instrument, stamp in updates if stamp is not None]
        instrument, latest = max(available, key=lambda item: item[1]["LastModified"]) if available else (None, None)
        rows = None
        if latest:
            try:
                rows = count_data_rows(instrument, latest["Key"])
            except Exception as exc:
                print(f"Latest batch count unavailable: {exc}")
        payload = {"instrument_id": instrument, "uploaded_at": latest["LastModified"].isoformat() if latest else None,
                   "upload_rows": rows, "upload_bytes": latest.get("Size") if latest else None}
    except Exception as exc:
        print(f"Upload metadata error: {exc}")
        return response(503, {"error": "Upload information is temporarily unavailable"})
    try:
        s3_client.put_object(Bucket=BUCKET, Key="_dashboard_cache/v1/latest-upload.json",
            Body=json.dumps({"version": SILVER_VIEW_CODE_VERSION, "checked_at": now, "payload": payload}).encode(),
            ContentType="application/json", CacheControl="no-store")
    except Exception:
        pass
    _latest_upload_cache.update(data=payload, ts=now)
    return response(200, payload)


def get_site_weather():
    """Optional decorative regional weather, never an instrument measurement.

    Open-Meteo free non-commercial endpoint; fixed Des Moines coordinates and
    30-minute caching. No visitor geolocation, key, subscription or paid fallback.
    """
    now = time.time()
    if now - _weather_cache["ts"] < 1800 and _weather_cache["data"] is not None:
        return response(200, _weather_cache["data"])
    try:
        query = urllib.parse.urlencode({"latitude": 47.4, "longitude": -122.33,
                                       "current": "is_day,cloud_cover,weather_code", "timeformat": "unixtime"})
        request = urllib.request.Request(f"https://api.open-meteo.com/v1/forecast?{query}", headers={"User-Agent": "DesMoinesAirAcademicDashboard/1.0"})
        with urllib.request.urlopen(request, timeout=4) as result:
            current = json.load(result)["current"]
        if current.get("is_day") not in (0, 1) or not isinstance(current.get("cloud_cover"), (int, float)) or not 0 <= current["cloud_cover"] <= 100:
            raise ValueError("Invalid weather response")
        observed = current.get("time")
        if not isinstance(observed, (int, float)) or not math.isfinite(observed) or abs(now - observed) > 7200:
            raise ValueError("Stale weather response")
        payload = {"weather": {"is_day": bool(current["is_day"]), "cloud_cover": current["cloud_cover"], "weather_code": current.get("weather_code"), "time": observed}, "source": "Open-Meteo"}
    except Exception as exc:
        print(f"Optional weather unavailable: {exc}")
        payload = {"weather": None, "source": "Open-Meteo"}
    _weather_cache.update(data=payload, ts=now)
    return response(200, payload)


def compute_inventory():
    """Read builder-maintained counts. Never recount Bronze on a visitor request.

    Missing snapshots use listing metadata and an unknown row count, never a
    fabricated zero or a fallback that downloads historical measurements.
    """
    instruments = []
    latest_update = None
    latest_instrument = "NONE"
    for instrument in INSTRUMENT_IDS:
        snapshot = None
        try:
            import partitioned_silver
            if partitioned_silver.enabled():
                saved, canonical_etag = partitioned_silver.load(sys.modules[__name__], instrument)
            else:
                saved = json.loads(s3_client.get_object(Bucket=BUCKET,
                    Key=f"_pipeline_state/v1/{instrument}.json")["Body"].read())
            data = saved.get("inventory", {})
            if (saved.get("schema_version") == 1 and data.get("id") == instrument
                    and all(isinstance(data.get(k), int) and not isinstance(data[k], bool) and data[k] >= 0
                            for k in ("bronzeSize", "bronzeRows", "silverRows"))):
                snapshot = {**data, "snapshotGeneratedAt": saved["generated_at"]}
                if partitioned_silver.enabled():
                    refresh = partitioned_silver.refresh_status(sys.modules[__name__], instrument, saved, canonical_etag)
                    snapshot.update(refreshStatus=refresh['status'], lastRefreshAttempt=refresh.get('started_at'),
                                    lastRefreshError=refresh.get('error'), goldGeneratedAt=saved['generated_at'])
        except Exception:
            pass
        if snapshot is None:
            objects = list(iter_s3_objects(f"{instrument}/bronze/"))
            stamp = max((obj["LastModified"] for obj in objects), default=None)
            snapshot = {"id": instrument, "name": instrument.replace("-", " "),
                "bronzeSize": sum(obj["Size"] for obj in objects), "bronzeRows": None,
                "silverRows": get_silver_rows(instrument),
                "lastUpdate": stamp.isoformat() if stamp else None, "snapshotGeneratedAt": None}
        stamp = datetime_for_compare(snapshot.get("lastUpdate"))
        if stamp is not None and (latest_update is None or stamp > latest_update):
            latest_update, latest_instrument = stamp, instrument
        instruments.append(snapshot)
    return {"instruments": instruments,
        "refreshTime": latest_update.replace(tzinfo=timezone.utc).isoformat() if latest_update else None,
        "systemStatus": "ONLINE" if latest_update else "DEGRADED", "lastUpdatedInstrument": latest_instrument}


def get_inventory():
    now = time.time()
    if _inventory_cache["data"] is not None and now - _inventory_cache["ts"] < INVENTORY_TTL_SECONDS:
        return _inventory_cache["data"]
    inventory = compute_inventory()
    _inventory_cache["data"] = inventory
    _inventory_cache["ts"] = now
    return inventory


def get_mtd_cost():
    if not ENABLE_COST_KPI:
        return None

    now = time.time()
    if _cost_cache["data"] is not None and now - _cost_cache["ts"] < COST_TTL_SECONDS:
        return _cost_cache["data"]

    today = datetime.now(timezone.utc).date()
    start_date = today.replace(day=1).isoformat()
    end_date = (today + timedelta(days=1)).isoformat()
    client = boto3.client("ce", region_name="us-east-1")
    result = client.get_cost_and_usage(
        TimePeriod={"Start": start_date, "End": end_date},
        Granularity="MONTHLY",
        Metrics=["UnblendedCost"],
    )
    total = result.get("ResultsByTime", [{}])[0].get("Total", {}).get("UnblendedCost", {})
    data = {
        "amount": round(float(total.get("Amount", 0)), 2),
        "currency": total.get("Unit", "USD"),
        "periodStart": start_date,
        "periodEnd": end_date,
    }
    _cost_cache["data"] = data
    _cost_cache["ts"] = now
    return data


# ---------------------------------------------------------------------------
# Live aircraft overhead (OpenSky Network)
# ---------------------------------------------------------------------------
# A simple live view: current aircraft in a box around the instrument, each with
# the horizontal distance from the instrument and the operating carrier derived
# from the callsign. Reported altitude stays as altitude above mean sea level and
# is never treated as height above the instrument.
#
# OpenSky access: anonymous works (most-recent states, ~10s resolution, limited
# daily credits). Set OPENSKY_CLIENT_ID / OPENSKY_CLIENT_SECRET on the Lambda to
# use the higher authenticated quota (OAuth2 client-credentials). When OpenSky
# cannot be reached the endpoint returns clearly labeled sample aircraft so the
# map still renders; sample data is always marked is_sample=true and must never
# be presented as real observations.

FLIGHTS_DEFAULT_LAT = float(os.environ.get("INSTRUMENT_LAT", "47.422703"))
FLIGHTS_DEFAULT_LON = float(os.environ.get("INSTRUMENT_LON", "-122.297714"))
FLIGHTS_DEFAULT_RADIUS_KM = float(os.environ.get("FLIGHTS_RADIUS_KM", "8"))
FLIGHTS_CACHE_TTL_SECONDS = 15

OPENSKY_STATES_URL = "https://opensky-network.org/api/states/all"
OPENSKY_TOKEN_URL = (
    "https://auth.opensky-network.org/auth/realms/opensky-network"
    "/protocol/openid-connect/token"
)
OPENSKY_CLIENT_ID = os.environ.get("OPENSKY_CLIENT_ID")
OPENSKY_CLIENT_SECRET = os.environ.get("OPENSKY_CLIENT_SECRET")

_flights_cache = {}
_opensky_token_cache = {"value": None, "expires_at": 0.0}

# ICAO airline designators (callsign prefix) mapped to a readable carrier name.
# Covers the common SeaTac operators plus a few others; unknown prefixes fall
# back to the raw three-letter code.
AIRLINE_CODES = {
    "ASA": "Alaska Airlines", "QXE": "Horizon Air", "DAL": "Delta Air Lines",
    "UAL": "United Airlines", "AAL": "American Airlines", "SWA": "Southwest Airlines",
    "JBU": "JetBlue", "NKS": "Spirit Airlines", "FFT": "Frontier Airlines",
    "HAL": "Hawaiian Airlines", "SKW": "SkyWest", "EDV": "Endeavor Air",
    "RPA": "Republic Airways", "ASH": "Mesa Airlines", "UPS": "UPS Airlines",
    "FDX": "FedEx Express", "GTI": "Atlas Air", "CKS": "Kalitta Air",
    "ACA": "Air Canada", "WJA": "WestJet", "AMX": "Aeromexico", "VOI": "Volaris",
    "KAL": "Korean Air", "ANA": "All Nippon Airways", "JAL": "Japan Airlines",
    "EVA": "EVA Air", "CPA": "Cathay Pacific", "CAL": "China Airlines",
    "QFA": "Qantas", "BAW": "British Airways", "DLH": "Lufthansa",
    "AFR": "Air France", "KLM": "KLM", "ICE": "Icelandair",
}


def carrier_from_callsign(callsign):
    """Map an ICAO callsign prefix to a carrier name, or None for GA/unknown."""
    code = (callsign or "").strip().upper()
    if len(code) >= 3 and code[:3].isalpha():
        return AIRLINE_CODES.get(code[:3], code[:3])
    return None


def haversine_km(lat1, lon1, lat2, lon2):
    """Great-circle horizontal distance in kilometres."""
    radius_km = 6371.0088
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * radius_km * math.asin(min(1.0, math.sqrt(a)))


def flights_bounding_box(lat, lon, radius_km):
    lat_delta = radius_km / 111.0
    lon_delta = radius_km / (111.0 * max(0.01, math.cos(math.radians(lat))))
    return (lat - lat_delta, lon - lon_delta, lat + lat_delta, lon + lon_delta)


def opensky_access_token():
    """Cached OAuth2 client-credentials token, or None if no credentials set."""
    if not (OPENSKY_CLIENT_ID and OPENSKY_CLIENT_SECRET):
        return None
    now = time.time()
    if _opensky_token_cache["value"] and now < _opensky_token_cache["expires_at"]:
        return _opensky_token_cache["value"]
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": OPENSKY_CLIENT_ID,
        "client_secret": OPENSKY_CLIENT_SECRET,
    }).encode("utf-8")
    request = urllib.request.Request(
        OPENSKY_TOKEN_URL, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(request, timeout=10) as handle:
        payload = json.loads(handle.read().decode("utf-8"))
    _opensky_token_cache["value"] = payload["access_token"]
    _opensky_token_cache["expires_at"] = now + min(1800, int(payload.get("expires_in", 1800))) - 60
    return _opensky_token_cache["value"]


def fetch_opensky_states(bounding_box):
    lamin, lomin, lamax, lomax = bounding_box
    query = urllib.parse.urlencode({
        "lamin": round(lamin, 4), "lomin": round(lomin, 4),
        "lamax": round(lamax, 4), "lomax": round(lomax, 4),
    })
    headers = {"User-Agent": "des-moines-air-quality-monitor"}
    token = opensky_access_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"{OPENSKY_STATES_URL}?{query}", headers=headers)
    with urllib.request.urlopen(request, timeout=12) as handle:
        return json.loads(handle.read().decode("utf-8"))


def parse_opensky_states(raw, lat, lon, radius_km):
    flights = []
    for state in raw.get("states") or []:
        if len(state) < 11:
            continue
        longitude, latitude = state[5], state[6]
        if latitude is None or longitude is None:
            continue
        if state[8]:  # on_ground: parked or taxiing at the airport, not overhead
            continue
        distance_km = round(haversine_km(lat, lon, latitude, longitude), 2)
        if distance_km > radius_km:
            continue
        callsign = (state[1] or "").strip() or None
        flights.append({
            "icao24": state[0],
            "callsign": callsign,
            "carrier": carrier_from_callsign(callsign),
            "origin_country": state[2],
            "latitude": latitude,
            "longitude": longitude,
            "baro_altitude_m": state[7],
            "geo_altitude_m": state[13] if len(state) > 13 else None,
            "on_ground": bool(state[8]),
            "velocity_ms": state[9],
            "heading_deg": state[10],
            "vertical_rate_ms": state[11],
            "distance_km": distance_km,
        })
    flights.sort(key=lambda item: item["distance_km"])
    return flights


def sample_flights(lat, lon, radius_km):
    """Clearly labeled placeholder aircraft. Never real observations."""
    seeds = [
        ("ASA123", "Alaska Airlines", 0.02, -0.015, 1200.0, 70.0),
        ("DAL456", "Delta Air Lines", -0.03, 0.025, 2400.0, 250.0),
        ("SWA789", "Southwest Airlines", 0.04, 0.03, 3100.0, 300.0),
    ]
    flights = []
    for callsign, carrier, d_lat, d_lon, altitude, heading in seeds:
        latitude, longitude = lat + d_lat, lon + d_lon
        distance_km = round(haversine_km(lat, lon, latitude, longitude), 2)
        if distance_km > radius_km:
            continue
        flights.append({
            "icao24": "sample", "callsign": callsign, "carrier": carrier,
            "origin_country": "Sample", "latitude": latitude, "longitude": longitude,
            "baro_altitude_m": altitude, "geo_altitude_m": altitude,
            "on_ground": False, "velocity_ms": 180.0, "heading_deg": heading,
            "vertical_rate_ms": 0.0, "distance_km": distance_km,
        })
    flights.sort(key=lambda item: item["distance_km"])
    return flights


def get_flights(event):
    params = query_params(event)

    def _coordinate(name, default):
        try:
            return float(params[name])
        except (KeyError, TypeError, ValueError):
            return default

    lat = _coordinate("lat", FLIGHTS_DEFAULT_LAT)
    lon = _coordinate("lon", FLIGHTS_DEFAULT_LON)
    radius_km = max(1.0, min(100.0, _coordinate("radius_km", FLIGHTS_DEFAULT_RADIUS_KM)))

    cache_key = f"{lat:.4f},{lon:.4f},{radius_km:.1f}"
    now = time.time()
    cached = _flights_cache.get(cache_key)
    if cached and now - cached["ts"] < FLIGHTS_CACHE_TTL_SECONDS:
        return response(200, cached["data"])

    bounding_box = flights_bounding_box(lat, lon, radius_km)
    source, note = "opensky", None
    try:
        flights = parse_opensky_states(fetch_opensky_states(bounding_box), lat, lon, radius_km)
    except Exception as exc:
        print(f"OpenSky fetch failed: {exc}")
        source = "sample"
        note = "Live OpenSky data is unavailable; showing clearly labeled sample aircraft."
        flights = sample_flights(lat, lon, radius_km)

    data = {
        "instrument": {"latitude": lat, "longitude": lon},
        "radius_km": radius_km,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "is_sample": source == "sample",
        "altitude_note": "Reported altitude is above mean sea level, not height above the instrument.",
        "attribution": "Aircraft data from The OpenSky Network, https://opensky-network.org",
        "count": len(flights),
        "flights": flights,
    }
    if note:
        data["note"] = note
    _flights_cache[cache_key] = {"ts": now, "data": data}
    return response(200, data)


def _dispatch_request(event, context):
    method, path = get_route(event)
    if method == "OPTIONS":
        if route_matches(path, API_ROUTES["access_requests"]):
            return access_response(204)
        return response(204)

    if route_matches(path, INTERNAL_API_ROUTES["access_requests"]) and method == "GET":
        identity, denied = require_access_approver(event)
        return denied or get_access_requests(event, identity)

    if route_matches(path, INTERNAL_API_ROUTES["access_decision"]) and method == "POST":
        identity, denied = require_access_approver(event)
        return denied or decide_access_request(event, identity)

    if route_matches(path, INTERNAL_API_ROUTES["access_requests"], INTERNAL_API_ROUTES["access_decision"]):
        return response(405, {"error": "Method not allowed"})

    if route_matches(path, INTERNAL_API_ROUTES["api_users"]) and method == "GET":
        identity, auth_response = require_team_role(event, {"Admin", "AccessManager"})
        return auth_response or get_team_api_users(event, identity)

    if route_matches(path, INTERNAL_API_ROUTES["api_users_revoke"]) and method == "POST":
        identity, auth_response = require_team_role(event, {"Admin", "AccessManager"})
        return auth_response or revoke_team_api_key(event, identity)

    if route_matches(path, INTERNAL_API_ROUTES["observations"]) and method == "GET":
        identity, auth_response = require_team_role(event, {"Admin", "Reviewer", "Viewer"})
        if auth_response:
            return auth_response
        result = (get_latest_review_records(event) if query_params(event).get("view") == "latest-review"
                  else get_observation_page(event))
        if result.get("statusCode") == 200:
            payload = json.loads(result["body"])
            payload["viewer"] = {"email": identity["email"], "roles": sorted(identity["roles"])}
            result["body"] = json.dumps(payload)
        return result

    if route_matches(path, INTERNAL_API_ROUTES["flags"]) and method == "POST":
        identity, auth_response = require_team_role(event, {"Admin", "Reviewer"})
        return auth_response or write_review_item(event, "flags", identity)

    if route_matches(path, INTERNAL_API_ROUTES["corrections"]) and method == "POST":
        identity, auth_response = require_team_role(event, {"Admin", "Reviewer"})
        return auth_response or write_review_item(event, "corrections", identity)

    if route_matches(path, INTERNAL_API_ROUTES["audit"]) and method == "GET":
        identity, auth_response = require_team_role(event, {"Admin", "Reviewer", "AccessManager"})
        return auth_response or get_admin_audit(event, identity)

    if method == "GET":
        canonical_path = legacy_route_target(path)
        if canonical_path:
            return redirect_response(event, canonical_path)

    if route_matches(path, API_ROUTES["access_requests"]) and method == "POST":
        return create_access_request(event)

    if route_matches(path, API_ROUTES["email_decision"]):
        return email_decision_page(event)

    if route_matches(path, API_ROUTES["verify_access"]):
        if method == "GET":
            return verification_page(event)
        if method == "POST":
            return verification_page(event, verify_access_request(event))
        return response(405, {"error": "Method not allowed"})

    if route_matches(path, KEYED_API_ROUTES["timeseries"]) and method == "GET":
        auth_response = require_public_api_access(event, READ_SCOPES["timeseries"], force=True)
        if auth_response:
            return auth_response
        bounded, denied = public_data_policy.restrict(sys.modules[__name__], event)
        if not denied:
            log_request_diagnostic(bounded, 'dashboard_query_resolved')
        return denied or get_cached_silver_view(bounded, "series")

    if route_matches(path, KEYED_API_ROUTES["observations_export"]) and method == "GET":
        auth_response = require_public_api_access(event, READ_SCOPES["observations_export"], force=True)
        if auth_response:
            return auth_response
        bounded, denied = public_data_policy.restrict(sys.modules[__name__], event)
        return denied or public_data_policy.export_response(sys.modules[__name__], get_observations_export(bounded))

    if route_matches(path, KEYED_API_ROUTES["observations"]) and method == "GET":
        auth_response = require_public_api_access(event, READ_SCOPES["observations"], force=True)
        if auth_response:
            return auth_response
        bounded, denied = public_data_policy.restrict(sys.modules[__name__], event)
        return denied or get_observation_page(bounded)

    if route_matches(path, KEYED_API_ROUTES["summary"]) and method == "GET":
        auth_response = require_public_api_access(event, READ_SCOPES["summary"], force=True)
        if auth_response:
            return auth_response
        inventory = get_inventory()
        return response(200, {
            "refreshTime": inventory["refreshTime"],
            "systemStatus": inventory["systemStatus"],
            "kpis": {
                "lastUpdatedInstrument": inventory["lastUpdatedInstrument"],
                "siteName": "Des Moines",
            },
            "instruments": inventory["instruments"],
        })

    if route_matches(path, API_ROUTES["timeseries"]) and method == "GET":
        auth_response = require_public_api_access(event, READ_SCOPES["timeseries"])
        if auth_response:
            return auth_response
        bounded, denied = public_data_policy.restrict(sys.modules[__name__], event)
        if not denied:
            log_request_diagnostic(bounded, 'dashboard_query_resolved')
        return denied or get_cached_silver_view(bounded, "series")

    if route_matches(path, API_ROUTES["observations_export"]) and method == "GET":
        auth_response = require_public_api_access(event, READ_SCOPES["observations_export"])
        if auth_response:
            return auth_response
        bounded, denied = public_data_policy.restrict(sys.modules[__name__], event)
        return denied or public_data_policy.export_response(sys.modules[__name__], get_observations_export(bounded))

    if route_matches(path, API_ROUTES["observations"]) and method == "GET":
        auth_response = require_public_api_access(event, READ_SCOPES["observations"])
        if auth_response:
            return auth_response
        bounded, denied = public_data_policy.restrict(sys.modules[__name__], event)
        return denied or get_observation_page(bounded)

    if route_matches(path, API_ROUTES["flights"]) and method == "GET":
        return get_flights(event)

    if not route_matches(path, API_ROUTES["summary"]):
        return response(404, {"error": "Route not found"})

    auth_response = require_public_api_access(event, READ_SCOPES["summary"])
    if auth_response:
        return auth_response

    if query_params(event).get("view") == "latest-upload":
        return get_latest_upload()
    if query_params(event).get("view") == "weather":
        return get_site_weather()

    inventory = get_inventory()
    mtd_cost = None
    try:
        mtd_cost = get_mtd_cost()
    except Exception as exc:
        print(f"Cost Explorer error: {exc}")

    payload = {
        "refreshTime": inventory["refreshTime"],
        "systemStatus": inventory["systemStatus"],
        "kpis": {
            "lastUpdatedInstrument": inventory["lastUpdatedInstrument"],
            "siteName": "Des Moines",
        },
        "instruments": inventory["instruments"],
    }
    if mtd_cost is not None:
        payload["kpis"]["mtdCost"] = mtd_cost["amount"]
        payload["kpis"]["costCurrency"] = mtd_cost["currency"]
        payload["kpis"]["costPeriodStart"] = mtd_cost["periodStart"]
        payload["kpis"]["costPeriodEnd"] = mtd_cost["periodEnd"]

    return response(200, payload)


def log_request_diagnostic(event, stage, *, measurement=None, execution_path=None):
    """Allowlisted query diagnostics only; never headers, raw queries or identities."""
    params = query_params(event)
    instrument = params.get('instrument') or params.get('instrument_id')
    if not isinstance(instrument, str) or instrument not in GOLD_MEASUREMENTS:
        instrument = None
    selected = measurement if measurement is not None else params.get('measurement')
    selected = selected if selected in GOLD_MEASUREMENTS.get(instrument, ()) else None
    def safe_date(value):
        if value is None or value == '':
            return None
        if not isinstance(value, str) or len(value) > 64:
            return 'invalid'
        try:
            parsed = datetime_for_compare(value)
            return parsed.replace(tzinfo=timezone.utc).isoformat() if parsed else 'invalid'
        except (ValueError, TypeError, OverflowError):
            return 'invalid'
    try:
        width = int(params.get('bucket_minutes', 60))
    except (ValueError, TypeError):
        width = None
    path = event.get('rawPath') or event.get('path') or API_ROUTES['summary']
    known = set(API_ROUTES.values()) | set(KEYED_API_ROUTES.values()) | set(INTERNAL_API_ROUTES.values()) | set(LEGACY_API_ROUTES.values())
    fields = {'request_id': event.get('_request_id'), 'route': path if path in known else 'other', 'instrument': instrument,
              'measurement': selected, 'start': safe_date(params.get('start')),
              'end': safe_date(params.get('end')),
              'bucket_minutes': width if width in (1, 5, 15, 60) else None}
    if execution_path is not None:
        fields['execution_path'] = execution_path
    diagnostic = event.setdefault('_request_diagnostic', {})
    diagnostic.update(fields)
    request_logger.info(json.dumps({'event': stage, **fields}))


def lambda_handler(event, context):
    """Start and completion diagnostics without credentials or raw input."""
    started = time.perf_counter()
    result = None
    event['_request_id'] = getattr(context, 'aws_request_id', None) or str(uuid.uuid4())
    event['_request_diagnostic'] = {}
    log_request_diagnostic(event, 'dashboard_request_start')
    try:
        result = _dispatch_request(event, context)
        usage = event.pop('_api_usage', None)
        if usage:
            request_id = event.get('requestContext', {}).get('requestId') or getattr(context, 'aws_request_id', None) or str(uuid.uuid4())
            try:
                export = None
                if usage['scope'] == READ_SCOPES['observations_export'] and result['statusCode'] == 200:
                    payload = json.loads(result['body'])
                    export = {'bytes': payload['bytes'], 'rows': payload['rows']}
                api_usage.record_usage(dynamodb_client, RATE_LIMITS_TABLE, usage, request_id, result['statusCode'],
                    export=export, at=datetime.fromisoformat(usage['at']))
                result = {**result, 'headers': {**result.get('headers', {}), 'X-API-Usage-Recorded': 'yes'}}
            except Exception:
                # Do not serve an authenticated data response as if its required
                # accounting succeeded. Public dashboard requests are unaffected.
                request_logger.error(json.dumps({'event': 'api_usage_accounting_failed', 'request_id': request_id}))
                result = response(503, {'error': 'API usage accounting is temporarily unavailable. Please retry later.'},
                    {'Retry-After': '5', 'X-API-Usage-Recorded': 'no'})
        return result
    finally:
        path = event.get("rawPath") or event.get("path") or API_ROUTES["summary"]
        known = set(API_ROUTES.values()) | set(KEYED_API_ROUTES.values()) | set(INTERNAL_API_ROUTES.values()) | set(LEGACY_API_ROUTES.values())
        request_logger.info(json.dumps({"event": "dashboard_request", **event['_request_diagnostic'], "route": path if path in known else "other",
            "status": result.get("statusCode", 500) if result else 500,
            "view": query_params(event).get("view") if query_params(event).get("view") in {"latest-upload", "weather"} else None,
            "cache": result.get("headers", {}).get("X-Data-Cache") if result else None,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2)}))
