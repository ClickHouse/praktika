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
| `cidb` | HTTP POST direct (today) | internal `SECRET_CI_DB_CONNECTION`, passwordless by network | `CI_DB_TABLE_NAME` (`checks`) | current `TableRecord` |
| `external_cidb` | HTTP POST **through S3Proxy** (see §below) | proxy URL, no secret on runner | `<slug>_checks` | **refined** schema (§3) |
| `s3_parquet` | drop Parquet to the artifact bucket (instance role) | none (instance role) | datalake path | refined schema |

- Selection follows the log-export convention: a project opt-in normalised by a `normalize_destinations()` helper accepting `True` / a string / a list. `enable_cidb=True` stays valid and means `["cidb"]` (back-compat); `result_export=["cidb","external_cidb"]` fans out.
- Each destination owns its **row builder**, so "db 2 with custom schema" is just another entry with its own `TableRecord` variant — no shared-schema constraint.
- The per-job insert (`runner.py`), the usage row (`orchestrator/state.py`), and the "Check CI DB" precheck all iterate the configured exporters instead of hard-calling `CIDB`.

Open sub-question for review: keep `enable_cidb` as the gate and add a project-wide `Settings.RESULT_EXPORT` list for *which* destinations (my lean — matches "project-wide knobs live in `_Settings`"), vs. moving the whole thing onto `Workflow.Config`. I recommend: `enable_cidb` stays the per-workflow on/off; `Settings.RESULT_EXPORT` (default `["cidb"]`) picks destinations; per-destination connection/table are Settings too.

## §1 — Passwordless external CIDB via S3Proxy  ← the one decision I need

The S3Proxy box is the obvious credential-holder: it is already a long-lived, self-healing instance with an EC2 role and SSM access, and it already *injects* credentials server-side (SigV4 for S3) so clients stay secret-free. The external-CIDB password would live in an SSM param readable only by the proxy's role.

**Proposed mechanism — a ClickHouse forward route on the proxy:**
- Add a Caddy `reverse_proxy` route (e.g. `/external-cidb/*`) that forwards `INSERT … FORMAT JSONEachRow` POSTs to the external CH endpoint, injecting `X-ClickHouse-User` / `X-ClickHouse-Key` (or a TLS client cert) read from SSM at boot. Pure Caddy config + env; no new Python sidecar needed.
- The runner's `external_cidb` connection blob points `url` at the proxy and carries **no** user/password — so `cidb.py`'s auth model is unchanged (it already omits the header when the field is falsy). Minimal diff.
- **Reachability:** today the proxy only listens on `tailscale serve :443` (tailnet) and Caddy `:8080` (loopback). Runners are VPC EC2, not on the tailnet. So this needs a **VPC-internal listener** on the proxy (bind the forward route to the private IP / a dedicated port) plus a security-group ingress from the runner SG. That's the real new infra.

**Trade-off to accept or reject:** routing every result insert through a single-instance proxy makes it a throughput/availability dependency. Results volume is modest (per-job + one usage row) and inserts already *silently skip* when the connection is unavailable, so a few-minute ASG self-heal = some lost rows (at-least-once is not promised for results today anyway). I'd document this as a known limitation rather than add buffering.

**Alternatives I considered and did not pick (tell me if you prefer one):**
- *Lakehouse instead of direct insert* — runners drop Parquet to S3 (instance role, truly zero-secret), external CH ingests via scheduled `s3()` pulls through the read-only proxy. This is the `s3_parquet` destination and `docs/proposals/native-analytics.md`. Clean and needs no new proxy write path — but it is **not** "writing to an external CIDB," it's ingestion. Since you listed `s3_parquet` and `external_db` as *separate* exporters, I read `external_cidb` as a genuine direct insert and kept both.
- *Fetch the secret via the proxy, insert directly from the runner* — not passwordless; the runner ends up holding the password.
- *Put runners on the tailnet* — heavier than a VPC-internal listener for no gain here.

## §2 — Table-name prefix for shared DBs

