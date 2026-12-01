# Initial partitioned Silver performance and resilience results

Local synthetic pilot; no deployment, production research-data access or AWS writes. Production resource configuration was checked read-only. Application code hashes remained unchanged. Tests ran under a 20-minute initial cap. Detailed JSON/logs: `/Users/pavankumar_s/Desktop/DEOHS/partitioned-silver-suite-20261130`.

## Ingestion — constant incoming and affected-partition sizes

Each row uses three independent cold-process cases; the 100-replay storm reports per-invocation percentiles over 300 invocations. The two fixtures have the same 4,096-row active UTC dates. Object-byte averages exclude separately estimated listing bytes.

| History | Case | N | p50 / p95 / p99 (s) | Peak RSS MiB | Mean object bytes read / written | Dates read / written | Correct |
|---:|---|---:|---|---:|---|---|---|
| 10,000,000 | duplicate100 | 300 | 0.046 / 0.054 / 0.071 | 105.0 | 521,127,880 / 5,367,179 | [1] / [1] | True |
| 10,000,000 | large10000 | 3 | 0.959 / 0.973 / 0.974 | 113.3 | 6,062,551 / 5,830,761 | [1] / [1] | True |
| 10,000,000 | late30dates | 3 | 6.491 / 6.553 / 6.558 | 112.1 | 9,849,419 / 9,912,808 | [30] / [30] | True |
| 10,000,000 | normal30 | 3 | 0.398 / 0.419 / 0.421 | 104.9 | 5,364,610 / 5,367,173 | [1] / [1] | True |
| 10,000,000 | normal300 | 3 | 0.401 / 0.411 / 0.412 | 105.0 | 5,381,997 / 5,379,243 | [1] / [1] | True |
| 10,000,000 | reconnect7d | 3 | 2.691 / 2.746 / 2.751 | 113.1 | 7,671,751 / 7,360,709 | [7] / [7] | True |
| 2,000,000 | duplicate100 | 300 | 0.011 / 0.016 / 0.024 | 69.6 | 104,617,583 / 1,202,076 | [1] / [1] | True |
| 2,000,000 | large10000 | 3 | 0.938 / 0.938 / 0.938 | 75.0 | 1,897,451 / 1,665,658 | [1] / [1] | True |
| 2,000,000 | late30dates | 3 | 7.850 / 8.387 / 8.435 | 78.1 | 5,684,319 / 5,747,705 | [30] / [30] | True |
| 2,000,000 | normal30 | 3 | 0.278 / 0.498 / 0.518 | 69.6 | 1,199,510 / 1,202,070 | [1] / [1] | True |
| 2,000,000 | normal300 | 3 | 0.471 / 0.819 / 0.850 | 69.8 | 1,216,897 / 1,214,140 | [1] / [1] | True |
| 2,000,000 | reconnect7d | 3 | 3.302 / 3.361 / 3.366 | 77.8 | 3,506,651 / 3,195,606 | [7] / [7] | True |

S3 object payloads include the whole processing manifest. Its size grows from 1,043,439 bytes at 2M to 5,208,539 bytes at 10M, despite unchanged active partitions. Small local timing samples and shared-host/emulation effects do not establish production scalability. No optimization was made.

## API — k6, 10M fixture, concurrency ramp toward 1 / 2 / 4

| Operation | Completed | p50 ms | p95 ms | p99 ms |
|---|---:|---:|---:|---:|
| dashboard | 41 | 112.0 | 142.0 | 157.0 |
| date_range | 43 | 78.0 | 88.8 | 96.6 |
| download_14d | 18 | 1438.0 | 2645.4 | 2833.1 |
| download_1d | 40 | 161.0 | 203.3 | 423.7 |
| download_7d | 25 | 796.0 | 1431.4 | 1634.1 |

Final run: **334 HTTP requests**, **166 logical operations**. HTTP error rate: **0.0%**. Correctness failure rate: **0.0%**.

| Route | Requests | Peak RSS MiB | Object bytes read | Object bytes written | Canonical dates read |
|---|---:|---:|---:|---:|---|
| `/air-quality/v1/observations` | 41 | 82.9 | 215,130,567 | 0 | [1] |
| `/air-quality/v1/observations/export` | 84 | 84.5 | 511,633,346 | 135,512,506 | [1, 7, 14] |
| `/air-quality/v1/summary` | 41 | 82.9 | 15,625,617 | 0 | [0] |
| `/air-quality/v1/timeseries` | 84 | 83.1 | 440,223,254 | 0 | [0, 1] |
| `/download` | 84 | 84.5 | 135,512,506 | 0 | [0] |

Correctness assertions include known aggregate values and sample counts, row identity/deprecated indices, download columns/counts, row uniqueness and synthetic values. Download workflow latency includes client validation and local file transfer. This does not benchmark actual S3 networking, API Gateway, IAM/authenticated research export jobs or Internet downloads.

## Resilience and recorded gaps

Passed: kill before the second canonical chunk PUT; duplicate invocations; distinct overlapping A/B writers with conditional commit and replay preserving both; a temporary S3 SlowDown with explicit invocation replay; missing-partition detection; actual 512 MiB tmpfs exhaustion during SQLite staging with clean recovery; consistent queries at publication boundaries; seven-day backlog ingestion.

The five-instrument probe attempted all instruments. BC, CO2, NEPH and NO2 passed. SMPS failed during bootstrap, so successful five-way resource contention is not established. Future runs synchronize surviving writers through a start gate.

Unique failure cases (left unfixed):

- **gold_failure**: Old Gold remains readable but API exposes no explicit freshness/degraded indicator. Artifact: `recovery-2000000-gold_failure.json`.
- **corrupt_columns**: Corrupt input was checkpointed without an explicit rejection; inspect mismatch counters. Artifact: `ingestion-2000000-corrupt_columns-r0.json`.
- **corrupt_manifest**: Corruption is detected and fails closed; automatic manifest recovery is not implemented. Artifact: `recovery-2000000-corrupt_manifest.json`.
- **corrupt_truncated**: Corrupt input was checkpointed without an explicit rejection; inspect mismatch counters. Artifact: `ingestion-2000000-corrupt_truncated-r0.json`.
- **all_active**: ValueError('SMPS schema expansion requires an explicit schema migration; publication unchanged') Artifact: `all-active-SMPS.json`.

Gold and Silver are committed together through the canonical manifest. The Gold fault therefore occurs after preparing Silver chunks, before manifest publication; the old generation remains consistent. Missing freshness signalling and automatic corrupt-manifest recovery are recorded as gaps rather than passes.

## Reproduce and limits

See [suite instructions](../scripts/validation/silver_suite/README.md) for complete commands, explicit limits, fixture assumptions and single-case filters. `summary.json` preserves original failure artifacts/reproduction commands, latency distributions, RSS, S3 payload metrics and affected dates. `environment.json` records image digests/source hashes. Peak memory here means process RSS; it excludes tmpfs page-cache accounting. The 1 GiB cgroup limit was enforced independently.

The optional 20M run was not executed. No inference of a successful 20M result is made. No permanent infrastructure, application dependencies, deployment or pipeline fixes were introduced.
