# GCP RunnerPool (cross-cloud, AWS-queue-backed)

**Status:** proposal · **Scope:** first step, many limitations accepted

## Goal

Run a Praktika job runner on a **Google Compute Engine (GCE) VM** so a workflow can
target `runs_on: [<gcp-pool>]` and have the job execute in GCP — mirroring the
fixed-instance self-hosted runner that `../clickhouse-operator` runs on GCP today.

First step is deliberately small:

- **Fixed pool size** (e.g. 1 instance), delivered as a **Managed Instance Group
  (MIG)** with a static target size. No autoscaling yet — but MIG is chosen
  specifically so **queue-depth autoscaling slots in later** by swapping the fixed
  target size for an autoscaler, with no change to the runner or deploy model.
- **No Image Builder / AMI** — everything is installed at boot from a startup
  script (GCP's `user_data` equivalent).
- **Keep the control plane on AWS.** The dispatch queue stays on **SQS**, and all
  run state stays on **S3**, exactly as today. The GCP VM reaches both over the
  public AWS endpoints with SigV4.
- **Keyless AWS auth** via Workload Identity Federation (no long-lived keys).
- Deploy it **transparently** through `python -m praktika infra --deploy`, the same
  command used for AWS pools, driving GCP through the **`google-cloud-*` SDK**.

## Shape: a separate `GCPCloudInfrastructure.Config`

Each cloud is its **own isolated, independently-deployable config object**, not a
flag threaded through the AWS-shaped `CloudInfrastructure`. The two configs stay
**fully independent for this first step** — no shared base class. They only agree on
a **duck-typed method contract** (`deploy()`, `verify()`, `plan()`, `destroy()`) so
the CLI can drive either one uniformly. A common base is deferred until a second
shared surface actually appears, rather than forcing AWS's shape onto GCP now.

We add a sibling:

```python
# praktika/infrastructure/gcp/cloud.py
class GCPCloudInfrastructure:
    @dataclass
    class Config:
        project: str
        region: str
        runner_pools: List[GCPRunnerPool] = field(default_factory=list)
        # … GCP-native resources accrue here as features grow …

        def deploy(self, ...): ...     # same contract as CloudInfrastructure.Config
        def plan(self, ...): ...
```

Why a separate object rather than one `RunnerPool` with a `cloud` field:

- **GCP's model will diverge.** `CloudInfrastructure.Config` is a flat list of
  AWS-typed resources (`launch_templates`, `autoscaling_groups`, `vpcs`,
  `image_builders`, `dedicated_hosts`, lambdas…). As GCP grows (networks, images,
  autoscalers, its own proxies) it wants GCP-typed resources, not AWS ones bent to
  fit. Forking `__post_init__` and every resource module on a `cloud` flag would
  slowly turn each AWS class into a two-headed conditional.
- **Isolated blast radius.** A GCP config deploys and destroys on its own
  (`--cloud gcp`); it can't perturb the AWS deploy graph, and vice versa.
- **Clear ownership.** Everything a GCP runner needs — including the AWS-side pieces
  that exist *only* to serve it (its SQS queue, its WIF-trusted IAM role, the AWS
  OIDC provider) — is owned by the GCP config and provisioned by its `.deploy()`.
  The AWS orchestrator never references the GCP config; it reaches the queue purely
  by the `runs_on`-label convention.

What is **shared** (extracted into provider-neutral helpers, imported by both):

- the `RunnerAccess` **IAM policy document** builder (today baked into
  `RunnerPool.__post_init__`) — one source of truth for runner grants;
- `SQSQueue.Config` and the thin boto3 helpers (`aws_client`, `iam_scope`);
- the access-grant field set (`allowed_s3_prefixes`, `allow_all_*`,
  `ext["iam_statements"]`, …), via a small shared base or mixin that both the AWS
  `RunnerPool` and the new `GCPRunnerPool` embed.

So `GCPRunnerPool` is a GCP-native pool type (service account + instance template +
MIG + its SQS queue + WIF role), living inside `GCPCloudInfrastructure`, that reuses
the shared access/queue/policy plumbing but owns its own compute and auth model.

## Key insight: keep the queue and state on AWS

The orchestrator is the **only** producer of job messages, it lives on AWS, and job
results already flow back through **S3** (`job-data/<run_id>/<job>/final.json`,
heartbeats), not through the queue. So the queue is a one-way, AWS-owned dispatch
channel. Replacing it with Pub/Sub would force a dual-backend dispatcher in the
orchestrator and a second result path, buying nothing for a single fixed pool.

Therefore: **the GCP pool reuses the existing SQS queue and S3 layout unchanged.**
The runner just needs AWS credentials. Everything else — queue routing by
`runs_on` label, the control-plane/data-plane S3 prefix split (`runs/` read-only
vs `job-data/` read-write), the `praktika-controller` poll loop — carries over
verbatim.

What actually changes, and only that:

| Concern | AWS pool (today) | GCP pool (this proposal) |
|---|---|---|
| Compute | EC2 + ASG + LaunchTemplate | **GCE MIG**, fixed target size |
| Image | baked AMI (Image Builder) | stock Ubuntu image + install-at-boot startup script |
| Dispatch queue | SQS | **same SQS queue** (reused) |
| Run state | S3 | **same S3** (reused) |
| AWS auth | EC2 instance profile (IMDS) | VM service account → AWS via **Workload Identity Federation** (keyless) |
| Controller config | instance tags via IMDS | plain **env vars** in the startup script |
| Scale-in / AMI-recycle | self-terminate on idle | disabled (fixed pool) |

## Architecture

```
                 AWS                                   GCP
  ┌───────────────────────────────┐        ┌────────────────────────────┐
  │ Orchestrator (ROLE_WORKFLOW)  │        │  GCE MIG (fixed size)      │
  │   sqs.send_message(job_task) ─┼──────► │  praktika-controller       │
  │                               │  SQS   │   ROLE_RUNNER              │
  │ S3 artifact bucket            │ ◄──────┼─  poll + run job           │
  │   runs/<id>/…    (read-only)  │  S3    │   write job-data/<id>/…    │
  │   job-data/<id>/… (rw)        │        │                            │
  └───────────────────────────────┘        │  auth: WIF → AWS STS       │
                                           └────────────────────────────┘
```

1. `python -m praktika infra --deploy --cloud gcp` runs the GCP config's `.deploy()`,
   which provisions **everything the GCP pool needs, on both sides**:
   - **AWS-side deps** (via boto3, reusing the shared helpers): the **SQS queue**
     (name == `runs_on` label) + DLQ, an **AWS OIDC identity provider** for GCP, and
     a **WIF-trusted IAM role** carrying the shared `RunnerAccess` policy (SQS
     receive/delete on the one queue; S3 object/list scoped to the project prefixes;
     no `sqs:SendMessage`).
   - **GCP-side** (via the `google-cloud-*` SDK): a **service account**, a **MIG**
     (fixed target size) whose instance template carries a `startup-script` that
     installs and launches the controller.
2. Each VM boots, the startup script installs Python + the `praktika_controller`
   wheel + AWS CLI + git/docker, writes the AWS **web-identity** credential config
   (keyless), exports `PRAKTIKA_CLOUD=gcp`, `PRAKTIKA_CONTROLLER_ROLE=job_runner`,
   `PRAKTIKA_CONTROLLER_QUEUE=<queue>`, `AWS_REGION`, `S3_ARTIFACT_BUCKET`, and starts
   `praktika-controller`.
3. The controller long-polls the SQS queue, clones, runs the job, writes
   `job-data/<run_id>/<job>/final.json` and heartbeats to S3. The orchestrator polls
   S3 for completion exactly as for an AWS runner.

The orchestrator and the report pipeline need **zero changes** — a job on this pool
is indistinguishable from an AWS job as far as dispatch and result collection go.

## AWS credentials on the GCP VM — Workload Identity Federation

The VM authenticates to AWS **keyless**, via Workload Identity Federation (the GCP
analog of the EC2 instance profile). No long-lived secret ever lands on the VM, so
this is safe even when the pool runs untrusted PR code.

Setup (one-time per project, created at deploy):

1. Register **GCP as an OIDC identity provider** on AWS IAM
   (`accounts.google.com`), scoped to the pool's GCP **service account** (via the
   `sub`/`aud` condition in the role trust policy).
