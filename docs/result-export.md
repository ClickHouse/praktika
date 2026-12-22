# CI result export & CIDB

Praktika can stream every job and test result to one or more destinations — the
internal native CIDB (ClickHouse), an external ClickHouse, a legacy-schema table,
and/or an S3 Parquet data lake. The code lives in `praktika/result_export.py`
(the pluggable seam, modelled on the component log-export feature).

- **Gate:** `Workflow.Config.enable_cidb` turns result export on for a workflow.
- **Destinations:** `Settings.RESULT_EXPORT` — a list of `ResultExport` configs.
  `None` defaults to a single internal CIDB (reusing `SECRET_CI_DB_CONNECTION` /
  `CI_DB_*`), so a bare `enable_cidb=True` keeps the historical behaviour.
- **Best-effort:** a down/misconfigured destination logs a warning; it never
  fails the job. There is no blocking "Check CI DB" precheck.

## Backends

| destination | transport | target | schema |
|---|---|---|---|
| `cidb` | ClickHouse HTTP, internal (`SECRET_CI_DB_CONNECTION`, passwordless by VPC) | `praktika_checks` (default) | refined (`ResultRecord`) |
| `external_cidb` | ClickHouse HTTP to an external DB — passwordless via the S3Proxy, or direct with a runner-held secret | its own `secret` + `table` | refined |
| `legacy_cidb` | ClickHouse HTTP, internal | `checks` (`CI_DB_TABLE_NAME`) | **legacy** GHA-era schema |
| `s3_parquet` | immutable Parquet to the artifact bucket (instance role) | `<bucket>/<prefix>/…` datalake | refined |

Each destination owns its own connection/table, so several coexist — including
two external DBs with different schemas — with no shared global knob. A new
backend is a new entry in `result_export._REGISTRY`; the call sites
(`runner.py`, `orchestrator/state.py`) stay destination-agnostic.

## Configuring

```python
# ci/settings/settings.py — plain dicts (NOT ResultExport objects): the baked
# praktika-controller reads this file standalone, before praktika is installed
# from the checkout, so a top-level `from praktika...` import would break it.
RESULT_EXPORT = [
    {"destination": "s3_parquet", "bucket": S3_ARTIFACT_BUCKET, "prefix": "ci-results"},
    {"destination": "legacy_cidb"},                                   # -> internal `checks`
    {"destination": "cidb", "table": "praktika_checks"},              # -> internal refined
    {"destination": "external_cidb", "secret": "praktika-cidb-external-connection",
     "database": "default", "table": "praktika_checks"},
]
```

`ResultExport` fields: `destination`, `secret` (SSM blob `{"url","user","password"}`),
`database`, `table`, `bucket`/`prefix` (s3_parquet), `label`. The validator only
requires the internal `CI_DB_*` settings when a `cidb`/`legacy_cidb` destination
is configured.

## Schema (`ResultRecord` → `praktika_checks`)

Praktika-native vocabulary (job/stage/test), native status strings, `run_attempt`
a column, `change_url` merging pr/commit url, `run_url` the top/run report URL,
`attributes` a flat JSON metrics map. `failure_fingerprint` is a hash of the
normalised failure text (empty when OK). `attributes` carries host metrics on job
rows and pipeline/storage/compute usage on the single synthetic workflow-usage
row.

```sql
CREATE TABLE IF NOT EXISTS <db>.praktika_checks
(
    `pr_number` UInt32, `sha` LowCardinality(String),
    `workflow_name` LowCardinality(String), `run_attempt` UInt32,
    `job_name` LowCardinality(String), `stage_name` LowCardinality(String),
    `test_name` LowCardinality(String),
    `job_status` LowCardinality(String), `test_status` LowCardinality(String),
    `job_duration_ms` UInt64, `test_duration_ms` UInt64, `started_at` DateTime,
    `failure_fingerprint` String, `raw_text` String,
    `report_url` String, `run_url` String, `change_url` String,
    `base_ref` String, `base_repo` String, `head_ref` String, `head_repo` String,
    `instance_type` LowCardinality(String), `instance_id` String,
    `attributes` JSON
)
ENGINE = ReplicatedMergeTree  -- Cloud: MergeTree/SharedMergeTree
ORDER BY (started_at, job_name);
```

