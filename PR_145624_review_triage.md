# Triage: AI review comments on ClickHouse/ClickHouse PR #145624

PR: **Sync the praktika framework (native CI engine) into `ci/praktika`**
<https://github.com/ClickHouse/ClickHouse/pull/145624> — head `58d81978`, base `a8ecacad`.

The PR is a bulk sync of this repo's praktika into ClickHouse's `ci/praktika/`. It is **not meant to be reviewed as new code** — the framework is already tested here. The automated reviewer was explicitly asked to flag *praktika interface changes*, so a large fraction of its 22 blockers / 10 majors are backward-compat complaints about **hypothetical external consumers** that do not exist — those are dropped below.

Each finding was re-verified against the **actual current praktika code in this repo** (`praktika/X` == the PR's `ci/praktika/X`), and, where a finding claimed an *in-repo ClickHouse caller* still breaks, against the ClickHouse PR tree at head `58d81978` and the local ClickHouse checkout. Verdicts below are mine, not the bot's.

## The one framing that matters

The reviewer's "base" is ClickHouse's **current** `ci/praktika/`, not this fork. ClickHouse carries several local fixes to `ci/praktika` that were never synced back here (the usual local-ahead / upstream-ahead divergence). So a naive sync of *this* fork into ClickHouse would **revert those ClickHouse-side fixes**. Six of the "real bugs" below are exactly that: ClickHouse improvements this fork is missing and must backport before (or in) the sync — not new bugs written in the PR.

Separately, two findings are genuine **in-repo breaks**: ClickHouse's own `ci/infrastructure/clickhouse.py` and `ci/jobs/scripts/check_ci.py` call praktika helpers this sync deletes, so they `AttributeError` at import / run. Those are not interface-change false positives.

---

## FIX NOW — address in the PR before merge (12)

| # | ID | Where | Why |
|---|----|-------|-----|
| 1 | 5055271583 | `native/s3_proxy_user_data.sh` | ttyd `/term` served on the **same origin** as untrusted S3 HTML artifacts; `-O` only checks Origin==Host, no `-c`/`-H`. JS in a maliciously-uploaded artifact a maintainer opens can drive a **writable shell / `debug_connect` SSH into another runner** over the viewer's tailnet. Pre-existing (added with the live-debug shell #169), but real & cross-tenant. Fix: separate origin or a ttyd credential/capability token. |
| 2 | 5055271586 | `native/docker_proxy_user_data.sh` | zot config has **no `auth`/`accessControl`**, binds `0.0.0.0`, runner SG allowed → an untrusted PR runner can **PUT a replacement manifest over a warmed trusted tag**; later trusted jobs pull the attacker image (supply-chain RCE). Pre-existing. Fix: read-only `accessControl` for runner clients, leave onDemand sync intact. |
| 3 | 5055271693 | `native/docker_proxy_user_data.sh:33` + `native/user_data.py` `_docker_proxy_tailscale_setup` | Script runs `set -x` globally and assigns `DOCKERHUB_PAT` / Tailscale `client_secret`/`access_token`/`authkey` **without suppressing xtrace** → secrets land in cloud-init / EC2 console logs. The adjacent `s3_proxy_user_data.sh` already does it right (`set +x`…`set -x`). Trivial fix, model exists. |
| 4 | 5055271626 | `infrastructure/native/__init__.py` | **In-repo break.** Sync removes `Components.create_image_test_component` / `create_ubuntu_image_builder_config` / `create_awslinux_image_builder_config`, but ClickHouse `ci/infrastructure/clickhouse.py:64,73,81` still calls them (executed at import via `_IMAGE_BUILDERS`). Importing `ci.infrastructure.clickhouse` → `AttributeError`, breaking every ClickHouse infra deploy/config path. Either keep the helpers or ship the scaffolded `ci/infrastructure/image_builder.py` + update clickhouse.py in the PR. |
| 5 | 5055271653 | `issue.py` | **In-repo break.** Removes `TestCaseIssueCatalog.add_issues` and `Issue.matches_like_pattern`, still called by `ci/jobs/scripts/check_ci.py:496` (automated unknown-failure triage) and `:309,316` (interactive issue-creation validators) → `AttributeError`. (Overlaps #6/#7.) |
| 6 | 5055271596 | `issue.py:303-304` | Infra-issue pattern match replaced `matches_like_pattern` with a plain **OR-of-substrings** (`any(part in result.name ...)`), losing SQL-LIKE order/anchors. An unrelated new failure gets the known-infra `ISSUE` label and `native_jobs.py:1044-1063` lets it **skip the merge gate**. Reverts ClickHouse commit `2b131b291b38`. Backport. |
| 7 | 5055271696 | `issue.py:542-548` | Upstream catalog merge now dedups by `issue.number` instead of `issue.url`; numbers repeat across repos, so with `S3_UPSTREAM_REPORT_BUCKET` a known cross-repo failure is dropped and **wrongly blocks merge**. Restore `add_issues` URL-keyed dedup. |
| 8 | 5055271600 | `native_jobs.py:526` | Merge-queue stored diff now compares PR head↔its own merge-base instead of the **merge-group commit↔first parent**. Coverage-based test selection then uses stale line coordinates → **tests covering changed code get skipped** in the queue. Reverts ClickHouse `35aa2bcf4400`. Backport (keep `head_sha`/`base_sha` pinning). |
| 9 | 5055271677 | `native_jobs.py:204` | `_publish_latest_docker_manifest(workflow, branch)` branch-authorization guard deleted; `add_latest` now passed straight through. A **manual dispatch from any ref** (feature branch, or a workflow with no declared branch) can move the mutable `latest` DockerHub tag. Restore the `branch in workflow.branches` guard. |
| 10 | 5055271603 | `_environment.py:307-317` | `from_dict` dropped the live `GITHUB_RUN_ATTEMPT` override. On "Re-run failed jobs" the Config job isn't re-run, so its serialized `RUN_ATTEMPT=1` propagates → `Info.run_attempt` stale → review-bypass gate and test-selection cutoff never see the new attempt. Re-add the override **in the new one-based model** (don't just copy base; `RERUN_COUNT` was removed). |
| 11 | 5055271616 | `yaml_generator.py` | New `TEMPLATE_PULL_REQUEST_0` dropped the `{EVENT_TYPES}` slot, so generated PR triggers lose `ready_for_review`. GitHub's default `pull_request` types exclude it → **marking a draft ready no longer starts full CI** (ClickHouse `filter_job.py` still relies on this). Restore `ready_for_review` in generated `types:`. |
| 12 | 5055271682 | `infrastructure/cloud.py:2343-2347` | `_component_digest` drops every field named `region`, and the manifest key is identity-only. Changing a component's **explicit cross-region** target (VPC / dedicated host / EC2) leaves key+digest unchanged → deploy reports it unchanged and provisions nothing in the new region. The deploy path already advertises per-component regions (`cloud.py:1748-1813`). Cheap fix: fold each component's effective region into the digest. |

---

## ISSUE LATER — real but non-blocking; track and fix (7)

| # | ID | Where | Why it can wait |
|---|----|-------|-----------------|
| 13 | 5055271591 | `s3.py:531-553` | Recursive S3 download has **no containment check**: a key `prefix/../escaped.txt` → `rel="../escaped.txt"` writes outside the destination. Real, but low exploitability (writing `..` keys into a trusted bucket already needs write access; FS overwrite, no RCE). Note: reverts a guard ClickHouse's base has. Cheap: `dest.resolve()` must stay under `local_path.resolve()`. |
| 14 | 5055271709 | `orchestrator/throttle.py:62-74` | Capacity reader trusts any readable `pool_capacity.json` with **no freshness check** (discards `LastModified`); writer emits no timestamp and swallows publish failures. If the last snapshot said `saturated` and the publisher dies, workflows on that pool are **held forever**. Latent / low probability (lambda republishes every minute). Fix: bound snapshot age via `LastModified`, treat expired as fail-open. |
| 15 | 5055271671 | `cidb.py:130-134` | `get_link_to_test_case_statistics` default columns switched to the refined schema, but `check_ci.py:161` calls it without `columns` against the legacy `default.checks` table → the generated **"failing test history" link** emits `started_at`/`pr_number`/`raw_text` and errors (`UNKNOWN_IDENTIFIER`) when a human opens it. Does not fail the CI job. Fix: legacy caller passes the legacy column map (or default to legacy names). |
| 16 | 5055271703 | `orchestrator/state.py` | Slack feed moved to the orchestrator, but `_update_slack_feed` reads `Info().get_kv_data("commit_authors")` from the report env built by `_ensure_report_env`, which never carries `JOB_KV_DATA`/`COMMIT_AUTHORS` → **zero notifications** for `enable_slack_feed` workflows. Authors are available on `self._event`. **Promote to FIX-NOW if any live workflow sets `enable_slack_feed`** (silent feature regression); else track. Fix: seed authors from `self._event`. |
| 17 | 5055271656 | `gh.py` / `ci/tests/test_codex_review_render.py` | Production surface correctly relocated (`status_badge` + `GH_STATUS_BADGE_URL` now in `ci/jobs/codex_review_job.py` / `ci/settings/settings.py`). But the **in-repo test** still passes `not_shown=` to `ResultSummaryForGH` (removed field → `TypeError`) and calls `gh.status_badge` instead of `job.status_badge` (`AttributeError`). Test-only break; fix the test. |
| 18 | 5055271711 | `hook_html.py` / `.claude/tools/fetch_perf_report.py` | Writer now scopes `commits.json` under `PRs/{PR}/{workflow}/`, but the perf-report dev tool still reads unscoped `PRs/{PR}/commits.json` (`:243,273`) → `sha=latest` resolves stale/absent. Affects only the `.claude` dev tool, not CI. (`ci/praktika/json.html` has the same unscoped read but is the legacy viewer.) |
| 19 | 5055271688 | `native/lambda_pool_autoscaler.py` | `scale_coefficient` default `1.0` (provision whole backlog/tick) is **intentional** (bounded by `max_size`, ClickHouse wants fast ramp) — keep it. But the docstring at `lambda_pool_autoscaler.py:117` still says *"0.8 (the default)"* / *"0.3 reproduces the historical gradual ramp"*, contradicting 1.0. Fix the stale comment (trivial); optionally note the ramp change in release notes for other consumers. |

---

## DROP — false positives, intentional, or external-only (13)

All verified to have **no in-repo ClickHouse victim** at PR head.

| ID | Where | Why dropped |
|----|-------|-------------|
| 5055271680 | `native_jobs.py:568` | **False positive — reviewer misread a comment as code.** Line 568 is a commented example (`# ...ext["enable_git_history"] = True...`); the real logic at `:572` is `if workflow.ext.get("enable_git_history"):` with an `else` that skips the fetch, so an opt-out *is* honored. (Actual change here is the opposite of the finding: history fetch became opt-in/off-by-default — deliberate.) |
| 5055271665 | `result_export.py:570-573` | `RESULT_EXPORT=None` default builds the refined `CIDBExporter`, but ClickHouse explicitly sets `RESULT_EXPORT=["legacy_cidb"]` (`ci/settings/settings.py:66`) → masked. Only a hypothetical consumer leaving it unset regresses. |
| 5055271686 | `infrastructure/cloud.py:2163-2173` | Busy-pool orphan pruning can delete custom/shared IAM — but it's an **in-code documented "Known gap"** with a manual-decommission workaround, for a rare operator action. Matches the "prefer a documented limitation" practice. |
| 5055271630 | `native/orchestrator_pool.py:204-210` | Absent `allowed_push_branches` → `[]` (reject pushes) is **intentional & documented** (PR-only pools shouldn't receive main pushes). ClickHouse sets it explicitly. At most a note in upgrade docs. |
| 5055271648 | `infrastructure/image_builder.py:18` | `PrebuiltVenv.python` default `python3.12`→`python3` is harmless for ClickHouse (its Ubuntu 24.04 parents resolve `python3`→3.12; recipe doesn't override). Only bites custom parents where `python3`≠3.12. Interpreter choice is a project-scaffolded concern. |
| 5055271619 | `workflow.py:151` | `ai_orchestrator`→`ai_assist` / `OrchestratorAI`→`AIAssist` rename. In-repo fully migrated; only a stale *comment* at `clickhouse.py:275` references the old name. Pure external-consumer interface FP. |
| 5055271624 | `cidb.py:78` | `from_connection_secret` passes `database`/`table` to `cls`. No ClickHouse class subclasses `CIDB`; all callers use the base. External-only. |
| 5055271628 | `infrastructure/image_builder.py:30` | New dataclass fields inserted before existing ones shift positional args — but **every** ClickHouse config is constructed **by keyword** (`clickhouse.py`), so immune. Low-pri genericity nit at most. |
| 5055271639 | `native/docker_proxy.py:75-86` | `DockerProxy` defaults (`ch-docker-mirror`, `robotclickhouse` token/user) are ClickHouse-specific-as-framework-default. Design nit; works for ClickHouse. Optional genericity cleanup. |
| 5055271651 | `native/user_data.py:125` | `s3_proxy_user_data()` gained 2 required args; the only caller (`native/s3_proxy.py:335`) was updated. No external caller of this internal renderer. |
| 5055271658 | `cidb.py:434` | Removed `CIDB.insert`/`insert_workflow_usage`/`json_data_generator`/`convert_status`/`TableRecord` — moved into exporters; legacy path preserved via `result_export_legacy.py` + ClickHouse's `legacy_cidb`. No live in-repo caller. |
| 5055271660 | `info.py:72` | Removed `Info.rerun_count` property; ClickHouse migrated to `Info.run_attempt`. No in-repo caller of the old property. (The RUN_ATTEMPT *logic* bug is #10 above, separate.) |
| 5055271673 | `settings.py:227` | Default `HTML_PAGE_FILE` points at the moved file, but ClickHouse overrides it to `./ci/assets/praktika.html` (exists at head). Only a raw-framework-default consumer hits `FileNotFoundError`. |

---

## Tally

- **32** review comments total (22 blockers + 10 majors).
- **12 FIX-NOW** — 3 pre-existing security (ttyd / zot / xtrace secrets), 2 in-repo breaks (clickhouse.py, check_ci.py), 6 reverted ClickHouse fixes (issue match ×2, merge-queue diff, latest-tag auth, run-attempt, ready_for_review), 1 cheap correctness (region digest).
- **7 ISSUE-LATER** — s3 traversal, stale capacity snapshot, cidb link columns, slack-feed recipients (→ fix-now if `enable_slack_feed` is live), codex-review test, scoped commits.json, autoscaler stale doc comment.
- **13 DROP** — 1 genuine false positive (git_history), the rest intentional / documented / external-only interface changes with no ClickHouse victim.

### Suggested order of attack for the PR
1. Two in-repo breaks (#4, #5) — these fail at import/run, so CI can't even go green without them.
2. The six reverted ClickHouse fixes (#6–#11) — backport from ClickHouse master into this fork so the sync stops reverting them.
3. The three security fixes (#1–#3) and the region digest (#12).
4. Open tracking issues for the ISSUE-LATER set; decide #16 (slack feed) based on whether any live workflow uses `enable_slack_feed`.
