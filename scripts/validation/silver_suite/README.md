# Partitioned Silver performance and resilience suite

Exactly three groups: **ingestion**, **API (k6)** and **recovery**. This test-only
suite reuses the BC replay's disk-backed S3 approach, existing instrument test
rows, actual parsers, canonical writer, API dispatcher and chunk/Gold readers.
It does not change or optimize application code.

## Isolation and hard limits

- No AWS credentials are mounted. Containers use `--network none`, or a temporary
  **internal-only Docker network** for HTTP/k6. Only a read-only host lookup of
  Lambda configuration was used to confirm resource limits. No production data
  was read, modified, deleted or used in the fixtures. AWS spend limit: **$0**.
- Production-matched x86-64 Lambda Python 3.12 ingestion / Python 3.11 API images,
  **1,024 MiB memory**, no swap, **512 MiB `/tmp`**, ingestion alarm **300 s**, API
  alarm **30 s**. Persistent test object storage is outside `/tmp`, like S3.
- One API invocation at a time in each of four separately limited API workers.
  k6 increases concurrency toward **1, 2 and 4 VUs** per operation, 30 seconds
  per operation, five sequential scenarios, maximum approximately 172 seconds.
  At most **250 HTTP requests per worker**; any budget rejection is recorded.
- Default whole-run limit **1,200 s**; absolute configurable ceiling **1,800 s**.
  Fixture preparation defaults to **600 s**, maximum explicitly configurable
  **900 s**. Three independent ingestion samples by default, maximum five.
  Temporary containers/network are removed in `finally`; cleanup has a bounded
  per-command timeout. At least 4 GiB free local disk is required.
- CPU is capped at one vCPU per Lambda container; this does **not** reproduce
  Lambda's exact CPU entitlement. The initial run used x86 emulation on an ARM
  Mac. The local S3 adapter does not reproduce S3 latency, IAM, SDK retry timing,
  API Gateway, TLS or Internet transfer performance. Results are local evidence,
  not a production capacity guarantee.

No permanent infrastructure or application dependencies are added. Docker and
Python are prerequisites; k6 runs as a disposable `grafana/k6:0.57.0` container.
Python test code uses the SDK already supplied by the Lambda image. Image digests
and unchanged application source hashes are saved with initial results.

## Run

From this isolated repository checkout:

```bash
python3 scripts/validation/silver_suite/run.py \
  --output /absolute/path/to/isolated-suite-data \
  --sizes 2000000 10000000 --samples 3 --max-seconds 1200

python3 scripts/validation/silver_suite/summarize.py \
  /absolute/path/to/isolated-suite-data
```

The first command exits nonzero if a case, k6 threshold or harness budget fails;
JSON artifacts and logs remain available. Expected injected exceptions are
separate from failed recovery assertions. The summarizer retains failures.

The initial run used a fixture preparation pass followed by bounded group runs
while the reusable harness was being assembled. Its overall 20-minute deadline
is recorded in `environment.json`; all runs remained local. Older API pilot
artifacts are retained under `previous-api-pilot/` and excluded from final API
aggregation.

Rerun a single reproducible fault against an existing fixture:

```bash
python3 scripts/validation/silver_suite/run.py \
  --output /absolute/path/to/isolated-suite-data --skip-prepare \
  --groups recovery --sizes 2000000 --cases corrupt_manifest \
  --samples 1 --max-seconds 120
```

An optional **20M** run is explicit, outside the initial 2M/10M scope:

```bash
python3 scripts/validation/silver_suite/run.py \
  --output /absolute/path/to/separate-20m-test-data \
  --sizes 20000000 --fixture-seconds 900 --max-seconds 1800
```

It can fail fixture/application limits; no limit is enlarged automatically and
no successful 20M result is claimed. The initial run did not execute 20M.

## 1. Ingestion

Synthetic, physically materialized canonical histories of 2M and 10M distinct
BC-shaped observations. The same recent UTC dates each contain **4,096 rows**
under both sizes. The input payloads and affected dates are identical. Synthetic
historical Bronze versions are listing-only entries: an unexpected attempt to
read historical Bronze fails explicitly. This tests canonical-history growth,
not a full historical Bronze backfill. Headers, Gold and processing metadata are
valid application-format fixtures. Blob storage is shared by content hash so
common history is not needlessly duplicated locally.

