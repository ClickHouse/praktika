# Praktika instance logging & CloudWatch

This document describes how logs from praktika controller/runner EC2 instances
reach CloudWatch, and the opt-in **system-log streamer** that captures why the
controller process can be killed without leaving a trace in its own log (e.g.
an OOM kill).

All of the wiring below is baked into the AMI at build time by the project's
`ci/infrastructure/image_builder.py` (scaffolded from
[`praktika/_templates/project_image_builder.py.tmpl`](../praktika/_templates/project_image_builder.py.tmpl)).
Changing it requires an image rebuild, not just a redeploy of `user_data`.

## What ships to CloudWatch

At boot, `user_data` runs the baked `praktika-configure-cloudwatch-agent`
script, which writes `/etc/praktika/amazon-cloudwatch-agent.json` and then the
CloudWatch agent tails the files listed there. Log groups are named from the
`praktika_project_slug` instance tag; the stream is the instance id.

| File | Log group | Always shipping? |
|---|---|---|
| `/var/log/praktika-controller.log` | `/{slug}/praktika-controller` | Yes — the controller's own stdout/stderr |
| `/var/log/praktika-system.log` | `/{slug}/praktika-system` | Only when the streamer is activated (see below) |

The `praktika-controller.service` systemd unit redirects the controller's
stdout/stderr to `/var/log/praktika-controller.log`. That covers everything the
controller logs itself — but **not** the reason it dies when something external
kills it.

## The system-log streamer (kernel / OOM / systemd-kill evidence)

When the OS OOM-killer (or systemd, or `systemd-oomd`) kills the controller,
the evidence is written to the **systemd journal by the kernel and by PID 1** —
never by the controller, which cannot log its own `SIGKILL`. The CloudWatch
agent only tails files, not the journal, so that evidence never leaves the box.

To capture it, the image bakes:

- **`/usr/local/bin/praktika-system-log-stream`** — a small script that runs
  `journalctl --follow`, filtered to exactly the kill/OOM signal and nothing
  else:
  - `_TRANSPORT=kernel` — the kernel OOM killer ("Out of memory: Killed process …")
  - `_PID=1` — systemd manager notices ("Main process exited, code=killed, status=9/KILL", "killed by the OOM killer")
  - `_COMM=systemd-oomd` — userspace OOM daemon (Ubuntu)
  - `UNIT=` / `_SYSTEMD_UNIT=praktika-controller.service` — anything systemd logs about, or the controller's cgroup emits under, the unit

  It uses `--cursor-file` so it resumes cleanly across restarts. The filter keeps
  volume tiny — this is not a full-journal firehose.
- **`praktika-system-logs.service`** — a `Restart=always` systemd unit that runs
  the script and appends to `/var/log/praktika-system.log`.
- The `/var/log/praktika-system.log` entry in the CloudWatch collect list.

All three are baked into **every** image. The unit is **not** enabled at build
time — it stays off until a pool opts in. When off, the streamer never runs,
the file stays empty, and no CloudWatch stream is created, so there is no cost.

## Activation: the `praktika_system_logs` instance tag

Activation is per-pool at boot, driven by the `praktika_system_logs` instance
tag. The `praktika-configure-cloudwatch-agent` script reads it via IMDS and:

- truthy (`1`/`true`/`yes`/`on`/`enabled`) → `systemctl enable --now praktika-system-logs`
- anything else / absent → `systemctl disable --now praktika-system-logs`

No `user_data` change is needed — the configure script is already invoked at
boot on every instance.

### Turning it on for a pool

Set `ext["system_logs"]` on the pool config; this adds the
`praktika_system_logs` tag to the launch template and ASG:

```python
RunnerPool(
    name="arm-small",
    instance_type="m8g.2xlarge",
    ...,
    ext={"system_logs": True},
)

OrchestratorPool(
    instance_type="t4g.small",
    size=1,
    max_size=1,
    ext={"system_logs": True},
)
```

Instances launched after the change (or replaced instances) will start the
streamer at boot. Because activation is a tag read at boot — not baked into the
image — flipping it does **not** require an AMI rebuild.

## Investigating a suspected OOM / silent restart

1. Confirm the pool has `ext["system_logs"]` set (otherwise the trace was not
   being collected at the time — enable it for future incidents).
