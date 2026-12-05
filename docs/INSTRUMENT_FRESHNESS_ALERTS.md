# Instrument freshness alerts

`aq-upload-freshness-monitor` checks each of the five instruments hourly using
the existing `aq-upload-freshness-hourly` EventBridge schedule. The default
threshold is six hours, so an alert normally arrives between six and seven hours
after the last upload or observation.

Two independent checks are made for every instrument:

- **No upload:** the newest nonempty Bronze object is at least six hours old.
- **Stale reading:** the maximum valid observation timestamp in Silver is at
  least six hours old. Fresh uploads and Silver rebuild modification times do
  not substitute for measurement time.

The production monitor sets `STALE_READING_ALERT_EXCLUSIONS=BC-MA200` because
MA200 exports are uploaded during site visits. The monitor still records BC's
latest observation and marks an old reading as suppressed. Its no-upload and
reading-unavailable checks still apply. The variable accepts comma-separated
instrument IDs and defaults to no exclusions.

Reading time is the newest chunk `last` row key in each instrument's
partitioned Silver manifest (`{id}/silver/manifest.json`). Row keys are UTC
observation times, the same values the research export uses for its latest
reading. The pre-cutover `{id}/silver/{id}_data.csv` files stopped updating at
the December 2026 partitioned cutover and are not read; reading them caused a
false stale-reading alert for all instruments six hours after cutover.
Malformed and future-dated timestamps cannot manufacture freshness. An unchanged
manifest ETag reuses its previously parsed observation timestamp.

Never-reporting instruments stay unarmed, matching the old monitor's behavior.
Once an instrument has uploads, a missing/unreadable first Silver reading gets
a six-hour grace period before a `reading-unavailable` alert. Subsequent failed
checks retain the last confirmed reading time and cannot clear an active alert.
One instrument's read failure does not stop checks of the other instruments.

New stale incidents are combined into one email per invocation. The monitor
does not repeat an incident hourly. It sends one recovery notification after
both uploads and readings are fresh and verified. S3 stores per-instrument state
in `_monitor/upload_freshness_state.json`. The legacy global checkpoint is
migrated for its actual instrument. State advances only after SES accepts a
notification; delivery/state-write failures can cause retries, so email delivery
is not guaranteed exactly once.

## Deployment

Run `python scripts/aws/deploy_upload_monitor.py` using the authorized deployment
identity for account `213598695875`. Existing sender, recipients and environment
variables are preserved. Override recipients explicitly using
`UPLOAD_ALERT_TO_EMAILS` and `UPLOAD_ALERT_CC_EMAILS` (comma-separated addresses).
The runtime role reads only the five Silver manifests, lists instrument
Bronze prefixes, writes its monitor state, and sends mail from the configured
lab address. It never changes measurement data or aggregation.

The deployment's initial Lambda invocation is a dry run. An invocation with
`{"dry_run": true}` reads source data and reports proposed notifications without
sending email or writing monitor state. Normal scheduled invocations send alerts
for genuine stale conditions.

The monitor uses a 180-second runtime limit and a 1 GB memory/CPU allocation.
This is for source-scan speed, not because files are loaded into memory: Silver
rows are streamed. The first live full scan at that allocation took about 23
seconds. Deployment waits for the full dry run (without automatic invoke retries)
and retries permission-propagation checks explicitly, failing if an armed
instrument still cannot be read.

Regression tests in `tests/test_upload_freshness_monitor.py` run in normal CI
without AWS access or real email. They cover instrument isolation, stale readings
despite fresh uploads, exact thresholds, recovery, retries, no-data handling,
timezone/schema validation, caching, and side-effect-free dry runs.