Cases: 30 rows, 300 rows, 10,000 rows, seven days accumulated at a 30-second
cadence (20,160 rows / seven dates), replay one successful batch 100 times,
300 late rows across 30 dates, missing columns, invalid timestamps, truncated
CSV, and concurrent attempts by five instruments using existing test fixtures.
The five-instrument probe is not a claim that every instrument has 10M history.
For future runs its surviving writers wait at a shared start gate; an instrument
that fails bootstrap is recorded as a failed probe, not silently skipped.

Checks: expected unique-row totals, row-key uniqueness in affected partitions,
unchanged unrelated descriptors, no unrelated date reads/writes and unchanged
retry behavior. Fault cases distinguish rejected inputs from silently
checkpointed inputs. The existing real BC parity replay remains the stronger
reference for normalization/value semantics; this synthetic suite does not
replace it.

## 2. API, using k6

Actual Lambda dispatcher and production public-window policy, with a fixed UTC
fixture clock; no authentication is bypassed to reach protected routes. Public
scenarios cover dashboard summary/recent observations/Gold chart, exact
one-minute two-hour queries, and 1/7/14-day generated CSV downloads including the
file transfer. Fixtures are in the public 14-day window.

Assertions cover HTTP status, stable identities and deprecated null indices,
known numerical aggregate values/sample counts, expected download row/column
counts, unique downloaded rows and synthetic observation values. k6 records
p50/p95/p99 per logical operation, HTTP failure rate and correctness failures.
The server records actual object-body bytes, written bytes, date reads and peak
RSS. Download responses are streamed, and full CSV contents are checked by k6.
Logical latency includes the test client's validation work. Ramp results are
mixed-concurrency pilot measurements, not long steady-state measurements at
four VUs. Small sample tails are descriptive only.

## 3. Recovery checklist

| Requested fault | Simulation / assertion |
|---|---|
| Kill during Silver writing | Child exits before the second canonical chunk PUT, midway through preparation and before manifest commit; old snapshot readable; replay recovers. |
| Fail before Gold publication | Inject Gold PUT error; old snapshot/Gold remain readable; separately check an explicit freshness indicator. The application publishes Gold references and Silver together, so a visible Silver-then-Gold gap is not a valid commit phase. |
| Duplicate invocation | Successful invocation replay and the 100-invocation storm must not add rows. |
| Two writers | One writer prepares batch A, another sees A+B; release both before conditional commit; exactly one wins; retry preserves both distinct batches. |
| S3 throttling/failure | Inject `SlowDown` once; prior manifest survives; whole-invocation replay recovers. This does not emulate SDK automatic retry scheduling. |
| Delete partition | Remove only a synthetic catalog entry; API must fail closed rather than return incomplete data. |
| Corrupt manifest | Malformed synthetic manifest must be detected; record whether automatic recovery exists. |
| Seven-day downtime | Shared ingestion reconnect case; check counts and exactly seven affected dates. |
| Exhaust disk | Fill the real 512 MiB tmpfs, leaving 128 KiB; SQLite runs out of space during staging. Prior manifest stays unchanged; deleting the test ballast allows retry. |
| Query during update | Read at deterministic data/Gold/manifest preparation boundaries; observe old consistent snapshot, then complete new snapshot after commit. |

## Artifacts and interpretation

`summary.json` reports percentiles, peak RSS, object bytes read/written, listing
response size estimates, affected partition counts, error rates, correctness
and failure artifacts/reproduction commands. `k6-summary.json` is the original
k6 output; `api-*.jsonl` contains per-request evidence. Individual ingestion and
recovery JSON/logs retain exceptions, faults and source case names.

Object byte counts are actual bytes consumed/accepted by the local adapter,
not AWS wire/billing bytes. Listing bytes are a separate JSON-size estimate.
Recovery artifacts include child-process metrics for interrupted and concurrent
writers; individual child attempts and parent recovery are retained separately.
No conclusions about live AWS cost, network latency or account-wide concurrency
can be drawn from this $0 local run.
