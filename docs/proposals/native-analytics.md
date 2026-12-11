# Praktika Native Analytics — proposal

**Codename:** Praktika Native Analytics (PNA) — a *serverless CI lakehouse*.
No database server, no Spark, no always-on compute. CI jobs drop immutable
Parquet on the existing artifact bucket; one scheduled worker compacts it into a
Delta Lake table; queries run in-process (chDB or Polars) directly against S3.

> Name alternatives considered: "Praktika Serverless Analytics", "Praktika CI
> Lakehouse". **Recommended: Praktika Native Analytics / PNA** — "native" signals
> it reuses praktika's own S3 bucket, trust tiers and IAM rather than bolting on
> an external analytics stack, and the three-letter handle is free in the codebase.

This is a self-contained proposal: it covers the storage layout, row schema, CI
producer, scheduled ingestion and maintenance (§5), plus the four things that make
it deployable *in this fork* — a feature name, a security model wired to praktika's
existing trust tiers (§2), capacity estimates at the stated scale (§3), and a
swappable query engine, chDB-first and Polars-replaceable (§4).

The code blocks are a reference-implementation outline, not a tested deployment:
AWS credentials, complete schema declarations, raw-object discovery, the
processed-object ledger and scheduling must be implemented and integration-tested,
and library/engine versions pinned, before rollout.

---

## 1. Architecture at a glance

```mermaid
flowchart TD
    A[PR CI jobs — untrusted] -->|write| P[PRs/analytics/raw/*.parquet]
    B[push/master jobs — trusted] -->|write| R[REFs/analytics/raw/*.parquet]
    P --> I[Single scheduled ingestion worker — trusted]
    R --> I
    I -->|MERGE, tag trust column| D[Delta Lake table — trusted-only write]
    I --> M[Daily compaction / weekly vacuum]
    M --> D
    D --> Q[Query backend: chDB or Polars]
    Q --> API[API / dashboards / release gates]
```

Two invariants carry the whole design:

1. **Write is partitioned by trust; read is unified.** Producers only ever write
   raw Parquet into their *own* trust tier. Exactly one trusted worker reads both
   tiers and publishes one table. Queries see everything, with a `trust` column to
   filter.
2. **The storage format is the stable contract.** Delta Lake / Parquet on S3 is
   open and engine-neutral. `delta-rs` owns *writes*; the *query* engine is a
   pluggable read-only backend. Swapping chDB↔Polars↔DuckDB never touches storage.

---

## 2. Security model (write split, read whole)

Your question — *can untrusted PR runners write only to an untrusted prefix,
trusted runners to a trusted prefix, but queries see the data as a whole?* — is a
**yes**, and it costs **no new IAM**, because PNA rides the trust-tier split this
repo already shipped.

### 2.1 Reuse the existing `PRs/` vs `REFs/` partition

Per-run output is already nested under the run's trust tier, and per-pool **write
Denies** already partition `PRs/*` // `REFs/*` (see `docs/s3-layout.md`, and
commits `18124df` → `51d8f4c`; the same move that put `job-data/` under
`<PRs|REFs>/`). Analytics raw nests the same way:

```
PRs/analytics/raw/v1/repo=<r>/date=<d>/run-<id>-job-<id>-attempt-<n>.parquet   # untrusted (PR runs)
REFs/analytics/raw/v1/repo=<r>/date=<d>/run-<id>-job-<id>-attempt-<n>.parquet  # trusted  (push/master)
```

Consequences that come for free from the shipped per-pool Denies:

- An untrusted `pr-*` pool is **denied write to `REFs/`** → it physically cannot
  drop a parquet into the trusted raw tier. A trusted pool is denied write to
  `PRs/`. The producer uses its *existing* `PRs/`//`REFs/` artifact-bucket grant —
  **no `analytics/` grant to add**, exactly like the `job-data/` tier-nesting in
  commit `3c8eaf4`.
- The tier is chosen the same way the report prefix is: `PRs` when there's a
  `pr_number`, else `REFs`.

### 2.2 One table, written only by the trusted worker, with a `trust` column

The Delta table lives in **trusted-only-write** space and is written by **exactly
one** scheduled worker. Ingestion reads *both* raw tiers, stamps each batch with a
`trust` enum (`pr` | `trusted`) derived from which tier the object came from, and
MERGEs into a single table:

