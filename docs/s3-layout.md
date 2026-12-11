# S3 layout

The praktika artifact bucket (`Settings.S3_ARTIFACT_BUCKET`, e.g.
`praktika-artifacts-eu-north-1`) holds CI artifacts, reports, run state, the CI
cache, published wheels, and the report viewer. In this project the report bucket
is the same bucket (`S3_REPORT_BUCKET == S3_ARTIFACT_BUCKET`).

Below, variables are written as `<…>`; everything else is a fixed prefix. The
bucket is whole-bucket public-read (`s3:GetObject` on `*`), and lifecycle rules
expire the *ephemeral* prefixes (`RETENTION_PREFIXES`: `PRs/`, `REFs/`, `runs/`,
`ci_cache/`, …) after `retention_days`, while root objects and `packages/` are kept
forever. The repo-snapshot sub-prefixes (`{PRs,REFs}/repo-snapshot/v1/`) have their
own **short** retention (a few days — `SHORT_RETENTION_PREFIXES`) since the archives
are large and consumed within minutes of creation; S3 applies the earliest-expiring
matching rule, so these win over the broader `PRs/`/`REFs/` retention
(`praktika/infrastructure/storage.py`).

## Root

| Key | Purpose |
|---|---|
| `praktika.html` | Report viewer SPA (`Settings.HTML_PAGE_FILE`), gzipped, public. Loaded as `…/praktika.html?PR=<n>&sha=<sha>&name_0=<workflow>&name_1=<job>`. |
| `json.html` | Alternate/legacy report viewer (downstream-proxy variant). |

## Reports & artifacts (per run)

The report prefix is built by `_Environment.get_s3_prefix_static`:
`PRs/<pr>/<sha>/<norm_workflow>` (pull_request), `REFs/<branch>/<sha>/<norm_workflow>`
(push), or `…/latest/<norm_workflow>` (the `latest=True` alias).
`<norm_*>` = lowercased, spaces/slashes → underscores.

| Key | Purpose |
|---|---|
| `PRs/<pr>/<sha>/<norm_wf>/` | PR-event report tree root. |
| `REFs/<branch>/<sha>/<norm_wf>/` | Push-event report tree root. |
| `…/<norm_wf>/result_<norm_wf>.json` | Workflow-level `Result` (the report tree; versioned read-modify-write). |
| `…/<norm_wf>/result_<norm_job>.json` | Each job's trimmed `Result` node (top of the report). |
| `…/<norm_wf>/<norm_job>/job.log` | The job process's stdout (`Settings.RUN_LOG`), attached to the job result. |
| `…/<norm_wf>/<norm_job>/result_<norm_wf>.json` | Workflow report snapshot the job dumped. |
| `…/<norm_wf>/<norm_job>/workflow_config_<norm_wf>.json` | `RunConfig` snapshot for that job. |
| `…/<norm_wf>/<norm_job>/…` | The job's declared S3 artifacts (`Job.Config.provides`). |
| `…/<norm_wf>/praktika_controller.log` | Orchestrator instance's bootstrap-controller log — linked on the top-level result when `praktika_debug`. |
| `…/<norm_wf>/praktika_orchestrator.log` | The `orchestrate` process's stdout — linked on the top-level result when `praktika_debug`. |

## Orchestrator run state (ephemeral, per run)

`<run_id>` = the GitHub check-run id (a UUID in local mode).

Per-run objects are split into **two top-level prefixes by trust**, so IAM can
grant the untrusted job runner write to its own output without any access to the
run's authoritative control state (see `praktika/orchestrator/state.py`
`JOB_DATA_S3_PREFIX` / `_job_data_s3_prefix`). The split exists because the rerun
handler trusts `state.json` (its `event_type` + `repo_snapshot_key`) for the
PR-rerun authorization path — a compromised job must not be able to forge it.

### `runs/<run_id>/…` — TRUSTED control plane

Written only by the **orchestrator** (workflow role) and the **webhook lambda**.
Job runners get *read-only* here (they poll `state.json`). The runner IAM role
must **not** have write to `runs/`.

| Key | Purpose |
|---|---|
| `runs/<run_id>/state.json` | DAG snapshot; its `finalized` flag routes reruns (live orchestrator vs resume). |
| `runs/<run_id>/cancel` | Kill flag the runners poll (cancel-on-new-push / explicit cancel). |
| `runs/<run_id>/cancel-request` | Cancel request the orchestrator observes. |
| `runs/<run_id>/resume.lock` | Rerun/resume mutex (claimed by the lambda, released by the orchestrator/controller workflow role). |
| `runs/<run_id>/rerun-request/…` | Pending rerun requests. |

### `<PRs|REFs>/job-data/<run_id>/<Job_Name>/…` — UNTRUSTED data plane