2. Create the AWS IAM **role** carrying the same minimal `RunnerAccess` policy
   `RunnerPool` builds today (SQS receive/delete on the one queue; prefix-scoped S3;
   no `sqs:SendMessage`).
3. On the VM, the AWS SDK/CLI is configured with a **web-identity credential
   source**: the metadata server mints a short-lived Google ID token for the
   attached service account, and `sts:AssumeRoleWithWebIdentity` exchanges it for
   temporary role credentials. The SDK refreshes them automatically.

The AWS-side **policy document is identical** to the EC2 runner role — we factor its
generation out of `RunnerPool` and reuse it for the WIF-trusted role (see
implementation).

## Controller changes (small, additive)

The controller is already driveable purely by env vars — `_resolve_role_and_queue`
honors `PRAKTIKA_CONTROLLER_ROLE` / `PRAKTIKA_CONTROLLER_QUEUE`, and `REGION` comes
from `AWS_REGION`/`AWS_DEFAULT_REGION`. The only AWS-isms left are the **IMDS calls**
(`imds_token`, `instance_tag`) that read EC2 instance tags, and they would hang on a
GCP VM.

Gate them behind a cloud flag:

- Add `PRAKTIKA_CLOUD=gcp` (default `aws`) set by the startup script.
- When `gcp`: `imds_token()` returns `""` immediately and `instance_tag()` returns
  `""` without hitting `169.254.169.254`. Role/queue then resolve entirely from env.
