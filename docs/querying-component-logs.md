# Querying component logs with `clickhouse-local`

Native component instances (runners, orchestrators, the s3/docker proxy) ship
their logs to the artifact-bucket **datalake** as partitioned Parquet (see
[`logging.md`](logging.md)). You can query them straight from S3 with
`clickhouse-local` — no download, no server, full ClickHouse SQL,
**grep-able by `instance_id`**.

> Prefer Python? There's a ready-made helper + notebook:
> [`ci/scripts/query_component_logs.py`](../ci/scripts/query_component_logs.py) and
> [`ci/scripts/component_logs_examples.ipynb`](../ci/scripts/component_logs_examples.ipynb).

## Layout & columns

```
s3://praktika-artifacts-eu-north-1/component-logs/
  component=<pool>/date=<YYYY-MM-DD>/hour=<HH>/<instance>-<ms>.parquet
```

| column | type | notes |
|---|---|---|
| `ts` | DateTime64(3, UTC) | **flush time** for plaintext runner logs; event time for JSON proxy logs |
| `component` | String | pool name, e.g. `praktika-pr-arm-2xsmall` (also an s3 partition) |
| `instance_id` | String | the EC2 id (also in the object key) |
| `source` | String | log file path on the box |
| `level` | String | populated for JSON proxy logs; empty for plaintext runner logs |
| `message` | String | the log line (runner lines embed `… [i-…] LEVEL …`) |
| `fields` | String | the raw line as JSON/text (nothing is lost) |

## Setup

```bash
# clickhouse-local (standalone, no server)
curl https://clickhouse.com/ | sh        # or: brew install clickhouse

# AWS creds for the artifact-bucket account (SSO session token included)
eval "$(aws configure export-credentials --profile Box --format env)"
```

Define the S3 source once as a shell variable so queries stay short. The 4-key
`s3(url, key, secret, token, format)` form is required for SSO temp creds:

```bash
URL='https://praktika-artifacts-eu-north-1.s3.eu-north-1.amazonaws.com/component-logs/**/*.parquet'
LOGS="s3('$URL','$AWS_ACCESS_KEY_ID','$AWS_SECRET_ACCESS_KEY','$AWS_SESSION_TOKEN','Parquet')"
```

Then every query is `clickhouse local -q "… FROM $LOGS …"`.

> If you get `Cannot lock file … Another server instance … is already running`,
> you have a persistent clickhouse-local data dir in use — add a throwaway path:
> `clickhouse local --path /tmp/chl -q "…"` (add `--path /tmp/chl` to the commands below).

> The `**` glob scans the whole dataset (needs `ListBucket`, which your in-account
> creds have). To go faster/cheaper, **narrow the partition in the URL** —
> `…/component=praktika-pr-arm-2xsmall/date=2026-12-16/**/*.parquet` — see the last
> section.

## Web UI (`/play`) — browser SQL over clickhouse-local

`clickhouse-local` can serve its HTTP interface, which includes the built-in
**`/play`** query UI — so you get a browser SQL console over the datalake, no
server install.

```bash
# export creds FIRST so the long-running server process inherits them
eval "$(aws configure export-credentials --profile Box --format env)"

# start clickhouse-local with the HTTP listener; keep this terminal open
clickhouse local --listen_host 127.0.0.1 --http_port 8123 --path /tmp/chl
```
At the `:)` prompt, turn the listener on and leave the session running:
```sql
SYSTEM START LISTEN HTTP;
```
Then open **http://localhost:8123/play** in your browser.

Because the server inherited your AWS env creds, queries in `/play` need **no
inline keys** — just use `s3(url, 'Parquet')`. To keep queries short, make a view
once (in the `:)` prompt or `/play`):
```sql
CREATE VIEW logs AS SELECT * FROM
  s3('https://praktika-artifacts-eu-north-1.s3.eu-north-1.amazonaws.com/component-logs/**/*.parquet','Parquet');

-- now in /play:
SELECT component, count() FROM logs GROUP BY component ORDER BY 2 DESC;
SELECT ts, message FROM logs WHERE instance_id = 'i-038cbbbde658b6673' ORDER BY ts;
```
Notes: SSO creds expire — when s3 queries start 403'ing, stop the server,
re-run the `eval …export-credentials…`, and relaunch. The `--path` is required
if you hit the data-dir lock (see below). For a persistent, multi-user setup use a
real `clickhouse-server` instead (same `/play` at `:8123/play`).

