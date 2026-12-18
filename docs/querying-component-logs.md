# Querying component logs

Native components export their logs to the artifact bucket as Parquet
(see [`logging.md`](logging.md)). Query them straight from S3 with
`clickhouse-local` — **grep-able by `instance_id`**.

## Setup

```bash
curl https://clickhouse.com/ | sh                                   # clickhouse-local
eval "$(aws configure export-credentials --profile Box --format env)"   # S3 creds

URL='https://praktika-artifacts-eu-north-1.s3.eu-north-1.amazonaws.com/component-logs/**/*.parquet'
LOGS="s3('$URL','$AWS_ACCESS_KEY_ID','$AWS_SECRET_ACCESS_KEY','$AWS_SESSION_TOKEN','Parquet')"
```

Columns: `ts`, `component` (pool), `instance_id`, `source`, `level`, `message`, `fields`.

## Examples

```bash
# what each pool is logging
clickhouse local -q "SELECT component, count() FROM $LOGS GROUP BY component ORDER BY 2 DESC"

# everything one instance logged
clickhouse local -q "SELECT ts, message FROM $LOGS WHERE instance_id='i-038cbbbde658b6673' ORDER BY ts"

# search across the fleet
clickhouse local -q "SELECT ts, component, instance_id, message FROM $LOGS WHERE message ILIKE '%error%' ORDER BY ts DESC LIMIT 50"
```

Narrow the partition in the `URL` (`.../component=<pool>/date=<YYYY-MM-DD>/**/*.parquet`)
to scan less. Shipping is best-effort; see [`logging.md`](logging.md) for the
semantics and the (public-bucket) exposure note.
