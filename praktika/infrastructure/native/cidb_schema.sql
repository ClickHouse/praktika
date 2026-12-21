-- Praktika CI DB schema. Re-applied on every boot of cidb instances by the
-- bootstrap systemd unit (see user_data_cidb.sh). All statements must be
-- idempotent (CREATE ... IF NOT EXISTS / ON CLUSTER if added later).

CREATE DATABASE IF NOT EXISTS default;

-- Result-export schema (praktika/result_export.py ResultRecord). Praktika-native
-- vocabulary (job/stage/test), native status strings, run_attempt a column,
-- change_url merging pr/commit url, attributes last. See
-- docs/proposals/external-cidb-exporters.md. The external `praktika_checks`
-- table shares this schema (docs/proposals/external-cidb-setup.md).
-- NOTE: IF NOT EXISTS means a schema change needs the live table dropped/migrated.
CREATE TABLE IF NOT EXISTS default.checks
(
    `pr_number` UInt32,
    `sha` LowCardinality(String),
    `workflow_name` LowCardinality(String),
    `run_attempt` UInt32,
    `job_name` LowCardinality(String),
    `stage_name` LowCardinality(String),
    `test_name` LowCardinality(String),
    `job_status` LowCardinality(String),
    `test_status` LowCardinality(String),
    `job_duration_ms` UInt64,
    `test_duration_ms` UInt64,
    `started_at` DateTime,
    `failure_fingerprint` String,
    `raw_text` String,
    `report_url` String,
    `change_url` String,
    `base_ref` String,
    `base_repo` String,
    `head_ref` String,
    `head_repo` String,
    `instance_type` LowCardinality(String),
    `instance_id` String,
    `schema_version` UInt16,
    `attributes` JSON
)
-- Keeper path uses {shard}/{database}/{table} (not {uuid}) because the
-- {uuid} macro requires ON CLUSTER or the Replicated database engine in
-- recent ClickHouse versions; see UNKNOWN_TABLE/BAD_ARGUMENTS error from
-- 26.x. {database}/{table} are auto-set per-table and stable across recreates.
ENGINE = ReplicatedMergeTree('/clickhouse/tables/{shard}/{database}/{table}', '{replica}')
ORDER BY (started_at, job_name)
SETTINGS index_granularity = 8192;

-- Component logs (runners, orchestrators, proxies) for the `cidb` LogExport
-- destination — the same rows the S3-Parquet destination writes, so logs are
-- queryable next to `checks` and grep-able by instance_id. One row per log line.
CREATE TABLE IF NOT EXISTS default.component_logs
(
    `ts` DateTime64(3, 'UTC'),
    `component` LowCardinality(String),
    `instance_id` String,
    `source` LowCardinality(String),
    `level` LowCardinality(String),
    `message` String,
    `fields` String
)
ENGINE = ReplicatedMergeTree('/clickhouse/tables/{shard}/{database}/{table}', '{replica}')
ORDER BY (component, instance_id, ts)
TTL toDateTime(ts) + INTERVAL 90 DAY DELETE
SETTINGS index_granularity = 8192;
