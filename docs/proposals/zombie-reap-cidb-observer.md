# Control-plane observer: record network-dead-box reaps to CIDB

**Goal.** Make "a runner booted with no network and was reaped" a first-class,
queryable event in CIDB, so the fleet's zombie rate is visible next to the other
`checks`/analytics data instead of being invisible. This is the reporting
counterpart to the on-box **boot watchdog** (`praktika-boot-watchdog`, baked by
`_praktika_controller_component` in the image builder): the watchdog *remediates*
a dead box, this observer *records* that it happened.

## Why the box can't report this itself

The failure we are tracking is a box that comes up with its primary ENA NIC down
(cloud-init: `must have at least one eligible NIC`, datasource falls back to
`DataSourceNone`). Such a box has **no network for its entire life** — IMDS, IAM
credentials, SQS, the CloudWatch agent, the SSM agent, and the component
**log-exporter** are all unreachable. Concretely, the zombie's
`/var/log/praktika-controller.log` is 0 bytes and nothing ships anywhere; the
only way we read its boot logs was to snapshot and mount its root volume.

That means **none of the on-box shippers can emit this event**, including the
log-exporter's CIDB destination (`praktika_log_export=cidb`,
`infrastructure/native/log_exporter.py` `_insert_cidb`): it `upload_file`s /
inserts over the network the box does not have. Any producer of a reap event
must therefore live in the **control plane**, which has network and credentials.

## The signal to key on

The watchdog reaps by `systemctl poweroff`. A powered-off ASG instance fails the
ASG's EC2 health check and is replaced, producing an Auto Scaling activity whose
cause is of the form *"instance … was taken out of service in response to … EC2
health checks"*. This is **distinct from normal praktika scale-in**, which is
controller-initiated: the controller calls
`autoscaling:TerminateInstanceInAutoScalingGroup` with
`ShouldDecrementDesiredCapacity=True` (see `bootstrap/src/praktika_controller/
common.py` `try_scale_in_if_idle` / `terminate_if_auto_scaled`). So on a **runner
pool**, a health-check-driven termination is a reliable proxy for "a watchdog
reaped a network-dead box":

| event | cause / mechanism | classification |
|---|---|---|
| normal scale-in | controller API terminate, `DecrementDesiredCapacity=True` | not a reap |
| AMI-drift recycle | controller API terminate for replacement | not a reap |
| **watchdog reap** | `poweroff` → **EC2 health check** termination | **reap** |
| spot interruption | EC2 spot reclaim | separate (tag distinctly) |

Attribution is best-effort: the control plane cannot prove *why* the NIC was
down (that evidence dies with the box's EBS volume). "Health-check termination on
a runner ASG" is the pragmatic signal; spot interruptions should be excluded via
the EC2 termination reason so they are not miscounted as reaps.

## Approach A — EventBridge → small lambda → CIDB (recommended)

An EventBridge rule per region, matched to runner ASGs, fans the terminate event
into a tiny recorder lambda:

- **Rule 1 (primary):** source `aws.autoscaling`, detail-type *"EC2 Instance
  Terminate Successful"*, filtered to the project's runner ASG names. The detail
  carries `AutoScalingGroupName`, `EC2InstanceId`, `Cause`, and `Details`.
- **Rule 2 (optional cross-check):** source `aws.ec2`, detail-type *"EC2 Instance
  State-change Notification"*, `state=stopped`, to catch the `poweroff→stopped`
  transition before the ASG reaps it (gives a slightly earlier timestamp).

The recorder lambda classifies (`Cause` contains "health check" AND the ASG is a
runner pool AND the EC2 termination reason is not a spot interruption) and
inserts one row into CIDB using the same connection path the result exporter
already uses (`praktika.cidb.CIDB.insert_rows`; connection blob from the CIDB
SSM secret). Proposed table `runner_reaps`:

```
instance_id   String
pool          String        -- derived from the ASG name (strip project slug)
asg_name      String
region        String
project       String
reaped_at     DateTime      -- event time
launched_at   Nullable(DateTime)   -- EC2 LaunchTime, to compute dark-lifetime
reason        LowCardinality(String)  -- 'network_dead_reap' | 'health_check' | ...
cause_raw     String        -- the raw ASG Cause, for forensics
```

**Why A:** fully decoupled, event-driven (no polling), survives the
reaped box being gone, and reuses the existing CIDB insert path. Cost is
negligible (events are rare). It composes with the existing per-project infra:
the rule + lambda are declared alongside the pool-autoscaler lambda in
`infrastructure/native/`.

## Approach B — extend the pool-autoscaler lambda

The pool-autoscaler (`infrastructure/native/lambda_pool_autoscaler.py`
`lambda_handler`) already runs every ~20s with `autoscaling`, `ec2`, `s3`, `sqs`
clients and does `describe_auto_scaling_groups` per pool. It could additionally
`describe_scaling_activities` since its last run, classify health-check
terminations as reaps, and insert the CIDB rows — no new EventBridge wiring.

**Trade-off:** couples reporting into the hot scaling path (a CIDB hiccup must
never delay scale-up, so the insert has to be best-effort/isolated like the
existing `_publish_capacity_snapshot`), needs a cursor to avoid double-counting
activities across invocations, and polls where A reacts. Prefer A unless we want
to avoid adding an EventBridge rule.

## Relationship to a future control-plane reaper

The on-box watchdog is the remediation because the control plane has **no
instance-level liveness signal today** — the only heartbeat is per-job, written
to S3 only *after* a runner picks up work (`orchestrator/job_runner.py`
`_write_heartbeat_file`), so a box that never consumes a job is silent. If we
later add an instance-level "controller ready" heartbeat (e.g. the controller
writes a tiny S3 marker at `poll()`'s ready point), a control-plane reaper could
detect a silent InService box directly, `SetInstanceHealth Unhealthy` it, **and**
write the CIDB row in one place — making the watchdog a pure backstop. Until that
signal exists, keep the split: **watchdog = remediation (network-independent),
observer = reporting (control-plane)**.

## Open questions

- **Pool derivation.** Mapping ASG name → pool/label assumes the
  `<project-slug>-<pool>` convention; confirm it holds for every pool (incl.
  `-bedrock`, `pr-` variants).
- **Spot vs reap.** Spot interruptions also terminate via a non-controller path;
  rely on the EC2 termination reason (`Server.SpotInstanceTermination`) to
  exclude them rather than cause-string matching alone.
- **Retention / volume.** Reaps should be rare; if `runner_reaps` ever grows
  fast, that is itself the alert — a base-image/kernel regression, not a
  reporting problem.