```
analytics/tables/v1/test_results/   # Delta table; ingestion worker is the ONLY writer
analytics/tables/v1/job_runs/
```

- **Query-as-a-whole:** one `scan_delta` / `deltaLake()` sees all rows. The `trust`
  column lets consumers choose: main-branch health dashboards and release gates
  filter `trust = 'trusted'`; PR-flakiness views include `pr`. Poisoned PR data can
  *only ever* land as `trust='pr'` rows — it can never masquerade as trusted and
  can never corrupt the Delta transaction log (single trusted writer).
- **Why one table beats two:** a two-table (`pr_results` / `trusted_results`) design
  forces a `UNION` into every query and doubles compaction. The `trust` column gives
  the same isolation with a single read path and single maintenance job.

### 2.3 What is and isn't enforced (mirrors `PR95521_prodsec_review.md`)

- **Enforced boundary = the *write* Deny.** The bucket is whole-bucket public-read
  (for the report viewer), so a trusted pool's *no-read* of `PRs/` is best-effort
  only — an unsigned GET bypasses an identity-policy Deny. That's fine: analytics
  data is never an authorization signal. This is the same stance already documented
  for repo snapshots in `docs/s3-layout.md`.
- **Accepted (by design):** a malicious PR job can forge *its own* `trust='pr'`
  rows — fabricate results, inflate counts, inject large `raw_text`. Same disposition
  as the PR→PR `final.json` case: a job result is untrusted input, never an authz
  signal. It is quarantined by the `trust` column and never reaches a trusted gate.