## Queries

### Overview — how much each pool is logging

```bash
clickhouse local -q "
SELECT component, count() AS lines, uniq(instance_id) AS hosts, max(ts) AS latest
FROM $LOGS GROUP BY component ORDER BY lines DESC"
```

### Grep by `instance_id` (the headline use case)

```bash
clickhouse local -q "
SELECT ts, message FROM $LOGS
WHERE instance_id = 'i-038cbbbde658b6673' ORDER BY ts"
```

### Full-text search across the whole fleet

```bash
clickhouse local -q "
SELECT ts, component, instance_id, message FROM $LOGS
WHERE message ILIKE '%out of memory%' ORDER BY ts DESC LIMIT 50"
```

### One pool, recent lines

```bash
clickhouse local -q "
SELECT ts, instance_id, message FROM $LOGS
WHERE component = 'praktika-pr-arm-2xsmall' ORDER BY ts DESC LIMIT 40"
```

### Errors / warnings (matches both JSON `level` and the level embedded in plaintext)

```bash
clickhouse local -q "
SELECT ts, component, instance_id, message FROM $LOGS
WHERE level IN ('ERROR','WARNING') OR message LIKE '% ERROR %' OR message LIKE '% WARNING %'
ORDER BY ts DESC LIMIT 50"
```

### Top talkers — which instances log the most

```bash
clickhouse local -q "
SELECT instance_id, any(component) AS pool, count() AS lines,
       min(ts) AS first_seen, max(ts) AS last_seen
FROM $LOGS GROUP BY instance_id ORDER BY lines DESC LIMIT 20"
```

### Time window

```bash
clickhouse local -q "
SELECT ts, component, instance_id, message FROM $LOGS
WHERE ts >= now() - INTERVAL 6 HOUR ORDER BY ts DESC LIMIT 100"
```

### Pull a field out of the JSON proxy logs

```bash
clickhouse local -q "
SELECT ts,
       JSONExtractInt(fields,'status')            AS status,
       JSONExtractString(fields,'request','uri')  AS uri
FROM $LOGS WHERE component = 's3-proxy' ORDER BY ts DESC LIMIT 50"
```

### Narrowed partition (fast / cheap)

Point the URL at a specific `component=`/`date=` so only those objects are read:

```bash
URL='https://praktika-artifacts-eu-north-1.s3.eu-north-1.amazonaws.com/component-logs/component=praktika-arm-2xsmall/date=2026-12-16/**/*.parquet'
LOGS="s3('$URL','$AWS_ACCESS_KEY_ID','$AWS_SECRET_ACCESS_KEY','$AWS_SESSION_TOKEN','Parquet')"
clickhouse local -q "SELECT count(), uniq(instance_id) FROM $LOGS"
```

## Offline: download a slice, query local files

No creds in the query — just read the files with `file()`:

```bash
aws s3 cp --recursive \
  s3://praktika-artifacts-eu-north-1/component-logs/component=praktika-arm-2xsmall/date=2026-12-16/ ./logs/
clickhouse local -q "
SELECT ts, instance_id, message
FROM file('logs/**/*.parquet', 'Parquet') ORDER BY ts LIMIT 50"
```

## Notes

- **Output format:** append `FORMAT JSONEachRow` / `CSVWithNames` / `Vertical` to any
  query, or pass `--format`. Default terminal output is `PrettyCompact`.
- **`ts` is flush time for runner logs.** The precise event time + level are embedded
  in `message` (`2026-… [i-…] INFO …`); that's why the error query matches `message`
  too. Proxy logs are JSON, so their `ts`/`level` are exact.
- **Best-effort.** A retry can re-ship a window (duplicate rows), and the byte-offset
  cursor can drop a little around log rotation or a terminating instance's last window —
  `DISTINCT`/`GROUP BY` and accept small gaps at query time.
- Same `s3(...)`/SQL works identically in **chDB** (`chdb.query(...)`) and the
  ClickHouse server — only the invocation differs.
```