The internal native CIDB (`Components.CIDBCluster`) bootstraps both this
`praktika_checks` table and the **legacy** `checks` table (for `legacy_cidb`,
e.g. clickhouse-private) from `praktika/infrastructure/native/cidb_schema.sql`.
The `checks` legacy schema keeps GHA-era names (`pull_request_number`,
`check_*`, `test_context_raw`) and legacy `check_status` strings, with the JSON
column named `attributes` (what the exporter emits).

## External CIDB setup (manual, per project)

Run once by an operator with admin on the external ClickHouse — it is **not**
part of praktika's automated provisioning. Share a DB across projects by giving
each its own `<slug>_checks` table.

```sql
-- 1) table (refined schema above, named e.g. praktika_checks)
-- 2) writer (INSERT-only, scoped to the one table; HOST-locked to the proxy /
--    VPC NAT egress; NOT in a readonly profile — readonly=2 would reject the
--    date_time_input_format / send_logs_level per-query settings the inserter sends)
CREATE USER praktika_writer IDENTIFIED WITH sha256_password BY '<pw>'
  HOST IP '<proxy_or_nat_egress_cidr>';   -- Cloud: use the service IP Access List
GRANT INSERT ON praktika_checks TO praktika_writer;
-- 3) read-only user for dashboards / the stats-link UI
CREATE USER praktika_reader IDENTIFIED WITH sha256_password BY '<pw>';
GRANT SELECT ON praktika_checks TO praktika_reader;
```

Connection blob in SSM (`{"url","user","password"}`); the exporter reads it via
`workflow.get_secret(...)`. **Passwordless mode:** the blob points at the S3Proxy
and carries no secret — the proxy injects the writer credential (below).
**Direct mode:** the blob carries the real external secret, delivered to runners
via the normal SSM path. The runner role must be granted the secret
(`_RUNNER_ALLOWED_SSM_PARAMETERS`) and S3 write on the `ci-results/` prefix for
`s3_parquet`.

Smoke-test a configured `external_cidb` destination before (or after) a deploy:

```bash
praktika infra --verify --only external-cidb
```

This reads the destination's SSM blob, connects to the external ClickHouse, runs
`SELECT 1` (connectivity + auth), and `SHOW GRANTS` (confirms the writer is scoped
to `INSERT` into the target table) — read-only, no table reads or writes. It
catches a missing/rotated password, a wrong URL, an IP the service's access list
rejects, or a missing `INSERT` grant, any of which would otherwise be a silent
best-effort skip at CI time.

## Querying the CIDB read-only via the S3 proxy

The S3Proxy ([[live-job-debug-shell]] jump host) serves ClickHouse **read-only**
over the tailnet, no AWS/ClickHouse login — configured as a list of
`S3Proxy.proxied_cidbs` (`CIDB(path, secret, user, internal)`):

- **`https://praktika-ci.tail983ac.ts.net/cidb/play`** — internal CIDB, injected
  read-only `reader` user. Open it and run SELECTs; the Play URL auto-pins to the
  `/cidb/` query endpoint.
- **`…/cidb-ext/play`** — external staging CH, read-only `play` user.
- **`…/cidb-ext-write/`** — external **writer**, passwordless. `internal=True`, so
  it is served only on a VPC-internal listener (bound to the private IP,
  SG-restricted) — reachable by in-VPC runners, never via tailscale.

Read vs write is decided by the injected user's ClickHouse grants, not the proxy;
keep read endpoints on read-only users. The S3 `ci-results/` datalake is also in
the proxy's `list_prefixes`, so `clickhouse local` can glob it credential-free:

```bash
clickhouse local -q "SELECT * FROM s3(
  'https://praktika-ci.tail983ac.ts.net/praktika-artifacts-eu-north-1/ci-results/**/*.parquet',
  'Parquet') LIMIT 10"
```

Note: the single-instance proxy re-provisions a Let's Encrypt cert per reroll —
batch proxy changes into one roll to avoid LE's 5-certs/week/name limit (see the
`feedback_batch_s3proxy_rerolls` note / `S3_PROXY_CERT_REUSE.md`).