Written by the **job runner** (`ROLE_RUNNER`) that executes possibly-untrusted PR
code. **Nested under the run's trust tier** (`PRs/` for a PR run, `REFs/` for a
push/trusted run, mirroring the report prefix), so the per-pool trust Denys that
already guard `PRs/*`//`REFs/*` also partition job output: an untrusted `pr-*`
runner is denied *write* to `REFs/`, so it cannot forge a trusted run's
`final.json`/environment. Cross-run forgery *within the same tier* (PR→PR) is
accepted — a job result is untrusted input, never an authorization signal. The
runner role writes via its existing `PRs/`//`REFs/` grants (no separate
`job-data/` grant) and is read-only on `runs/`.

| Key | Purpose |
|---|---|
| `<tier>/job-data/<run_id>/<Job_Name>/heartbeat.json` | Per-job liveness (controller writes; orchestrator sweeps). |
| `<tier>/job-data/<run_id>/<Job_Name>/final.json` | Per-job completion (`rc`, environment, result) the orchestrator consumes. |
| `<tier>/job-data/<run_id>/<Job_Name>/praktika_controller.log` | Per-job bootstrap-controller log (clone/restore/dispatch); key derived from `final.json`'s directory. Linked on that job's result when `praktika_debug`. |

`<tier>` is `PRs` or `REFs`. `<Job_Name>` keeps spaces replaced by underscores but
is otherwise the job name (distinct from the report tree's `<norm_job>`). Retention
rides the `PRs/`//`REFs/` tier rules — no separate `job-data/` lifecycle rule.

## CI cache (`Settings.CACHE_S3_PATH = ci_cache`, `Settings.CACHE_VERSION = 2`)

| Key | Purpose |
|---|---|
| `ci_cache/v<ver>/<norm_job>/<job_digest>/success` | Cache-hit record (`Cache.CacheRecord`); write-once on `pull_request` events, overwrite on trusted events. `v1/` is the previous cache version. |
| `ci_cache/submodules/<hash>.tar.zst` | Content-addressed submodule cache archive (write-once). Prefix exists in code; empty when the project has no submodules. |

## Repo snapshots (trust-tiered, content-addressed)

Written by the Config Workflow when `Settings.ENABLE_S3_REPO_SNAPSHOT` is set;
restored by every downstream job instead of cloning. For `pull_request` with
`Settings.ENABLE_PR_EPHEMERAL_MERGE_COMMIT` the snapshot is the ephemeral merge of
head into the target tip; otherwise (and for push) it is the plain head. The trust
tier is `PRs` (untrusted) vs `REFs` (trusted); IAM scopes them so `pr-*` pools are
denied *write* to `REFs/`, and trusted pools are denied *write* to `PRs/`. The
*write* denies are the enforced integrity boundary; the trusted no-*read* of `PRs/`
is best-effort only (the bucket is public-read for the report viewer, so an unsigned
request bypasses the identity-policy Deny). See `praktika/docs/repo-git-management.md`.

| Key | Purpose |
|---|---|
| `PRs/repo-snapshot/v1/<sha256>.tar.zst` | Snapshot for `pull_request` (fork-reachable) runs — the ephemeral merge, or the head. |
| `REFs/repo-snapshot/v1/<sha256>.tar.zst` | Snapshot for `push`/trusted runs (plain head, no merge). |

`<sha256>` is the content hash of the archive (tamper-evident: consumers re-hash
the download and reject a mismatch).

## Per-PR signals

| Key | Purpose |
|---|---|
| `pr/<pr>/cancel-before-<scope>` | Cancel-on-new-push markers (`<scope>` = `base` / `default`), gated by event timestamp. |
| `PRs/<pr>/merge-base-pin.json` | Sticky merge base: `{base_sha, pinned_ts, base_branch}` — the pinned target-branch commit reused within `Settings.STICKY_MERGE_BASE_HOURS` of the PR's previous run. Stored under `PRs/` so PR runner pools can read/write it with their existing artifact-bucket grant. |

## AI orchestrator & external-PR gate

| Key | Purpose |
|---|---|
| `ai-sessions/pr/<pr>/…` | AI orchestrator session data per PR. |
| `external-pr-approvals/<owner>__<repo>/pr/<n>.json` | External/fork-PR approval-gate state (the "External PR Approval" check). |

## Packages

| Key | Purpose |
|---|---|
| `packages/<name>-<version>.whl` | Versioned release wheels (baked AMI pin, reproducible installs). |
| `packages/head/<name>-0.0.0.whl` | Floating edge alias; every merge overwrites it; main-followers install it on boot (`_PRAKTIKA_HEAD_WHL`, `_PRAKTIKA_CONTROLLER_WHL`). |
| `packages/<major.minor>/<name>-0.0.0.whl` | Minor-series alias, moved on release. See [releases.md](releases.md). |

## Configured but unused in this project

- `Settings.EVENT_FEED_S3_PATH` (Slack/event feed) — unset here, so no `event-feed/` prefix exists.
- `Settings.S3_UPSTREAM_REPORT_BUCKET` (fork/upstream report proxying) — unset here.