- **Accepted (known gap): cross-tier `result_id` shadowing.** `result_id` is derived
  from producer-controlled fields, so in principle a PR job could submit a
  `trust='pr'` row under a *trusted* execution's `result_id`; because the ingestion
  MERGE matches on `result_id` alone (insert-only), the later genuine trusted row
  would be treated as already-present and dropped, hiding it from `trust='trusted'`
  queries. **Not fixed, by decision** — exploiting it requires predicting a future
  trusted run's `result_id` (which hashes in the check-run `run_id`, effectively
  unguessable) *and* landing the squat before the trusted row is ingested, so it is
  not a practical attack. If this ever needs closing, the cheap fix is to make
  `(trust, result_id)` the identity key for dedup + MERGE — `trust` is worker-stamped
  from the write-Deny'd source prefix and cannot be forged, so the two tiers become
  non-colliding namespaces. (Producer-controlled fields like `workflow_name` or
  `pr_number` can't serve this role — an attacker forges them to match the victim.)
- **Cheap hardening the ingestion worker should do anyway:** strict schema
  enforcement (reject malformed rows), bound `raw_text` length, cap rows-per-job and
  bytes-per-object to blunt storage-abuse, and redact secrets before any `raw_text`
  is persisted.

### 2.4 IAM summary (three roles)

| Role | `PRs/analytics/raw` | `REFs/analytics/raw` | `analytics/tables` |
|---|---|---|---|
| PR producer (`pr-*` pools) | write (existing grant) | **deny write** | no access |
| Trusted producer | **deny write** | write (existing grant) | no access |
| Ingestion worker (trusted, 1×) | read | read | read + write |
| Query / API | — | — | **read-only** |

Scaffold the ingestion + query roles in `projects.py` and the `project_init.py`
scaffold, same as the runner allow-list in commit `51d8f4c` — boundary visible in
config, not hidden in a Deny.

---

## 3. Capacity estimates — is the design reasonable at scale?

**Stated workload:** 1,000 runs/day × 100 jobs/run = **100,000 job-parquets/day**,
1 parquet per job, compacted by one job hourly/daily.

Let `R` = test-execution rows per job. Three regimes:

| | rows/job `R` | rows/day | raw file size¹ | compacted/day² | compacted/year |
|---|---|---|---|---|---|
| Light | 20 | 2 M | ~5 KB | ~0.3 GB | ~110 GB |
| **Typical** | **100** | **10 M** | ~18 KB | **~1.5 GB** | **~550 GB** |
| Heavy | 1,000 | 100 M | ~150 KB | ~15 GB | ~5.5 TB |

¹ Parquet+zstd, dictionary-encoded low-cardinality strings; assumes `raw_text`
bounded/null except on the small % of failures. ² ~150 bytes/row compacted.

### 3.1 The one real pressure point: raw small-file count

100,000 new raw objects/day is the only number that stresses the design — not bytes.

- **Hourly ingestion keeps the un-swept backlog ≤ ~4,200 files.** The worker reads
  ~4,200 small Parquet files/hour (streaming `scan_parquet`, memory-bounded) and
  MERGEs — a few seconds of S3 GETs, comfortably one worker. ✅
- **Daily ingestion would also *work*** (one scan of 100k files is a few minutes,
  still memory-bounded by lazy scan) **but pushes ingestion lag up to 24 h** and
  makes each run heavy. **Recommend hourly ingest; daily is the fallback, not the
  default.**
- Expire raw promptly: a 30-day raw retention → ~3 M standing raw objects (fine),
  but you could cut to 7–14 days once ingestion is verified to shrink it to <1 M.

### 3.2 Compacted-side file count stays tiny

- Target 256 MiB files → typical 1.5 GB/day ≈ **~6 data files/day/partition**.
- Over a year with daily `(repo, date)` partitions: ~2,200 active data files. Delta
  reads its checkpointed `_delta_log`, **not** a bucket LIST, so this scales. A
  30-day query prunes to ~180 files. ✅
- Daily `optimize.compact` + weekly `vacuum` keep tombstones bounded.

### 3.3 Cost (S3 request + storage, order-of-magnitude)

- PUT: 100k/day raw ≈ **$15/mo**. GET (ingest reads each raw once): ≈ **$1/mo**.
- Storage (typical, steady state end-of-year ~550 GB): ≈ **$13/mo**. Raw standing
  set at 14-day retention adds a few GB — negligible.
- **Total ≈ low tens of dollars/month** at 100k jobs/day. Dominated by PUT count,
  not bytes — another reason to keep raw retention short.

### 3.4 Verdict

**Reasonable as drawn.** 1 parquet/job + 1 central compaction job is the right
shape — jobs run on different runners and can't cheaply pre-aggregate, so per-job
upload + central sweep is correct. The only knob that matters is **sweep cadence
vs. raw file count**: use **hourly ingest, daily Delta-compact, weekly vacuum**. If
volume grows ~10× (1 M files/day), move to sub-hourly sweeps or shard the ingestion
worker by `repo` before anything else changes.

---

## 4. Query engine: chDB-first, Polars-replaceable

**chDB** (in-process ClickHouse) is the natural default for this org: it reads
Parquet/Delta straight from S3 (`s3()`, `deltaLake()` table functions), speaks full
ClickHouse SQL the team already knows, and is fast on exactly these scan-heavy
aggregations. The requirement is to keep it *swappable* for Polars or anything else.

### 4.1 What makes it swappable

The swap surface is only the **read path**. Two design rules enforce it:

1. **Writes never move.** `delta-rs` owns ingestion, MERGE, compaction and vacuum
   regardless of query engine. chDB can *read* Delta but is not the writer. So the
   engine choice is purely read-side.
2. **SQL is the portable interchange; Arrow is the portable result.** Write queries
   in SQL (not engine-native expression DSLs) — chDB, DuckDB and Polars-SQL all run
   it. Return results as **Arrow**, which every candidate produces/consumes
   zero-copy. Engine-specific code lives *only* inside the backend adapter.

### 4.2 The seam

```python
from typing import Protocol
import pyarrow as pa

TABLE = "s3://<bucket>/analytics/tables/v1/test_results"

class AnalyticsBackend(Protocol):
    def query(self, sql: str) -> pa.Table: ...

class ChdbBackend:
    """Default. In-process ClickHouse over the Delta table."""
    def query(self, sql: str) -> pa.Table:
        import chdb
        # deltaLake() reads the live snapshot (skips tombstoned files).
        # {TABLE} is injected as a deltaLake(...) table function in the SQL template.
        return chdb.query(sql, "Arrow").to_arrow()  # pin the chdb build

class PolarsBackend:
    """Drop-in replacement. Same SQL via Polars' SQL context."""
    def query(self, sql: str) -> pa.Table:
        import polars as pl
        ctx = pl.SQLContext(test_results=pl.scan_delta(TABLE))
        return ctx.execute(sql, eager=True).to_arrow()

# Optional third option, same contract:
# class DuckDbBackend:  # duckdb + delta_scan(TABLE)
```

Queries are written once, against the `test_results` relation, in portable SQL:

```sql
SELECT test_id, count() AS failures
FROM test_results
WHERE repo = 'my-project' AND date >= today() - 30
  AND branch = 'main' AND status = 'failed' AND trust = 'trusted'
GROUP BY test_id ORDER BY failures DESC;
```

The same string runs on `ChdbBackend` and `PolarsBackend`; only the table-function
binding differs and is handled inside each adapter.

### 4.3 chDB caveats to pin down in a spike

- **Read the Delta snapshot, not a raw glob.** Prefer `deltaLake('s3://…')` so chDB
  honors the transaction log and skips tombstoned files. Only fall back to
  `s3('…/**/*.parquet')` if the chDB build lacks Delta support — and then feed it a
  manifest, never a blind glob (obsolete files may still exist).
- **Version pinning.** chDB embeds a ClickHouse build; pin it and integration-test
  the `deltaLake()`/`s3()` S3-credential plumbing before deployment, the same way
  `delta-rs` and Polars versions are pinned on the write path.
- **Minor SQL-dialect drift** between ClickHouse and Polars-SQL (function names,
  `today()` vs date literals) — keep it inside the adapter; the query strings stay
  engine-neutral where they can.

### 4.4 Recommendation

Ship **chDB as the default** query/API backend, keep **delta-rs for all writes**,
and land the `AnalyticsBackend` seam with a **Polars fallback** from day one so the
engine is never locked in. Write all canned queries in portable SQL returning Arrow.

---

## 5. Data design (storage, schema, ingestion, maintenance)

Store CI test executions as immutable Parquet objects on S3. A single scheduled
worker ingests and compacts them into a Delta Lake table. The query engine (§4)
reads that table lazily. No persistent database or Spark cluster is required.

### 5.1 Full S3 layout

```text
s3://<artifact-bucket>/
  PRs/analytics/raw/v1/                   # untrusted — PR runs write here
    repo=my-project/date=2026-12-09/
      run-123-job-456-attempt-1.parquet
  REFs/analytics/raw/v1/                   # trusted — push/master runs write here
    repo=my-project/date=2026-12-09/
      run-789-job-012-attempt-1.parquet
  analytics/tables/v1/test_results/        # Delta table; ingestion worker is the ONLY writer
    _delta_log/
    repo=my-project/date=2026-12-09/
      part-<generated-id>.parquet
  analytics/tables/v1/job_runs/            # cancelled/timed-out/crashed jobs with no test rows
    _delta_log/
    ...
  analytics/artifacts/v1/my-project/run-123/job-456/
    output.log.zst                         # large logs, stored separately from the row data
```

Partition the table by `repo` and UTC test start `date`, assuming daily partitions
are large enough; for low-volume repos use monthly or no date partitioning
initially. Keep branch, SHA, PR, workflow and test identifiers as *columns*, not
high-cardinality partitions. Raw keys are tier-nested (§2.1) so the shipped
`PRs/`//`REFs/` write-Denies partition producer writes for free; the table lives
under a trusted-only-write `analytics/tables/` prefix. Let Delta Lake manage its own
file paths — never query the table directory with a raw Parquet glob, as obsolete
files may still exist until vacuum.

### 5.2 Test result schema

One row = one test execution attempt, retries included. Use a fixed schema in every
producer; column types below are given as Polars types (chDB/ClickHouse equivalents
are straightforward).

| Field | Type | Meaning |
|---|---|---|
| result_id | String | Deterministic unique execution identifier |
| schema_version | UInt16 | Producer schema version |
| trust | String | `pr` or `trusted` — stamped by ingestion from the source tier |
| repo | String | Repository identifier |
| date | Date | UTC date derived from started_at (partition key) |
| branch | String | Actual tested branch |
| sha | String | Tested commit SHA |
| pr_number | Int64, nullable | Pull request number |
| workflow_name | String | Workflow name |
| run_id | String | Workflow run identifier |
| run_attempt | UInt32 | Workflow rerun number |
| job_id | String | Job execution identifier |
| job_name | String | Logical job name |
| test_id | String | Stable logical test identifier |
| test_name | String | Display name |
| test_suite | String | Suite or module |
| test_file | String | Source file |
| test_attempt | UInt32 | Test retry number |
| started_at | Datetime(us, UTC) | Test start time |
| duration_ms | UInt64 | Elapsed duration |
| status | String | passed, failed, skipped, error |
| error_type | String, nullable | Failure category |
| error_message | String, nullable | Failure summary |
| error_fingerprint | String, nullable | Hash of normalized failure |
| raw_text | String, nullable | Bounded test output (length-capped by ingestion) |
| artifact_uri | String, nullable | External full-log location (see `analytics/artifacts/`) |
| runner_os | String | Execution environment |
| runner_arch | String | CPU architecture |
| ingested_at | Datetime(us, UTC) | Producer upload timestamp |

`result_id` is derived deterministically from repo, run ID, run attempt, job ID,
test ID and test attempt (add a shard/ordinal if needed), via canonical
serialization before hashing. Keep `test_id` stable across commits and distinct per
parameterized case. A separate `job_runs` table captures cancelled, timed-out or
crashed jobs that produce no test rows; publish job metadata even when tests fail.

> `trust` is the only schema addition over a plain test-analytics table, and it is
> what lets one table serve both tiers (§2.2). Producers do **not** set it — the
> trusted ingestion worker stamps it from the source prefix, so a PR job cannot
> claim `trust='trusted'`.

### 5.3 CI producer

Each job writes a schema-validated, Zstandard-compressed Parquet file and uploads
it to a deterministic job-attempt key **in its own trust tier**. No CI worker writes
into the Delta table. Upload retries must preserve identical logical results (use
conditional creation or verify existing content). Upload large logs separately and
redact secrets before storing any output.

```python
import polars as pl

# rows and RESULT_SCHEMA are supplied by the CI adapter; `trust` is left unset here.
df = pl.DataFrame(rows, schema=RESULT_SCHEMA)
df.write_parquet("results.parquet", compression="zstd", compression_level=3)
# Upload to  <PRs|REFs>/analytics/raw/v1/repo=<r>/date=<d>/run-<id>-job-<id>-attempt-<n>.parquet
# via the AWS SDK, using the job's existing PRs//REFs artifact-bucket grant.
```

### 5.4 Scheduled ingestion

Run **one non-overlapping worker hourly**. It discovers unprocessed raw objects in
*both* tiers, validates/normalizes their schemas, stamps `trust` from the source
prefix, deduplicates by `result_id`, and publishes a batch to Delta via an
insert-only MERGE (idempotent under replay — do not rely on append alone). Record
processed object keys only *after* a successful Delta commit; a crash between commit
and ledger update must be safe to retry.

```python
import polars as pl
from deltalake import DeltaTable

TABLE = "s3://<artifact-bucket>/analytics/tables/v1/test_results"

# One-time init: create the table from an empty typed DataFrame.
# pl.DataFrame(schema=RESULT_SCHEMA).write_delta(
#     TABLE, mode="error",
#     delta_write_options={"partition_by": ["repo", "date"]})

def ingest(pr_paths: list[str], trusted_paths: list[str]) -> None:
    frames = []
    for paths, tier in ((pr_paths, "pr"), (trusted_paths, "trusted")):
        if paths:
            frames.append(
                pl.scan_parquet(paths, hive_partitioning=False)
                  .with_columns(pl.lit(tier).alias("trust")))
    if not frames:
        return
    batch = pl.concat(frames).unique(subset=["result_id"]).collect()
    if batch.is_empty():
        return
    (DeltaTable(TABLE)
        .merge(source=batch.to_arrow(),
               predicate="target.result_id = source.result_id",
               source_alias="source", target_alias="target")
        .when_not_matched_insert_all()
        .execute())
    # Persist processed raw object keys only after this commit succeeds.
```

Reject conflicting payloads for the same `result_id` rather than silently choosing
one (the example assumes duplicates are identical). Keep the processed-object ledger
durable (e.g. an S3 manifest maintained by the single worker). Periodically
reconcile raw objects to catch late arrivals — don't rely solely on a timestamp
watermark. Bound batch sizes to available memory. For larger tables, restrict MERGE
candidates to affected `repo`/`date` partitions where practical.

### 5.5 Why Delta Lake with one writer

A single writer eliminates writer contention but not concurrent readers or failures
mid-publish. Delta stores Parquet data plus a transaction log that defines the
active file set per table version: during compaction, replacement files are written
first, then one transaction publishes the additions and logical removals. Readers
see a consistent snapshot; old files remain until vacuum; a failed pre-commit
operation does not change the active table. Delta also gives file-level statistics,
schema enforcement and table history. It does **not** auto-deduplicate ingestion
(hence the MERGE) or make cross-table updates atomic. Use a supported S3 commit
configuration for the chosen `delta-rs` version even with one writer.

### 5.6 Compaction and retention

```python
from deltalake import DeltaTable

dt = DeltaTable(TABLE)
dt.optimize.compact(target_size=256 * 1024 * 1024)   # scope to affected partitions in prod

print(dt.vacuum(retention_hours=168, dry_run=True))  # inspect first
# dt.vacuum(retention_hours=168, dry_run=False)
```

**Hourly ingest, daily compaction of recently-affected partitions, weekly vacuum.**
Target 128–256 MiB files without forcing small partitions to reach that size. Keep
obsolete files at least seven days and longer than any active reader or rollback
window. Retain raw objects ~30 days after verified ingestion (tightenable to 14 once
proven, §3.1) — raw retention and Delta vacuum policies are independent. Analytics
tables must **not** inherit the ephemeral `PRs/`//`REFs/` lifecycle expiry (§6).

### 5.7 Example queries (portable SQL, run on any backend from §4)

```sql
-- Failed test executions on main in the last 30 days (trusted data only).
SELECT test_name, sha, started_at, duration_ms, error_message
FROM test_results
WHERE repo = 'my-project' AND date >= today() - 30
  AND branch = 'main' AND status = 'failed' AND trust = 'trusted';

-- Most frequently failing tests.
SELECT test_id, count() AS failures
FROM test_results
WHERE repo = 'my-project' AND date >= today() - 30 AND status = 'failed'
GROUP BY test_id ORDER BY failures DESC;

-- Timing trend on main (p50/p95 per test per day).
SELECT date, test_id,
       quantile(0.5)(duration_ms)  AS p50_ms,
       quantile(0.95)(duration_ms) AS p95_ms,
       count() AS samples
FROM test_results
WHERE repo = 'my-project' AND date >= today() - 30
  AND branch = 'main' AND status = 'passed' AND trust = 'trusted'
GROUP BY date, test_id;
```

Partition pruning plus file/row-group statistics and projection pushdown bound the
S3 reads. Text search (`error_message LIKE '%connection refused%'`) is a scan, not an
index — add a search index only if measured latency warrants it. Failure counts
above count *attempts*; define retry-aware (final-outcome) metrics separately.

### 5.8 Optional: per-run compaction at the orchestrator

At the stated scale the only pressure point is raw **file count** (§3.1: ~100k
objects/day, not bytes). An optional optimization fans those in *before* the central
worker sees them: the orchestrator — already a **trusted, per-run finalize hook**
(it writes `runs/<id>/state.json` and flips `finalized`) — merges a run's ~100
per-job parquets into one at finish.

- **Effect:** raw files ~100k/day → ~1k/day (100×); the central worker reads ~10
  files/hour instead of ~4,200; standing raw objects drop ~100×; and 100 jobs'
  rows dictionary-encode together (shared repo/sha/workflow columns → smaller).
  Compaction parallelizes across every run's orchestrator instead of concentrating
  in one worker — the "pre-aggregate before sharding the ingester" escape hatch of
  §3.4, at the freshest possible moment.
- **Feeds, does not replace, the single writer.** Orchestrators write compacted
  **raw Parquet**, never Delta directly (1000 concurrent Delta writers/day would
  reintroduce the contention single-writer exists to kill). The central worker still
  owns the Delta MERGE.
- **Staging → ingest split** so the originals aren't swept twice:
  ```
  <PRs|REFs>/analytics/raw/v1/staging/<run_id>/<job>.parquet   # job runners write; ingester does NOT scan
  <PRs|REFs>/analytics/raw/v1/ingest/<run_id>.parquet          # orchestrator writes the merged file; ingester scans THIS
  ```
  A safety-net sweep promotes `staging/` files older than N hours — runs that
  crashed/cancelled before finalize, or single-job reruns — straight to `ingest/`,
  so nothing is lost.
- **Best-effort, dedup-backed.** Compaction must never block or fail run completion;
  a straggler that misses the merge is promoted individually and the central MERGE
  dedups any overlap by `result_id`. Compaction is a pure optimization, never a
  correctness dependency.
- **Trust is unchanged.** A run is entirely one tier (all PR or all push), so a
  merged file is uniformly `trust=pr` or `trust=trusted` — no mixing. The
  orchestrator only repacks; ingestion still derives `trust` from the prefix/tier,
  **not** from "a trusted component wrote the blob," so PR data is never laundered
  into trusted.
- **Ship it off by default** behind a `Setting` (e.g. `ANALYTICS_COMPACT_PER_RUN`).
  The simple per-job→central path is enough at 100k/day; turn this on when
  ingestion lag/cost shows up or volume grows ~10×.

### 5.9 Operational requirements

- **IAM (§2.4):** producers write only their own tier's raw prefix via the existing
  `PRs/`//`REFs/` grant (no new grant); the single ingestion worker reads both tiers
  and owns `analytics/tables/`; the query/API role is read-only on the table.
- Encrypt S3 objects, keep the table out of any public-write path, redact secrets
  before persisting `raw_text`, and length-cap `raw_text` + rows-per-job at ingest.
- Enforce non-overlapping scheduled ingestion; alert on failures and on ingestion
  lag, rejected rows, duplicate IDs, file counts, compaction duration, storage growth.
- Test crash/replay, late arrivals, schema evolution, concurrent reads during
  compaction, and retention safety before trusting the data for gates.

---

## 6. Decisions table

| Component | Choice |
|---|---|
| Feature name | Praktika Native Analytics (PNA) |
| CI output | immutable Parquet per job attempt, zstd |
| Raw write layout | `<PRs\|REFs>/analytics/raw/v1/…` — tier-nested, rides existing trust Denies |
| Trust isolation | single Delta table + `trust` column; write-split by tier, read whole |
| Analytical table | Delta Lake via `delta-rs`, single trusted writer |
| Query engine | **chDB default**, Polars/DuckDB swappable via `AnalyticsBackend` |
| Query language | portable SQL, Arrow results |
| Ingestion | single **hourly** scheduled worker (daily is fallback) |
| Per-run compaction | **optional, default-off** (`ANALYTICS_COMPACT_PER_RUN`): orchestrator fans ~100 per-job parquets into one at finalize (staging→ingest); feeds the single writer, doesn't replace it |
| Maintenance | daily compaction, weekly vacuum |
| Large artifacts | separate compressed S3 objects under `analytics/artifacts/` |
| IAM | no new producer grant; scaffold ingestion + query roles in `projects.py` / `project_init.py` |

These are proposed defaults, not measured capacity requirements — actual job volume,
log size, latency targets and retention needs should tune partition granularity and
cadence.

## 7. Open questions for review

1. Exact home of the trusted table prefix — a top-level `analytics/tables/` (new
   retention rule, kept longer than `PRs/`/`REFs/`) vs. reusing an existing
   long-lived prefix. Analytics tables should **not** inherit the ephemeral
   `PRs/`//`REFs/` lifecycle expiry.
2. Raw retention: 30 d (draft) vs 14 d once ingestion is proven — trades rebuild
   window against standing object count.
3. Do release gates consume PNA directly (`trust='trusted'`) or only dashboards at
   first?
4. chDB spike: confirm `deltaLake()` + S3 creds on the pinned build before
   committing to it as default.

## References

- Trust-tier S3 layout in this repo: [`docs/s3-layout.md`](../s3-layout.md)
- Polars cloud storage: https://docs.pola.rs/user-guide/io/cloud-storage/
- Polars `scan_delta`: https://docs.pola.rs/api/python/stable/reference/api/polars.scan_delta.html
- delta-rs: https://delta-io.github.io/delta-rs/
- Delta transaction protocol: https://github.com/delta-io/delta/blob/master/PROTOCOL.md
- chDB: https://clickhouse.com/docs/chdb