2. Look at the `/{slug}/praktika-system` log group, stream = instance id, around
   the restart time. OOM kills show up as kernel `Out of memory: Killed process`
   lines and/or systemd `code=killed, status=9/KILL`.
3. Cross-reference `/{slug}/praktika-controller` for the same instance/time to
   see what the controller was doing right before it was killed.

See also the runner-instance boot-failure diagnostics in the repo root
[`CLAUDE.md`](../CLAUDE.md).

## Datalake log shipper (chDB → Parquet on S3)

Alongside CloudWatch, instances can ship the same log files to the **artifact
bucket as partitioned Parquet**, so logs are SQL-queryable with the same engine
as the CI DB and **grep-able by `instance_id`** across the whole fleet at once
(CloudWatch forces you into one per-instance stream at a time). This is the
pluggable `LogExport` mechanism (`praktika.infrastructure.native.log_export`): a
small on-box shipper (`log_exporter`) tails the files since a persisted offset,
parses them, writes Parquet with chDB, and uploads to
`s3://<artifact-bucket>/component-logs/component=<pool>/date=<d>/hour=<h>/<instance>-<ms>.parquet`.

Like the system-log streamer it is **baked into every image** (the shipper +
chDB live in a dedicated exporter venv, isolated from the job base venv; the
`praktika-log-exporter.service`/`.timer` are baked) and **tag-activated at boot**
by the
`praktika-configure-cloudwatch-agent` script via the `praktika_log_export`
instance tag. It ships `/var/log/praktika-controller.log` (+
`/var/log/praktika-system.log`) and runs **alongside** the CloudWatch streams,
not instead of them. Objects expire with the bucket's `retention_days`
(`component-logs/` is in `RETENTION_PREFIXES`).

### Turning it on for a pool

Set `ext["log_export"]` on the pool config. The value picks the **destination**:

```python
RunnerPool(name="arm-small", ..., ext={"log_export": True})     # "s3_parquet" (default)
RunnerPool(name="arm-small", ..., ext={"log_export": "cidb"})   # insert into the CIDB ClickHouse
```

- `True` / `"s3_parquet"` — Parquet to the artifact bucket (`s3:PutObject` on
  `component-logs/`), queried per [`querying-component-logs.md`](querying-component-logs.md).
- `"cidb"` — HTTP-insert into the CIDB cluster's `component_logs` table (next to
  `checks`), using the `SECRET_CI_DB_CONNECTION` secret runners already hold. Query
  it in the CIDB ClickHouse: `SELECT … FROM component_logs WHERE instance_id=…`.
  The table is in `cidb_schema.sql` (applied on the CIDB cluster's next boot).

Changing the destination/files lives in the image recipe + instance tags, so it
needs an **AMI rebuild**; the exporter unit itself is baked once.

### Querying

```sql
-- everything a given instance logged
SELECT ts, level, message FROM s3(
  'https://<bucket>.s3.<region>.amazonaws.com/component-logs/**/*.parquet', 'Parquet')
WHERE instance_id = 'i-0123…' ORDER BY ts;
```

`instance_id` is a column **and** in the S3 key path, so a key-prefix listing or
a `WHERE instance_id=…` both work. Shipping is **best-effort** (fine for
operational logs): a retry can re-ship a window (duplicates), and the byte-offset
cursor can drop a small amount around log rotation or a terminating instance's
last (≤ flush-interval) window. Accept/dedupe at query time.

The destination is the project **artifact bucket**. For the praktika project that
bucket is public-read, so these logs (incl. the proxy's `/term` audit records)
are world-retrievable *by exact key* — there is no public `ListBucket` and keys
embed the non-public instance-id + a millisecond stamp, so they are not
enumerable or guessable. This is an **accepted** exposure for non-sensitive CI
logs; point `s3_bucket` at a private bucket if a project needs it closed.

## Known limitations

- **Growth / rotation.** `/var/log/praktika-system.log` (like
  `/var/log/praktika-controller.log`) is append-only with no `logrotate` entry.
  Volume is low given the journal filter, but long-lived instances would
  benefit from rotation.
- **Pool-scoped, not workflow-scoped.** The log group is derived from the
  per-instance `praktika_project_slug` tag, and instances are reused across
  workflows, so system logs cannot be separated per pipeline. A per-pipeline
  toggle would be a larger structural change (the host controller does not read
  `Workflow.Config`).