- `try_scale_in_if_idle` and `should_recycle_for_ami` already no-op unless
  `praktika_scaling == "auto"`; with `instance_tag()` returning `""` on GCP they
  short-circuit cleanly, so a fixed pool never tries to self-terminate or
  AMI-recycle. (Equivalently, set `scaling=Disabled`.)

That is the entire controller delta: one env flag and two guarded IMDS helpers. No
changes to the poll loop, job execution, S3 access, or self-update.

## Deploy model

A project exposes **one infra config per cloud** from `ci/infrastructure/projects.py`
— the existing AWS `CloudInfrastructure.Config` and, when the project has GCP pools,
a `GCPCloudInfrastructure.Config`. The CLI selects which to act on:

- `python -m praktika infra --deploy` → all configured clouds (AWS, then GCP);
- `python -m praktika infra --deploy --cloud gcp` → GCP only;

Each config's `.deploy()` is independent and owns its own resource graph. Inside the
GCP config, each `GCPRunnerPool` composes:
- a reused `SQSQueue.Config` (name == `runs_on` label) + its WIF-trusted IAM role +
  the AWS OIDC provider — the AWS-side deps, created via boto3;
- a GCP **service account**, an **instance template**, and a **MIG** (fixed target
  size) carrying the generated startup script — created via the `google-cloud-*`
  SDK (`google-cloud-compute` for template + MIG, `google-cloud-iam` for the SA).

Every GCP resource wrapper exposes the same `.deploy()`/`.fetch()`/`.shutdown()`
contract the AWS wrappers do, so the deploy/verify/destroy machinery is uniform.
Structured SDK responses give real diffs, so a GCP `--plan` is reachable (a
fast-follow, not MVP-gated).

New Settings (parallel to `AWS_REGION`/`AWS_PROFILE`): `GCP_PROJECT`, `GCP_REGION`
(or `GCP_ZONE`), `GCP_NETWORK` (optional) — though project/region may instead live
as fields on `GCPCloudInfrastructure.Config` itself (see open questions).
Prerequisite is local Application Default Credentials
(`gcloud auth application-default login`), analogous to `AWS_PROFILE` SSO.

The MIG carries a **fixed `target_size`**. Autoscaling later is a localized change
*inside the GCP config*: add a GCP autoscaler (or reuse the SQS-depth signal the
existing pool autoscaler already computes) that drives `target_size` from queue
depth — the runner, startup script, and auth are unaffected.

