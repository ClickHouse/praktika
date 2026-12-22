# External CIDB + pluggable result exporters

Status: proposal / design-for-review. Nothing here is implemented yet.

This covers four asks:

1. Write CI results to an **external** CIDB (e.g. ClickHouse Cloud), **passwordless**, via the `S3Proxy` component.
2. **Custom table name** — a project-slug prefix so several projects can share one external DB (`praktika_checks`, `amber_checks`, …).
3. **Refined schema** — `error_fingerprint`, a generic `stage_name` (today's `test_suite`), keep writing the `attributes` JSON column.
4. **Multiple exporters**, modelled on the log-export feature — `cidb`, `external_cidb`, `s3_parquet`, "db 2 with custom schema", … selectable now or later.

## Where things stand today

- **`enable_cidb`** is a `Workflow.Config` bool (`praktika/workflow.py:131`). When set it (a) makes `validator.py` require `SECRET_CI_DB_CONNECTION` / `CI_DB_DB_NAME` / `CI_DB_TABLE_NAME`, (b) injects the `_final_job` usage-row writer (`mangle.py`), (c) adds the "Check CI DB" precheck (`native_jobs.py`), (d) drives the per-job insert in `runner.py:1347` and the workflow-usage row in `orchestrator/state.py:2033`.
- **The export itself is inline, not pluggable.** `runner.py` and `orchestrator/state.py` call `praktika/cidb.py::CIDB` directly. There is exactly one destination.
- **The internal native CIDB is already passwordless.** `CIDBCluster` publishes `{"url":"http://<ip>:8123","user":"runner","password":null}` to SSM; the `runner` CH user has `<no_password/>` and is gated by VPC CIDR + security group. Runners authenticate by network position. So "passwordless" is already solved *for the internal cluster* — the new work is reaching an **external** CH (TLS + a real password) without that secret touching runners.
- **Live schema bug to fix in the new table.** `TableRecord` emits a JSON key `attributes` (`cidb.py:79`) but the shipped DDL column is `extensions` (`cidb_schema.sql:30`). Under `JSONEachRow` with default `input_format_skip_unknown_fields=1` the key is silently dropped. The new table should name the column `attributes`.
- **The log-export feature is the template for #4.** One `LogExport` dataclass selects a backend by a `destination` string (`s3_parquet` / `cloudwatch` / `cidb` / `none`), exposes a three-method provisioning seam (`managed_policy_arns`, `iam_statements`, `user_data_block`), fans out to a *list* of destinations, and has a separate stdlib-only on-box writer. We copy that shape for results.

## 1 + 4 — Pluggable result exporters

Introduce a `ResultExport` seam mirroring `LogExport`, so the inline CIDB calls become "for each configured exporter, export". An exporter is a triple: **(transport+connection, target table, row schema/builder)**.

Destinations (string constants, list-valued for fan-out):

| destination | transport | connection | table | schema |
|---|---|---|---|---|
| `cidb` | HTTP POST direct | internal `SECRET_CI_DB_CONNECTION`, passwordless by network | `praktika_checks` (refined default) | `ResultRecord` (refined) |
| `external_cidb` | HTTP POST **through S3Proxy** (default) *or* direct from the runner (opt-in) | proxy URL (no secret) **or** a runner-provided external secret | `<slug>_checks` | **refined** schema (§3) |
| `s3_parquet` | drop Parquet to the artifact bucket (instance role) | none (instance role) | datalake path | refined schema |
| `legacy_cidb` | HTTP POST direct | internal (reuses `SECRET_CI_DB_CONNECTION` / `CI_DB_*`) | `checks` | **legacy** GHA-era schema (`check_*`/`test_context_raw`, legacy status strings) — for repos that still own that table (clickhouse-private) |

- Selection is a **list of per-destination config objects** on `Settings.RESULT_EXPORT` — each `ResultExport(destination, secret, database, table, label)` owns its own connection and target, so two external DBs (even with different schemas) coexist with **no shared global knob**. `None` defaults to a single internal `ResultExport("cidb")` reusing `SECRET_CI_DB_CONNECTION` / `CI_DB_*`, so a bare `enable_cidb=True` is unchanged. `enable_cidb` stays the per-workflow master gate.

```python
from praktika.result_export import ResultExport, CIDB, EXTERNAL_CIDB
RESULT_EXPORT = [
    ResultExport(CIDB),
    ResultExport(EXTERNAL_CIDB, secret="praktika-ext-cidb",
                 database="default", table="praktika_checks"),
    ResultExport(EXTERNAL_CIDB, secret="analytics-cidb",   # a second external DB
                 database="analytics", table="praktika_results"),
]
```

- Each destination owns its **row builder**, so "db 2 with custom schema" is just another entry — no shared-schema constraint.
- The per-job insert (`runner.py`) and the usage row (`orchestrator/state.py`) iterate the configured exporters instead of hard-calling `CIDB`. Export is **best-effort**: a down/misconfigured destination logs a warning, it does not fail the job (there is no "Check CI DB" precheck — dropped in favour of the warnings).

### Custom schema per exporter (`Result` → `ResultExporter`)

The seam lets a new exporter define its **own** mapping from a praktika `Result` to rows, not just reuse `checks`. A `ResultExporter` (built from a `ResultExport` config) exposes:

```python
class ResultExporter:
    destination: str
    def is_configured(self) -> tuple[bool, str]: ...   # skip cleanly if unwired
    def export_job_result(self, result, result_name_for_cidb): ...  # job + leaf rows
    def export_workflow_usage(self, usage: dict): ...  # the single usage row
```

`cidb` keeps today's `TableRecord`; `external_cidb` emits the refined `ExternalTableRecord` (§3); a future "db 2" subclasses with its own builder + target. The `CIDB` HTTP client is reused as the transport (now carrying per-instance `database`/`table`), and the shared usage-attributes assembly lives in `CIDB.build_usage_attributes`.

Resolved: `enable_cidb` (per-workflow) stays the master on/off gate; `Settings.RESULT_EXPORT` is the project-wide list of `ResultExport` configs picking destinations and carrying their own connection/table. Default `None` → a single internal `cidb`, so existing projects are unchanged.

## §1 — Passwordless external CIDB via S3Proxy  ← the one decision I need

The S3Proxy box is the obvious credential-holder: it is already a long-lived, self-healing instance with an EC2 role and SSM access, and it already *injects* credentials server-side (SigV4 for S3) so clients stay secret-free. The external-CIDB password would live in an SSM param readable only by the proxy's role.

**Proposed mechanism — a ClickHouse forward route on the proxy:**
- Add a Caddy `reverse_proxy` route (e.g. `/external-cidb/*`) that forwards `INSERT … FORMAT JSONEachRow` POSTs to the external CH endpoint, injecting `X-ClickHouse-User` / `X-ClickHouse-Key` (or a TLS client cert) read from SSM at boot. Pure Caddy config + env; no new Python sidecar needed.
- The runner's `external_cidb` connection blob points `url` at the proxy and carries **no** user/password — so `cidb.py`'s auth model is unchanged (it already omits the header when the field is falsy). Minimal diff.
- **Reachability:** today the proxy only listens on `tailscale serve :443` (tailnet) and Caddy `:8080` (loopback). Runners are VPC EC2, not on the tailnet. So this needs a **VPC-internal listener** on the proxy (bind the forward route to the private IP / a dedicated port) plus a security-group ingress from the runner SG. That's the real new infra.

**Read via tailnet, write via SG — enforced by credential injection, not HTTP method.** The two
ingress paths are already separate listeners, so split privilege by *which upstream CH user the proxy
injects* (you can't use GET/HEAD here — a ClickHouse SELECT and INSERT are both POST):

- **Tailnet site** (`tailscale serve :443`) injects the **reader** user (SELECT-only) — for dashboards / ad-hoc queries, matching the existing "tailnet = read-only" posture of the S3 proxy.
- **VPC-internal site** (private IP, SG ingress from the runner SG only) injects the **writer** user (INSERT-only).

Three independent layers enforce it: (1) network — a tailnet client can't reach the writer listener (not in the runner SG, wrong interface); (2) credential — the writer password lives only in the VPC site's config, so a tailnet request can never carry it; (3) ClickHouse grants — reader = SELECT-only, writer = INSERT-only, so the DB rejects a mismatched op even if a listener were reached. Both connections egress from the proxy IP, so the external users' `HOST IP` lock still holds. Cost: provision **two** external users (reader + writer) instead of one.

**Direct-write mode (opt-in).** A project can instead provide the external secret to the runners and have them insert directly, skipping the proxy. This needs no new code — the `external_cidb` destination just reads a connection blob whose `url`/`user`/`password` point at the external CH, and `cidb.py` already sends the auth headers when present. So `external_cidb` has two configurations: *proxy* (blob points at the S3Proxy, no secret on the runner — default, passwordless) and *direct* (blob carries the real external secret, delivered to runners via the normal SSM secret path). Same exporter, same table, same schema; only the connection blob differs. Direct mode trades passwordless-ness for not depending on the proxy.

**Trade-off to accept or reject:** routing every result insert through a single-instance proxy makes it a throughput/availability dependency. Results volume is modest (per-job + one usage row) and inserts already *silently skip* when the connection is unavailable, so a few-minute ASG self-heal = some lost rows (at-least-once is not promised for results today anyway). I'd document this as a known limitation rather than add buffering.

**Alternatives I considered and did not pick (tell me if you prefer one):**
- *Lakehouse instead of direct insert* — runners drop Parquet to S3 (instance role, truly zero-secret), external CH ingests via scheduled `s3()` pulls through the read-only proxy. This is the `s3_parquet` destination and `docs/proposals/native-analytics.md`. Clean and needs no new proxy write path — but it is **not** "writing to an external CIDB," it's ingestion. Since you listed `s3_parquet` and `external_db` as *separate* exporters, I read `external_cidb` as a genuine direct insert and kept both.
- *Fetch the secret via the proxy, insert directly from the runner* — not passwordless; the runner ends up holding the password.
- *Put runners on the tailnet* — heavier than a VPC-internal listener for no gain here.

## §2 — Table-name prefix for shared DBs

`CI_DB_TABLE_NAME` already allows an arbitrary table, and `insert_rows(table=…)` already lets specific jobs target other tables. So the prefix is just the `external_cidb` destination's configured table = `<slug>_checks`, where `<slug>` is the project slug already used for the component-logs datalake (`component=praktika-…`). The workflow-usage row stays in the same table (it's an ordinary row with empty `job_status`), so one `<slug>_checks` table per project in a shared DB. No new knob beyond the per-destination `table` on the `ResultExport` config; a project sets `table="praktika_checks"` there.

## §3 — Refined schema for the external table

Fresh external table `<slug>_checks`, so we rename for praktika's own vocabulary rather than the inherited GitHub-Actions one. Rename map (old → new, with reasoning):

| old column | new column | why |
|---|---|---|
| `pull_request_number` | `pr_number` | shorter; matches `native-analytics.md` |
| `commit_sha` | `sha` | matches `native-analytics.md` |
| `workflow_name` | `workflow_name` | keep |
| — | `run_attempt` UInt32 | **promote out of `attributes`** — first-class rerun querying |
| `check_name` | `job_name` | praktika calls them *jobs*, not GH *checks* |
| — | `stage_name` | **NEW** — the tree node between job and leaf (step/stage/suite) |
| `test_name` | `test_name` | keep (leaf) |
| `check_status` | `job_status` | + use **praktika-native** status strings, drop the legacy `convert_status` mapping |
| `test_status` | `test_status` | native status strings |
| `check_duration_ms` | `job_duration_ms` | |
| `test_duration_ms` | `test_duration_ms` | keep |
| `check_start_time` | `started_at` | generic, unambiguous |
| `error_fingerprint` (new) | `failure_fingerprint` | your call |
| `test_context_raw` | `raw_text` | raw text / `info` of the result — not only failures |
| `report_url` | `report_url` | keep (per-job/test report page) |
| `pull_request_url` + `commit_url` | `change_url` | one URL for the tested change — PR URL if a PR, else the commit URL |
| `task_url` | `run_url` | renamed — the top/run report URL (native-engine equivalent of the old GHA job URL) |
| `base_ref` / `head_ref` | `base_ref` / `head_ref` | keep (head_ref = tested branch) |
| `base_repo` / `head_repo` | `base_repo` / `head_repo` | keep |
| `instance_type` / `instance_id` | `instance_type` / `instance_id` | keep |
| `extensions` | `attributes` JSON | **fix the mismatch** — name it what the code emits |

Notes:
- `attributes JSON` carries the exact same flat metrics map as today (`host_*` on job rows, `pipeline_*`/`storage_*`/`compute_*` on the usage row) — `run_attempt` is the only key lifted out to a real column.
- `failure_fingerprint` = hash of the normalised failure text (from `Result.info` / failing leaf), empty when OK.
- `job_status`/`test_status` keep praktika's own vocabulary (`OK`/`FAIL`/`ERROR`/`SKIPPED`/…) instead of the legacy `success`/`failure`/… strings `convert_status` produces for the internal `checks` table.

Draft DDL:

```sql
CREATE TABLE IF NOT EXISTS <db>.<slug>_checks
(
    `pr_number`            UInt32,
    `sha`                  LowCardinality(String),
    `workflow_name`        LowCardinality(String),
    `run_attempt`          UInt32,                      -- promoted from attributes
    `job_name`             LowCardinality(String),      -- was check_name
    `stage_name`           LowCardinality(String),      -- NEW: step/stage/suite
    `test_name`            LowCardinality(String),
    `job_status`           LowCardinality(String),      -- native status vocab
    `test_status`          LowCardinality(String),
    `job_duration_ms`      UInt64,
    `test_duration_ms`     UInt64,
    `started_at`           DateTime,                    -- was check_start_time
    `failure_fingerprint`  String,                      -- NEW: hash of normalized failure
    `raw_text`             String,                      -- was test_context_raw (raw text / info)
    `report_url`           String,
    `run_url`              String,                      -- top/run report URL (was task_url)
    `change_url`           String,                      -- PR url if a PR, else commit url
    `base_ref`             String,
    `base_repo`            String,
    `head_ref`             String,
    `head_repo`            String,
    `instance_type`        LowCardinality(String),
    `instance_id`          String,
    `attributes`           JSON                         -- was `extensions`; now matches code
)
ENGINE = ReplicatedMergeTree
ORDER BY (started_at, job_name);
```

The `external_cidb` row builder maps `Result` → these columns; per the "new fields before `ext`" convention `attributes` stays last in the dataclass. The internal `cidb` destination keeps today's `checks` schema unchanged.

## Rollout shape

1. `ResultExport` seam + `normalize_destinations`, refactor the three call sites to iterate exporters (`cidb` destination = today's behaviour, no functional change). Ship this first — it's inert.
2. Refined external table DDL + a `TableRecord` variant / row builder for `external_cidb`; fix the `attributes` naming.
3. S3Proxy forward route + VPC-internal listener + SG ingress; external-CIDB password in SSM; the `external_cidb` connection blob pointing at the proxy.
4. Project opt-in in `ci/settings/settings.py` + `ci/infrastructure/projects.py`; validate against real AWS before committing (infra changes stay uncommitted until confirmed).

## Decisions (confirmed)

- **Transport:** S3Proxy forward-route model (§1) is the default (passwordless). `external_cidb` also supports a **direct** mode where runners hold the external secret and skip the proxy (opt-in).
- **Schema:** rename per §3 (job/stage/test vocabulary, `pr_*`, promoted `run_attempt`, `failure_fingerprint`, `task_url`→`run_url`, `attributes` column fixed, native status strings).
- **Custom schema per exporter:** the `ResultExporter` seam carries a per-exporter row builder + target table, so "db 2 with custom schema" needs no call-site changes.
