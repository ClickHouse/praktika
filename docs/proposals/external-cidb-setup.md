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
    `change_url`           String,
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

A dedicated, INSERT-only user per project, scoped to that project's one table — least
privilege, and what keeps a shared DB isolated (`praktika_writer` can't touch `amber_checks`).

```sql
CREATE USER IF NOT EXISTS praktika_writer
  IDENTIFIED WITH sha256_password BY '<STRONG_PASSWORD>'
  -- lock to where inserts actually originate:
  --   proxy mode  -> the S3Proxy egress IP/CIDR
  --   direct mode -> the VPC NAT egress CIDR
  -- On ClickHouse Cloud, set the IP Access List on the service and use HOST ANY instead.
  HOST IP '<proxy_or_nat_egress_cidr>';

GRANT INSERT ON praktika_checks TO praktika_writer;   -- the ONLY grant
```

Rules:
- Grant **only** `INSERT` on the one table. No `SELECT`/`CREATE`/`ALTER`/`DROP`, never `WITH GRANT OPTION`, never `GRANT ... ON *.*`.
- **Do not put the writer in a `readonly` profile.** `readonly=1` blocks `INSERT`; `readonly=2`
  allows DML but forbids the per-query settings the exporter sends (`date_time_input_format=best_effort`,
  `send_logs_level=warning`) → the insert is rejected. Least privilege here comes from the grant, not `readonly`.

Optional hardening:
- Quota to contain a runaway runner:
  `CREATE QUOTA praktika_writer_q FOR INTERVAL 1 hour MAX query_inserts = 100000, errors = 1000 TO praktika_writer;`
- Settings profile capping `max_memory_usage` / `max_execution_time`.
- **TLS client-cert auth** instead of a password (`IDENTIFIED WITH ssl_certificate CN 'praktika-proxy'`) —
  attractive in proxy mode: no shared secret at all, the proxy presents a cert. More setup; password is the default.

**Read-only user** — the proxy injects this one for **tailnet** requests (dashboards / ad-hoc queries),
while `praktika_writer` is injected only for VPC/SG requests (see §3). A `readonly` profile is fine here:

```sql
CREATE USER IF NOT EXISTS praktika_reader IDENTIFIED WITH sha256_password BY '<STRONG_PASSWORD>';
GRANT SELECT ON praktika_checks TO praktika_reader;
-- optionally grant SELECT on all <slug>_checks for a shared analytics reader.
```

## 3. Wiring the insert path (filled when creds arrive)

The exporter reads one JSON connection blob `{"url", "user", "password"}` (same shape as
the internal CIDB secret). Two modes:

### Direct mode as wired for praktika (today)
- The external connection blob is in SSM as `praktika-cidb-external-connection` (SecureString):
  `{"url":"https://xy8c38q4lw.us-east-2.aws.clickhouse-staging.com","user":"praktika_writer","password":"<set-me>"}`.
  The password is currently a `TBD` placeholder — set the real one with
  `aws ssm put-parameter --name praktika-cidb-external-connection --type SecureString --overwrite --value '<blob>'`.
- The staging DB still needs the `praktika_checks` table + the `praktika_writer` user (§1/§2 above).
- `ci/settings/settings.py` fans out to it via `ResultExport(EXTERNAL_CIDB, secret="praktika-cidb-external-connection", database="default", table="praktika_checks")`.
- Export is best-effort, so until the password/table are set the external insert just logs a warning.

### Proxy mode (passwordless for runners) — read via tailnet, write via SG
- The proxy holds **two** external blobs in SSM, readable **only by the S3Proxy instance role**
  (`<<TODO: fill when you send creds>>`):
  - writer `{"url":"https://<external-ch-host>:8443","user":"praktika_writer","password":"<pw>"}`
  - reader `{"url":"https://<external-ch-host>:8443","user":"praktika_reader","password":"<pw>"}`
- The S3Proxy runs **two** ClickHouse forward routes that both forward `INSERT`/`SELECT … FORMAT …`
  to the external host, injecting `X-ClickHouse-User`/`X-ClickHouse-Key`, but choosing the user by ingress:
  - **tailnet site** (`tailscale serve :443`) → injects **reader** (SELECT-only).
  - **VPC-internal site** (private IP, SG ingress from the runner SG) → injects **writer** (INSERT-only).
- The **runner** blob points at the VPC site with **no** secret:
  `{"url":"http://<proxy-private-ip-or-dns>:<port>/external-cidb","user":null,"password":null}`.

### Direct mode (opt-in, runners hold the secret)
- The **runner** blob is the external blob itself (carries `praktika_writer` + password), delivered via the
  normal per-project SSM secret path. No proxy involved.

Project opt-in — add the destination to `Settings.RESULT_EXPORT` in `ci/settings/settings.py`:

```python
from praktika.result_export import ResultExport, CIDB, EXTERNAL_CIDB

RESULT_EXPORT = [
    ResultExport(CIDB),  # keep writing the internal CIDB
    ResultExport(EXTERNAL_CIDB, secret="<ssm-param-name>",
                 database="default", table="praktika_checks"),
]
```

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
