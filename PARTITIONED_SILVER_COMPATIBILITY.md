# Earlier source_index compatibility finding — resolved by approved deprecation

The earlier positional compatibility report below is retained as historical
evidence. The user subsequently approved deprecating source_index, retaining
row_key identity and ordering by (UTC timestamp, row_key). The isolated canonical
implementation therefore does not implement a ranking/provenance system to
preserve global CSV positions. See [the current implementation and validation
notes](docs/PARTITIONED_SILVER.md).

---

# Partitioned Silver compatibility finding

Status: stopped before feature implementation under the requested blocker gate. Production was neither modified nor queried for this check.

The isolated worktree copies the already validated incremental builder, API and observation index from the existing incremental branch. No partition writer or production deployment was introduced.

## Existing contract

`lambda/silver_builder.py::merge_first_occurrences` emits unique observations in Bronze key order, with first occurrence winning. `observation_index.py::ordered_records` assigns `source_index` by enumerating this emitted CSV before chronological sorting. Thus source_index is a global source-order position, not an immutable observation identifier. `lambda_api.py::annotated_silver_record` exposes that position independently of the stable row_key.

## Read-only BC evidence

The archived 206,879-observation baseline and previously validated late-arrival oracle preserve all existing source indices when the late batch sorts after existing source keys. See partitioned-silver-compatibility.json.

The additional compatibility probe reuses the validated merge_first_occurrences implementation and existing 30-row late BC fixture, assigning the batch a valid earlier-sorting November source key. It adds 30 observations dated 2026-10-15 UTC but shifts source_index for 51,604 byte-identical historical observations across ten UTC dates from 2026-10-27 to 2026-11-05. Example: 155275 becomes 155305. See partitioned-silver-earlier-source-compatibility.json. No observation values were modified for this probe.

## Blocker to reuse of the existing stored index records

Canonical date chunks cannot retain the materialized source_index values from the current observation chunks and simultaneously satisfy exact legacy positional parity while rewriting only partitions whose observations changed. Rewriting those ten other dates violates that interpretation of the affected-partitions requirement. Freezing existing source indices changes legacy output semantics.

Deriving source_index at read time from stable source provenance could address the conflict, but the current canonical row triples do not retain source ownership or original per-source ordinals. Existing checkpoints retain segment counts and parsing context, rather than a stable row-level ordering representation. Duplicate ownership changes can also move the winning source and remove positions within a segment. That needs an explicit additional provenance/rank representation and validation, rather than simply promoting existing chunks. This finding is not a claim that partitioned storage is inherently impossible.

No BC partitioned ingestion, API/export parity or retry-safety validation is claimed complete. No new framework, dependencies, infrastructure, AWS writes, or production deletions were introduced.
