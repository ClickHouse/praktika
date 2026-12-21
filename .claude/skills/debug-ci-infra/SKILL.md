---
name: debug-ci-infra
description: Debug a praktika CI run at the infrastructure level (orchestrator + runner) by reading the box's own logs from the component-logs S3 datalake. Use when a job failed in a way that is not in the test output — a runner that died, OOMed, never heartbeated, a stuck/looping orchestrator, infra errors, "never started job", dispatch failures — and you need the controller/runner process logs, not the job log. Starts from a CI report, follows Result.ext.host (instance_id + pool) to the exact box, and reads its logs with clickhouse-local over the Tailscale S3 proxy with no AWS credentials.
disable-model-invocation: false
allowed-tools: Bash, Read, Grep, WebFetch
---

# Debug CI infra via the component-logs datalake

Every native praktika box (orchestrator, runners, the s3-proxy) ships its
process logs to an S3 Parquet datalake (`LogExport`). This skill reads those
logs to debug **infra-level** failures — the ones that are *not* in the job's
own output: a runner that died / OOMed / never heartbeated, a stuck or looping
orchestrator, dispatch failures, `never started job (no heartbeat)`, infra
errors before the job ran.

The chain is: **CI report row → `Result.ext.host` (instance_id + pool) → the
box's logs in the datalake**, queried login-free over the tailnet.

## Prerequisites

- On the **tailnet** (Tailscale up). Check: `curl -s -o /dev/null -w '%{http_code}\n' https://praktika-ci.tail983ac.ts.net/` → expect `403` (reachable).
- `clickhouse` local binary available.
- No AWS credentials needed — the proxy signs requests with its own role. (The proxy must have prefix-scoped `ListObjectsV2` enabled, ClickHouse/praktika#190.)

Defaults below are for the **praktika** project; another praktika-based project
has its own bucket / tailnet host / slug.

| thing | value |
|---|---|
| tailnet proxy | `https://praktika-ci.tail983ac.ts.net` |
| bucket | `praktika-artifacts-eu-north-1` |
| datalake prefix | `component-logs/component=<component>/date=<YYYY-MM-DD>/hour=<HH>/<instance_id>-<ms>.parquet` |
| columns | `ts, component, instance_id, source, level, message, fields` |

## Step 1 — get the box from the CI report (`ext.host`)

The report JSON is a **public** GET (no creds). For a praktika PR:

```bash
BASE=https://praktika-artifacts-eu-north-1.s3.amazonaws.com
curl -s "$BASE/PRs/<PR>/<sha>/pr/result_pr.json" -o /tmp/report.json
```

`Result.ext.host = {instance_id, pool}` (ClickHouse/praktika#189):
- **top-level** result → the **orchestrator** that ran the workflow,
- each **job row** → the **runner** that ran that job.

```bash
python3 - <<'PY'
import json
d = json.load(open('/tmp/report.json'))
h = d.get('ext', {}).get('host')
print('ORCHESTRATOR', h)                       # {instance_id, pool}
for r in d.get('results', []):
    hh = r.get('ext', {}).get('host')
    if hh:
        print('JOB', repr(r['name']), hh)      # per-runner instance_id + pool
PY
```

## Step 2 — map pool → datalake component

The datalake **component is slug-namespaced**: prepend the project slug
(`praktika-`) to `ext.host.pool`.

- runner `pool = pr-arm-2xsmall` → `component=praktika-pr-arm-2xsmall`
- orchestrator → `component=praktika-workflow-orchestrator`
- the s3-proxy is the exception → `component=s3-proxy` (no slug)

List what exists (confirms the exact component names, login-free):

```bash
PROXY=https://praktika-ci.tail983ac.ts.net; B=praktika-artifacts-eu-north-1
curl -s "$PROXY/$B/?list-type=2&prefix=component-logs/&delimiter=/" \
  | tr '<' '\n<' | grep -oE 'component=[^/]+'
```

## Step 3 — read the logs with clickhouse-local (no creds)

Point `s3()` at the proxy and glob; no AWS env needed (unset it so clickhouse
sends unsigned requests the proxy accepts):

```bash
CH=clickhouse
PROXY=https://praktika-ci.tail983ac.ts.net; B=praktika-artifacts-eu-north-1
GLOB="$PROXY/$B/component-logs/component=praktika-workflow-orchestrator/date=2026-12-20/**/*.parquet"

env -u AWS_PROFILE -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN \
  "$CH" local -q "
    SELECT ts, left(message, 120) AS msg
    FROM s3('$GLOB', 'Parquet')
    WHERE instance_id = '<instance_id from ext.host>' AND message != ''
    ORDER BY ts LIMIT 200"
```

Narrow the glob by `date=`/`hour=` to the run's window — the orchestrator pool
is large, and a full-component glob scans thousands of files.

### Recipes

```sql
-- Orchestrator decisions for one workflow run (KICK/PICK/DEAD/RERUN/CANCEL…)
SELECT ts, message FROM s3('<orchestrator glob>','Parquet')
WHERE instance_id = '<orch instance>' AND message LIKE '%PR#<PR>%' ORDER BY ts;

-- Why a runner died: everything that box logged near the end
SELECT ts, level, message FROM s3('<runner glob for praktika-<pool>>','Parquet')
WHERE instance_id = '<runner instance>' ORDER BY ts DESC LIMIT 300;

-- Fleet-wide hunt when you don't have an instance_id yet (one pool, one day)
SELECT instance_id, count() FROM s3('<pool glob>','Parquet')
WHERE message ILIKE '%out of memory%' GROUP BY instance_id;
```

## Gotchas

- **`ts` is the ship (flush) time for plaintext logs, not the event time.** The
  real timestamp and level are embedded in `message`
  (`2026-12-20 12:16:39 [i-abc] INFO …`). Filter/sort on `message` for event
  order; `level` is empty for controller/runner plaintext (populated only for
  JSON sources like the proxy access log).
- **Prepend the slug** (`praktika-`) to `ext.host.pool` to get the component —
  `ext.host.pool` is the un-namespaced pool name.
- **Orchestrator pool scales to 0**, so a workflow's orchestrator instance_id is
  specific to that run; always pin the `instance_id` from the top-level
  `ext.host`, not just the component.
- **No tailnet / #190 not deployed** → listing 403s and the glob finds nothing.
  Fallback: `ci/scripts/query_component_logs.py` reads the same datalake
  directly with boto3 + chdb (needs AWS creds for the artifact-bucket account).
- CloudWatch has the same controller/runner streams
  (`/<slug>/praktika-controller`) if you have AWS console access and prefer it.