The startup script is generated the same way `s3_proxy_user_data` /
`docker_proxy_user_data` render their `*.sh` templates with `__PLACEHOLDER__`
substitution — add a `gce_runner_user_data.sh` template that pip-installs the
controller wheel at boot (s3_proxy already pip-installs the praktika wheel at boot,
so install-at-boot is a proven pattern here). Boot is slower than a baked AMI, but
it is paid once for a long-lived fixed instance.

## Accepted limitations (first step)

- Fixed MIG target size only; no autoscaling, no `capacity_reserve`, no queue-depth
  scaling (MIG is chosen so this lands later without reshaping the pool).
- No Image Builder / AMI; slower boot, package versions resolved at boot time.
- No self-recycle on image drift (there is no image); redeploys roll the MIG.
- Single zone (or single region for a regional MIG); no spot/preemptible handling.
- Deploy is create/verify for the MVP; GCP `--plan` diff is a fast-follow.
- Networking assumes the VM has outbound internet to AWS SQS + S3 public endpoints.

## Implementation checklist

1. **Extract shared, provider-neutral plumbing**: pull the `RunnerAccess` IAM policy
   builder out of `RunnerPool.__post_init__` (`runner_pool.py:439-604`), and lift the
   access-grant field set into a small shared base/mixin both pool types embed.
2. **Controller cloud gate**: add `PRAKTIKA_CLOUD` env; short-circuit `imds_token()`
   / `instance_tag()` for `gcp` in `bootstrap/src/praktika_controller/common.py`.
3. **`praktika/infrastructure/gcp/` package**: GCP resource wrappers (service
   account, instance template, MIG, WIF binding) over the `google-cloud-*` SDK, each
   exposing the same `.deploy()`/`.fetch()`/`.shutdown()` contract as AWS wrappers.
4. **`GCPCloudInfrastructure.Config`** (`praktika/infrastructure/gcp/cloud.py`):
   the isolated per-cloud deploy object, independent of the AWS class but matching
   its method contract (`deploy()`/`verify()`/`plan()`/`destroy()`) so the CLI drives
   both uniformly. Holds its own `runner_pools`; provisions AWS-side deps (SQS, OIDC
   provider, WIF role) then the GCP resources.
5. **`GCPRunnerPool`**: GCP-native pool type assembled inside the GCP config —
   reused `SQSQueue.Config` + WIF role + service account + instance template + MIG.
6. **`gce_runner_user_data.sh`** template + renderer (install python/pip/wheel/
   aws-cli/git/docker, write the AWS web-identity config, export controller env,
   start it).
7. **CLI**: a `--cloud {aws,gcp,all}` selector in the `infra` subcommand
   (`praktika/__main__.py`), defaulting to all configured clouds.
8. **Settings + project wiring**: `GCP_PROJECT`/`GCP_REGION`/`GCP_NETWORK` (or as
   `GCPCloudInfrastructure.Config` fields), and a `GCPCloudInfrastructure.Config`
   exposed from `ci/infrastructure/projects.py` alongside the AWS one.
9. **Dependency + auth**: add `google-cloud-compute` / `google-cloud-iam`; document
   ADC (`gcloud auth application-default login`) and the WIF/OIDC provider setup.

## Open questions

- **Where GCP project/region live**: fields on `GCPCloudInfrastructure.Config`
  (self-contained, multiple GCP configs possible) vs `_Settings` (parallel to
  `AWS_REGION`). Leaning: on the config object; zone/machine-type per-pool.
- **AWS-side deps ownership**: the GCP config creating AWS resources (SQS, OIDC
  provider, WIF role) via boto3 keeps the pool self-contained but means two configs
  both touch AWS. Alternative: declare those in the AWS config and have GCP reference
  them by name. Leaning: GCP owns them (they exist only to serve GCP runners).
- **WIF trust scope**: bind the AWS role's trust to the exact service-account `sub`,
  and whether to further condition on the MIG/instance identity.
- **MIG rolling updates**: redeploying the instance template should roll VMs; decide
  the update policy (surge vs recreate) so an in-flight job isn't killed mid-run.
