# Canonical partitioned Silver candidate

Implemented in isolation on `codex/canonical-partitioned-silver`. Disabled unless
`SILVER_LAYOUT=utc-date-row-key-1` is explicitly set. No production deployment,
AWS writes or production deletion was performed during validation.

## Canonical layout and publication

- `{instrument}/silver/date=YYYY-MM-DD/{sha256}.json.gz`: canonical observations,
  partitioned by **UTC observation date**. The compressed bounded chunks reuse
  the existing observation chunk reader and digest validation. Each record holds
  UTC timestamp, existing `row_key`, unchanged normalized CSV row and Bronze
  source membership. Membership supports deduplication and removal/replacement
  of source batches; it does not preserve or rank global CSV row positions.
- `{instrument}/silver/manifest.json`: the existing immutable-chunks/manifest
  publication pattern extended to hold date references, source versions and
  parser contexts, metadata, inventory counters and processing checkpoint.
- `_gold/v1/{instrument}/date=YYYY-MM-DD/{sha256}.json.gz`: precomputed hourly
  and 15-minute aggregates computed by the existing aggregation implementation.

A writer reads changed input versions, streams them through the existing
instrument parser in bounded batches, and stages deduplication on disk in
SQLite. It merges only affected canonical UTC dates. It retains unchanged
partition references. Source membership ensures removing one duplicate input
retains observations still supplied by another source. Earlier SMPS source
changes require reparsing their dependent source chain.

All chunks and Gold objects are immutable and prepared before one conditional
manifest PUT (`IfMatch`, or `IfNoneMatch` on bootstrap). The manifest is also the
processing checkpoint. A reader pins one manifest for its request; it never
mixes generation references. Losing concurrent writers fail their commit and
retry from the winning manifest. An interrupted preparation leaves unreferenced
immutable objects and the previous manifest readable; no automatic object
cleanup is introduced. A retry after an acknowledged or ambiguous successful
commit sees the processed source versions and skips ingestion.

Initial migration reads only the legacy CSV header for the existing union
schema, then backfills from Bronze using bounded parsing. Existing consolidated
CSV, metadata, index and caches are not updated by the canonical writer. They
remain rollback copies. Bronze remains unchanged.

## API compatibility and readers

- Identity remains the existing `row_key`, calculated from the same instrument,
  original timestamp representation and raw normalized observation. Flags and
  corrections retain their existing row-key/time-range matching semantics.
- Order becomes `(UTC timestamp, row_key)`, reversed for descending queries.
  Equal-timestamp row order can change from the previous source-position tie
  breaker. Observation values and export columns remain unchanged.
- **`source_index` is deprecated and returned as `null` in observation responses.**
  Consumers requiring a numeric global position must migrate to `row_key`.
- `next_cursor` becomes an opaque string. The token binds layout, exact manifest
  ETag, query, direction and last timestamp/row-key pair. Missing cursor or
  `cursor=0` starts a page. Legacy nonzero offsets, stale-generation cursors and
  tokens from a different query return **409 with `restart_cursor: 0`**. Clients
  must restart from the first page; tokens are not translated across datasets.
- Observation pages read canonical chunks directly, including bounded date and
  timestamp pruning. Exact time-series requests stream relevant observations to
  the existing aggregator; they do not read consolidated Silver. Gold handles
  supported aligned buckets. Public/keyed date restrictions, authorization,
  rate accounting and review checks remain in the unchanged route dispatcher.
- Public CSV exports are generated on demand through a temporary file. The
  original header representation, observation values, export limits and flag
  exclusion checks are preserved; rows follow the new deterministic ordering.
- Research jobs pin canonical chunk references in their existing request object
  and use the existing asynchronous export worker and annotation columns. Old
  pinned legacy-index export requests remain readable by that worker.
- Inventory and latest review records use canonical state. Enabling the layout
  prevents an implicit fallback to legacy CSV reads.

Reader source versions are checked against the canonical manifest. Reader
changes fail closed until republished. Deployment packaging includes the helper
in builder, API and research packages; the prepared research IAM policy extends
read access only to canonical Silver manifests/chunks. No policy was applied.

## Validation performed

Offline replay of captured real BC data in Linux x86-64, Lambda Python 3.12,
network disabled, 1 GiB memory/no swap and a file-backed S3 substitute:

- Backfill: 206,879 observations across 63 UTC dates.
- One 30-row incremental batch: 206,909 total observations; one Bronze batch
  read, one UTC date updated, one canonical chunk written; ingestion 2.17 s.
- One 30-row late batch: 206,909 total observations; only October 15 updated,
  one Bronze batch read, seven canonical chunks written; ingestion 0.95 s.
- Each case compared every observation with the previous full-rebuild CSV,
  permitting only the approved ordering/source-index changes. Four API and
  aggregation comparisons per case, flags/corrections, public CSV columns,
  values and metadata, unchanged retry and unrelated-partition read/write
  assertions passed.
- Seven focused tests passed for bounded-parser equivalence, duplicates,
  source replacement/deletion, unchanged retries, failed conditional publication
  with a readable prior generation, corrupt chunk rejection, reader version
  recovery, cursor migration and research-worker columns/annotations.

The reported process RSS (~571 MiB) includes backfill and the legacy reference
comparisons. It is not a measurement of isolated incremental writer memory.
These are local replay durations, not live S3 latency measurements. No repeated
scalability benchmarks or live AWS integration tests were performed.

The original replay above was BC-only. Subsequent cutover compatibility checks
are recorded in `PARTITIONED_SILVER_CUTOVER.md`; NO2 currently blocks cutover.
This is not production-cutover approval. Schema
expansions, noncanonical NEPH rows and accepted observations without usable UTC
timestamps fail before publication rather than silently losing observations or
rewriting the legacy store. Such inputs require an explicit compatible migration.

Local result artifact:
`/Users/pavankumar_s/Desktop/DEOHS/des-moines-iceberg-evaluation-20261125/partitioned-silver-validation/result.json`.
Replayer: `scripts/validation/validate_partitioned_silver.py` accepts the existing
captured `csv-streaming-check`, fixtures and an isolated output directory. It
constructs no real AWS clients. Run it in the Lambda Linux x86-64 container with
`--network none --memory 1g --memory-swap 1g` and read-only source/input mounts.

## Migration and rollback boundary

Do not enable the new layout in production until explicitly approved. A future
cutover must backfill and validate canonical manifests before coordinating the
same reader code/layout setting across builder, dashboard API, research API and
worker. Existing IAM read scopes must permit canonical chunk paths. Keep old
code/configuration and legacy Silver/index/Gold outputs until rollback retention
is agreed. This candidate does not delete or continuously synchronize legacy
copies; rolling back after additional ingestion requires replaying retained
Bronze through the legacy writer before restoring old serving code.
