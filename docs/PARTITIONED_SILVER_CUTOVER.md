# Partitioned Silver cutover checks — November 30, 2026

> December 1 update: the NO2 manifest blocker and Gold UTC-boundary bug are fixed and locally validated. Production remains NO-GO pending isolated AWS Gateway/authentication checks and one test-permission cleanup. Current evidence: `/Users/pavankumar_s/Desktop/DEOHS/production-readiness-20261201/aws-validation/final-report.md`. The November 30 failure details below are historical.

**HOLD: not ready for deployment approval. No deployment or production writes performed.**
Architecture and performance work remain frozen. The real NO2 backfill failed
before publication because its root manifest exceeds the existing 8 MiB reader
limit (`partitioned_silver.py:29`, publication check immediately before the
conditional manifest PUT). The recorded error is:

```
ValueError: Silver manifest exceeds its reader limit; publication unchanged
```

This is a correctness/compatibility gate, not a failed performance benchmark.
The candidate correctly refused to publish an unreadable checkpoint. NO2
observation, Gold and authenticated export parity therefore remain unverified.
No limit increase, manifest optimization or alternative architecture was added.
The exact oversized serialized length was not retained by the existing guard.

## Confirmed blocker fixes

- SMPS source headers use the existing `clean_field` normalization before
  union-schema mapping. The legacy export header representation is retained.
- Data-shaped malformed/truncated CSV and schema mismatches reject the source
  before publishing/checkpointing. Existing comments and instrument diagnostics
  remain metadata. Real NO2 data exposed legitimate nine-field NaN warm-up
  diagnostics; these retain the existing parser's metadata classification.
  This validation cannot detect a syntactically complete file missing entire
  trailing records without an upstream expected count/checksum.
- Refresh diagnostics use the existing `_pipeline_state/v1/` prefix. Failed
  Gold preparation leaves the prior Silver/Gold root readable, reports failed
  freshness through API headers/inventory and displays a dashboard warning.
  Interrupted refreshes expire to failed; superseded writers cannot mark the
  current committed generation failed. Status-read failures report unknown.
- Manifest recovery verifies saved bytes, compatible reader version, every
  referenced Silver/Gold object and row totals before an ETag-conditional root
  restoration. Writers must be paused and drained; no Bronze/chunk deletion.

Seven focused tests in `tests/test_partitioned_blockers.py` passed under Linux
x86-64/Python 3.12 with 1 GiB RAM and 512 MiB temporary storage. They cover SMPS
aliases, malformed-input checkpoint refusal, Gold failure/retry visibility,
interrupted/superseded refresh status, corrupt-root restoration plus Bronze
replay, tampered/missing-reference refusal, and NO2 NaN diagnostics. Only the
last NO2-specific test was added/rerun after that compatibility discovery.
The frontend production build passed. No scaling benchmarks were repeated.

## Real-data compatibility

Isolated Linux x86-64/Python 3.12 replay, 2 GiB RAM/2 GiB temporary storage
bootstrap allowance, one CPU, captured historical Bronze mounted read-only.
Disk-backed test S3; no production objects or AWS configuration changed.

| Instrument | Unique observations compared | Gold parity | Authenticated exports |
| --- | ---: | --- | --- |
| BC-MA200 | 206,879 | Passed | Passed, flags excluded/included |
| CO2-LICOR | 478,079 | Passed | Passed, flags excluded/included |
| NEPH-PM25 | 438,317 | Passed | Passed, flags excluded/included |
| SMPS | 69,320 | Passed | Passed, flags excluded/included |
| NO2-CAPS | Blocked before publication | Pending | Pending |

Every compared observation retained its row_key, UTC timestamp and normalized
CSV values. Unique/duplicate totals matched captured legacy oracles. Eight
authenticated full-history exports compared all rows/cells and columns,
including flag exclusion/inclusion and correction annotations. Actual key
authentication, ownership, worker, download-route and usage-accounting code ran
against isolated Moto identity/key/rate tables. Missing, invalid and revoked keys
were rejected. This does **not** validate live API Gateway, Cognito integration,
IAM or signed S3 download URLs. BC Gold comparison normalized only its frozen
source-code version token; aggregation values were compared unchanged.
The final diagnostic fix changes only NO2 classification; successful checks for
the other four instruments were not repeated.

Results: `/Users/pavankumar_s/Desktop/DEOHS/partitioned-silver-cutover-checks-20261130/{instrument}/result.json`.
Reproducer: `scripts/validation/validate_partitioned_cutover.py` with the existing
captured evaluation directory and an isolated output directory. Test artifacts
are local and must not be mistaken for production snapshots.

## Tested manifest restoration procedure

