# External CIDB — manual setup runbook

One-time, **manual** setup to point a project's result export at a shared external
ClickHouse. This is run by a human with admin access to the external DB — it is
intentionally **not** part of praktika's automated provisioning (`cidb_schema.sql` /
`CIDBCluster` cover the internal cluster only). Design context: `external-cidb-exporters.md`.

Per project you create: one table `<slug>_checks` (e.g. `praktika_checks`) and, if the
project writes with its own identity, one INSERT-only user. Several projects share the
same DB by using distinct `<slug>_checks` tables.

## 1. Table — `praktika_checks`

Refined schema (see §3 of the design doc). Use `ReplicatedMergeTree` on a self-managed
cluster; on ClickHouse Cloud drop the engine args / use `SharedMergeTree` (Cloud rewrites
`MergeTree` family automatically).

```sql
CREATE TABLE IF NOT EXISTS praktika_checks
(
    `pr_number`            UInt32,
    `sha`                  LowCardinality(String),
    `workflow_name`        LowCardinality(String),
    `run_attempt`          UInt32,
    `job_name`             LowCardinality(String),
    `stage_name`           LowCardinality(String),
    `test_name`            LowCardinality(String),
    `job_status`           LowCardinality(String),
    `test_status`          LowCardinality(String),
    `job_duration_ms`      UInt64,
    `test_duration_ms`     UInt64,
    `started_at`           DateTime,
    `failure_fingerprint`  String,
    `raw_text`             String,
    `report_url`           String,
    `pr_url`               String,
    `commit_url`           String,
    `base_ref`             String,
    `base_repo`            String,
    `head_ref`             String,
    `head_repo`            String,
    `instance_type`        LowCardinality(String),
    `instance_id`          String,
    `schema_version`       UInt16,
    `attributes`           JSON
)
ENGINE = ReplicatedMergeTree
ORDER BY (started_at, job_name);
```

Notes:
- `job_status` / `test_status` carry praktika-native strings (`OK`/`FAIL`/`ERROR`/`SKIPPED`/…).
- `attributes` is a flat JSON metrics map: `host_*` on job rows, `pipeline_*`/`storage_*`/`compute_*`
  on the single workflow-usage row (that row has empty `*_status`). `run_attempt` is a real column.
- The workflow-usage row goes into this same table (it's an ordinary row), so no second table is needed.
- Another project shares this DB by creating `amber_checks`, `<slug>_checks`, … with the same DDL.

## 2. Insert user

A dedicated, INSERT-only user for this project's exporter. Choose one of:

**2a. Password auth (used in *direct* mode, and by the proxy in *proxy* mode).**

```sql
CREATE USER IF NOT EXISTS praktika_writer IDENTIFIED BY '<STRONG_PASSWORD>';
GRANT INSERT ON praktika_checks TO praktika_writer;
-- optional, only if the stats-link UI reads this table:
-- GRANT SELECT ON praktika_checks TO praktika_writer;
```

Keep the grant scoped to the one table so a shared DB stays isolated per project.

**2b. (optional) read-only user** for dashboards / the test-case stats links, if you
expose them off the external table:

```sql
CREATE USER IF NOT EXISTS praktika_reader IDENTIFIED BY '<STRONG_PASSWORD>';
GRANT SELECT ON praktika_checks TO praktika_reader;
```

## 3. Wiring the insert path (filled when creds arrive)

The exporter reads one JSON connection blob `{"url", "user", "password"}` (same shape as
the internal CIDB secret). Two modes:

### Proxy mode (default, passwordless for runners)
- The **external** blob — `{"url":"https://<external-ch-host>:8443","user":"praktika_writer","password":"<pw>"}` —
  lives in an SSM param readable **only by the S3Proxy instance role**. `<<TODO: fill when you send creds>>`.
- The S3Proxy gains a ClickHouse forward route (VPC-internal listener, SG ingress from the runner SG) that
  injects those `X-ClickHouse-User`/`X-ClickHouse-Key` headers and forwards the `INSERT … FORMAT JSONEachRow`.
- The **runner** blob points at the proxy with **no** secret:
  `{"url":"http://<proxy-private-ip-or-dns>:<port>/external-cidb","user":null,"password":null}`.

### Direct mode (opt-in, runners hold the secret)
- The **runner** blob is the external blob itself (carries `praktika_writer` + password), delivered via the
  normal per-project SSM secret path. No proxy involved.

Project opt-in (once the exporter framework lands): set the `external_cidb` destination + its table
(`praktika_checks`) and connection-secret name in `ci/settings/settings.py` — see the design doc's rollout.

### Smoke test

```bash
# proxy mode: from a runner / the proxy's VPC, unsigned, no AWS/CH creds on the caller
curl -sS -X POST 'http://<proxy>:<port>/external-cidb?query=INSERT%20INTO%20praktika_checks%20FORMAT%20JSONEachRow' \
  --data-binary '{"workflow_name":"smoke","job_name":"ping","started_at":"2026-01-01 00:00:00"}'

# direct mode: against the external host with the writer creds
echo '{"workflow_name":"smoke","job_name":"ping","started_at":"2026-01-01 00:00:00"}' | \
  curl -sS -X POST 'https://<external-ch-host>:8443/?query=INSERT%20INTO%20praktika_checks%20FORMAT%20JSONEachRow' \
  -H 'X-ClickHouse-User: praktika_writer' -H 'X-ClickHouse-Key: <pw>' --data-binary @-

# verify
# SELECT count() FROM praktika_checks WHERE job_name = 'ping';
```