`CI_DB_TABLE_NAME` already allows an arbitrary table, and `insert_rows(table=…)` already lets specific jobs target other tables. So the prefix is just the `external_cidb` destination's configured table = `<slug>_checks`, where `<slug>` is the project slug already used for the component-logs datalake (`component=praktika-…`). The workflow-usage row stays in the same table (it's an ordinary row with empty `check_status`), so one `<slug>_checks` table per project in a shared DB. No new knob beyond the per-destination table value; projects set `praktika_checks` in `ci/settings/settings.py`.

## §3 — Refined schema for the external table

Fresh external table `<slug>_checks`, so we design it cleanly. Start from the current `TableRecord` columns and add/rename:

- **`attributes JSON`** — same flat metrics map (`host_*` on job rows, `pipeline_*` / `storage_*` / `compute_*` on the usage row), but the **column is named `attributes`** to match the code (fixes the `extensions` mismatch). Keep writing the exact same data.
- **`error_fingerprint String`** — hash of the normalised failure text (from `Result.info` / failing leaf), for grouping flaky/recurring failures. Null/empty when the row is OK.
- **`stage_name String`** — generic intermediate grouping. Praktika results are a tree (workflow → job → sub-result → test); today only `check_name` (job) and `test_name` (leaf) are stored. `stage_name` captures the middle node — the "test suite / step / stage" the leaf lives under. Fills the role `test_suite` plays in `native-analytics.md` but named generically.
- Carry over the rest of `TableRecord` (`pull_request_number`, `commit_sha`, `workflow_name`, `check_*`, `test_*`, `*_ref`/`*_repo`, `report_url`, `instance_*`, `task_url`, `test_context_raw`).

Draft DDL:

```sql
CREATE TABLE IF NOT EXISTS <db>.<slug>_checks
(
    `pull_request_number` UInt32,
    `commit_sha`          LowCardinality(String),
    `workflow_name`       LowCardinality(String),
    `check_name`          LowCardinality(String),
    `stage_name`          LowCardinality(String),      -- NEW: generic step/stage/suite
    `check_status`        LowCardinality(String),
    `check_duration_ms`   UInt64,
    `check_start_time`    DateTime,
    `test_name`           LowCardinality(String),
    `test_status`         LowCardinality(String),
    `test_duration_ms`    UInt64,
    `error_fingerprint`   String,                      -- NEW: hash of normalized failure
    `report_url`          String,
    `pull_request_url`    String,
    `commit_url`          String,
    `task_url`            String,
    `base_ref`            String,
    `base_repo`           String,
    `head_ref`            String,
    `head_repo`           String,
    `test_context_raw`    String,
    `instance_type`       LowCardinality(String),
    `instance_id`         String,
    `attributes`          JSON                         -- was `extensions`; now matches code
)
ENGINE = ReplicatedMergeTree
ORDER BY (check_start_time, check_name);
```

`TableRecord` gains `stage_name` and `error_fingerprint`; per the "new fields before `ext`" convention, `attributes` stays last.

## Rollout shape

1. `ResultExport` seam + `normalize_destinations`, refactor the three call sites to iterate exporters (`cidb` destination = today's behaviour, no functional change). Ship this first — it's inert.
2. Refined external table DDL + a `TableRecord` variant / row builder for `external_cidb`; fix the `attributes` naming.
3. S3Proxy forward route + VPC-internal listener + SG ingress; external-CIDB password in SSM; the `external_cidb` connection blob pointing at the proxy.
4. Project opt-in in `ci/settings/settings.py` + `ci/infrastructure/projects.py`; validate against real AWS before committing (infra changes stay uncommitted until confirmed).

## The decision I need before implementing

**Is the S3Proxy forward-route model (§1) the transport you want** — add a VPC-internal ClickHouse reverse-proxy route on the S3Proxy box that injects the external credential, runners stay secret-free — or did you mean the lakehouse/`s3_parquet` path, or something else? This choice drives steps 3–4 and is expensive to redo, so I'd like to confirm it before writing infra code. Everything else above I can proceed on with the defaults as written.