Run `scripts/aws/partitioned_manifest_recovery.py` from the exact compatible
release checkout. Keep immutable chunks/Gold referenced by backups. Obtain
approval before running any production restore.

1. Disable `silver-builder-daily`; stop manual invocations. Prove active and
   queued asynchronous invocations/retries are drained, not merely that the
   schedule is disabled. Keep serving maintenance active if the root is corrupt.
2. Before an incident, create a verified local backup using `backup`. Preserve
   both the digest-named JSON and `.backup.json` together. This operation reads
   all referenced chunks/Gold, then checks the root ETag has not changed.
3. Read the current root ETag, including a corrupt root's ETag. Run `verify`
   against the saved record with that explicit ETag. It performs no S3 writes.
4. Run `restore` with the same record/ETag and `--apply --writer-drained`.
   It checks the actual schedule is disabled and atomically CAS-replaces only
   the root, restores original bytes/headers/ETag and updates refresh visibility.
   If references are missing or the root changed, stop; do not force overwrite.
5. Check observations, Gold, a date-range query and export from the restored
   snapshot. Replay retained Bronze to recover arrivals newer than the saved
   root, then resume the schedule only after health checks pass.

Commands (set `CREDS`, `BACKUP_DIR`, `RECORD`, `CURRENT_ETAG` explicitly):

```sh
python scripts/aws/partitioned_manifest_recovery.py backup --aws-creds-file "$CREDS" --expected-account 213598695875 --bucket des-moines-data-pipeline-austinlab --instrument BC-MA200 --directory "$BACKUP_DIR"
python scripts/aws/partitioned_manifest_recovery.py verify --aws-creds-file "$CREDS" --expected-account 213598695875 --bucket des-moines-data-pipeline-austinlab --record "$RECORD" --expected-current-etag "$CURRENT_ETAG"
python scripts/aws/partitioned_manifest_recovery.py restore --aws-creds-file "$CREDS" --expected-account 213598695875 --bucket des-moines-data-pipeline-austinlab --record "$RECORD" --expected-current-etag "$CURRENT_ETAG" --apply --writer-drained
```

The restore/refusal/replay behavior was tested with isolated storage, not by
corrupting/restoring production. An older restored root can have the same ETag
as a previously read root: draining old writers is mandatory to prevent an old
invocation committing against it.

## Deployment sequence — draft, blocked

Do not execute until NO2 passes, live authenticated acceptance is planned, final
packages are resealed and explicit production approval is given. Existing local
release ZIPs predate the final NO2 diagnostic fix and are **not deployable**.

1. Snapshot live code SHA/revision IDs, all four Lambda configurations and
   environment maps, concurrency, enabled schedules and research IAM policy.
   Reseal candidate packages from the final checkout; use one reader version
   and DATA_TIMEZONE across builder, dashboard API, research API and worker.
   Preserve baseline ZIPs. Confirm deployment/maintenance IAM permissions;
   reserved-concurrency changes previously required additional authorization.
2. Pause the writer schedule and research request intake; drain running/queued
   builder retries and existing export jobs before changing reader versions.
   Enter temporary API maintenance (503 window); capture a consistent backup
   of legacy Silver/metadata, index manifests, Gold, checkpoints and caches
   with exact bytes, headers and ETags using the existing release recovery
   mechanism. Retain flags/corrections and Bronze unchanged.
3. Apply only reviewed canonical read permissions to existing roles. Update
   all four packages/configurations coherently, enabling the canonical layout.
   Bootstrap each instrument sequentially with the temporary validated
   2048 MiB RAM/2048 MiB disk allowance. Do not serve mixed reader generations.
4. Verify all five roots/references/counts, Gold/freshness, observation ordering
   and cursor restart behavior, public/keyed date queries, flags/corrections,
   public CSV and authenticated research export/download/usage. This includes
   live AWS authentication/permissions/signed URLs, absent from local tests.
5. Restore routine builder resource settings from the recorded baseline,
   release maintenance, then resume the recorded schedules only after health
   checks pass. Keep rollback copies; do not delete legacy datasets.

## Rollback sequence — draft

Pause schedules/intake and drain new work first; re-enter maintenance. Restore
the matching four baseline ZIPs, exact environment/resource/concurrency settings
and original research role policy. Restore compatible legacy Silver, index
manifests, Gold, checkpoints and caches using the existing exact-byte single-PUT
recovery mechanism (multipart `s3 sync` can change ETags and invalidate guards).
Replay retained Bronze through the legacy writer for any arrivals since backup
before opening legacy readers. Verify all five APIs/Gold/exports and then resume
only previously enabled schedules. Retain canonical objects for investigation;
do not delete Bronze, flags or corrections. Canonical-to-canonical recovery uses
the tested manifest restoration procedure above instead of mixing release state.
