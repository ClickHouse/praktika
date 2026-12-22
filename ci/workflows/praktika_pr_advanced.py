"""
PR — full-featured workflow demo.

Covers all features: S3 artifacts, docker, cache digests, parametrized jobs,
CI DB reporting, merge-ready status, GH summary comments, secrets.
"""
from praktika import Artifact, Docker, Job, Secret, Workflow
from ci.settings.settings import RunnerLabels
from praktika.settings import Settings


artifact = Artifact.Config(name="greet", type=Artifact.Type.S3, path="./artifact.txt")

workflow = Workflow.Config(
    name="PR",
    event=Workflow.Event.PULL_REQUEST,
    base_branches=["main"],
    runs_on_label_prefix="pr-",
    ai_assist=Workflow.AIAssist.Config(
        enabled=True,
        provider="bedrock-anthropic",
        model="global.anthropic.claude-sonnet-5",
        # Consolidated drive mode: on a failure, hold dispatch of not-yet-started
        # jobs, let the in-flight wave drain, then consult once over the whole
        # failure set — so correlated failures (one root cause surfacing in
        # several jobs) are fixed in a single patch.
        drive_mode=Workflow.AIAssist.DriveMode.CONSOLIDATED,
        # Code Review is advisory (allow_failure): don't consult the advisor the
        # moment it fails. Its blocking findings are still weighed in the
        # consolidated consult (the whole failure set is shown there, excluded
        # jobs included), with the ai_review digest in context.
        # exclude_jobs=["Code Review"],
        # Optionally restrict the advisor to specific jobs (exact names or globs);
        # a failure only triggers it when the name matches. None = no restriction.
        # allow_jobs=["*Test*", "Build (*)"],
        # Project-specific guidance steering when the advisor should act, keyed
        # by job-name glob. "*" guidance is added on every consult; a glob entry
        # only when a matching job is in the failure set.
        extra_prompt={
            # Any test job: patch a clearly-outdated test, else leave it.
            "*Test*": (
                "When a test job fails because the test itself is outdated (e.g. "
                "it asserts a value the PR intentionally changed) and the fix is "
                "small and unambiguous, use cancel_and_patch to update the test. "
                "Only do this when the test is clearly the stale side — if the "
                "production code looks wrong, prefer continue/cancel_run and leave "
                "it for a human."
            ),
            # The Code Review job: weigh the reviewer's structured findings.
            "Code Review": (
                "When the Code Review job fails (its verdict met the --fail-on "
                "threshold), its "
                "digest carries an `ai_review` object listing the reviewer's "
                "findings (path/line/body). Read each cited file with read_file "
                "to confirm the finding is a real defect, and when the fix is "
                "clear and unambiguous use cancel_and_patch to address it. If a "
                "finding is subjective, ambiguous, or the reviewer looks wrong, "
                "continue and leave it for the author."
            ),
        },
    ),
    jobs=[
        # No per-PR version bump gate: merges no longer cut a release, so the
        # root pyproject `version` is bumped once per release by the release
        # workflow (ci/workflows/praktika_release.py), not in every PR. Merges
        # publish the floating head wheel; see docs/proposals/releases.md.
        Job.Config(
            name="Praktika Pytests",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="python3 ./ci/scripts/run_ci_pytests.py",
            digest_config=Job.CacheDigestConfig(
                include_paths=[
                    "./ci/scripts/run_ci_pytests.py",
                    "./ci/tests",
                    "./praktika",
                    "./pyproject.toml",
                ],
            ),
        ),
        # Assert the controller-resolved run metadata (base_git_history,
        # commit_authors, …) is present and correct inside a job, with the S3
        # repo snapshot + ephemeral merge enabled project-wide.
        Job.Config(
            name="Check CI Runtime",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="python3 ./ci/scripts/check_ci_runtime.py",
            digest_config=Job.CacheDigestConfig(
                include_paths=[
                    "./ci/scripts/check_ci_runtime.py",
                    "./praktika",
                ],
            ),
        ),
        # Ruff style check (ruff is baked into the runner image base venv, see
        # ci/infrastructure/projects.py::_runtime_prebuilt_venvs). Wrapped so the
        # job emits a Result with ruff's findings in a `ruff` sub-result's info.
        Job.Config(
            name="Style Check",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="python3 ./ci/scripts/run_ruff.py",
            digest_config=Job.CacheDigestConfig(
                include_paths=[
                    "./praktika",
                    "./ci",
                    "./pyproject.toml",
                ],
            ),
        ),
        # S3 artifact with cache digest
        Job.Config(
            name="Build",
            runs_on=[RunnerLabels.SMALL_ARM],
            command='echo "Hello from praktika" > ./artifact.txt && python3 ./ci/tests/example_2/some_job_script.py',
            provides=[artifact.name],
            digest_config=Job.CacheDigestConfig(
                include_paths=["./ci/tests/example_2/some_job_script.py"],
            ),
        ),
        # Consumes artifact, also cached
        Job.Config(
            name="Test",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="python3 ./ci/jobs/consume_artifact.py",
            requires=[artifact.name],
            digest_config=Job.CacheDigestConfig(
                include_paths=["./ci/jobs/consume_artifact.py"],
            ),
        ),
        # Docker job
        Job.Config(
            name="Docker Job",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="python3 ./ci/tests/example_2/some_job_script.py",
            digest_config=Job.CacheDigestConfig(
                include_paths=["./ci/tests/example_2/some_job_script.py"],
            ),
            run_in_docker="clickhouse/praktika-test",
        ),
        # Parametrized with digests
        *Job.Config(
            name="Parametrized",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="python3 ./ci/tests/example_3/script_for_parametrized_job.py",
            requires=[artifact.name],
        ).parametrize(
            Job.ParamSet(parameter={"key_1": [1, 2, "ABC"], "key_2": None}),
            Job.ParamSet(parameter={"key_1": [2, 3]}),
        ),
        # Native AI code review: consults an OpenAI model on Bedrock for a
        # structured result, then posts the summary / inline findings and
        # resolves its own threads from trusted job code (see praktika.ai_review).
        # allow_failure so a review hiccup never blocks merge; enable_gh_auth so
        # the job can post comments and manage review threads.
        Job.Config(
            name="Code Review",
            runs_on=[RunnerLabels.SMALL_ARM_BEDROCK],
            command=(
                "python3 -m praktika review --provider bedrock-openai "
                "--model global.openai.gpt-6.1-sol --reasoning-effort high "
                "--timeout 180 "
                "--prompt ./ci/prompts/code_review.md --prompt-from-base "
                "--fail-for-draft-pr --fail-on blocking "
                "--approve-up-to P3 --request-changes-on blocking"
            ),
            allow_failure=True,
            enable_gh_auth=True,
            # Joined to the mock job chain after Sleep 5 as the promoting member and
            # the chain tail: promote_runs_on pins the WHOLE chain to
            # pr-arm-2xsmall-bedrock, the only pool with the scoped
            # bedrock:InvokeModel grant this job needs. That pool is arm with
            # capacity_reserve=0, so the chain's Docker member is the arm build
            # (arch-matched) and the chain gives up reserved capacity.
            #
            # Finish Workflow is NOT chained here: it summarizes the whole run from
            # the orchestrator-written state and must run after every job is
            # finalized, so it can't be a job chain member (mangle rejects it).
        ).attach_to("Job chain Sleep 5", promote_runs_on=True),
        # --- Mock job chain: native jobs + sleeps + Code Review on one runner. ---
        # A job chain pins its members to a single runner / checkout / ci/tmp and
        # runs them back-to-back with no cleanup in between (see
        # docs/job-chains.md). The whole chain is:
        #   Config Workflow -> Dockers Build (arm) -> Sleep 1..5 -> Code Review -> Finish Workflow
        # configured entirely from the member declarations: Sleep 1 pulls the
        # native Config + arm Docker build in front of it (predecessor prefix),
        # and Code Review pulls Finish in as the tail (see its attach_to above).
        # Config/Docker/Finish are injected during mangle and can't call
        # attach_to() themselves.
        #
        # Code Review is the promoting member, so the WHOLE chain runs on
        # pr-arm-2xsmall-bedrock (the only pool with the bedrock grant it needs);
        # the arm Docker build is arch-matched to that arm pool.
        Job.Config(
            name="Job chain Sleep 1",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="sleep 10",
            # Head of the user part, but not the chain head: attach the native
            # Config job and the arm Docker build in front (ordered prefix), so
            # Config Workflow becomes the job chain head and the build runs on the
            # same warm runner right before the sleeps.
        ).attach_to(
            [Settings.CI_CONFIG_JOB_NAME, Settings.DOCKER_BUILD_ARM_LINUX_JOB_NAME]
        ),
        Job.Config(
            name="Job chain Sleep 2",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="sleep 10",
        ).attach_to("Job chain Sleep 1"),
        Job.Config(
            name="Job chain Sleep 3",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="sleep 10",
        ).attach_to("Job chain Sleep 2"),
        Job.Config(
            name="Job chain Sleep 4",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="sleep 10",
        ).attach_to("Job chain Sleep 3"),
        Job.Config(
            name="Job chain Sleep 5",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="sleep 10",
        ).attach_to("Job chain Sleep 4"),
    ],
    artifacts=[artifact],
    dockers=[
        Docker.Config(
            name="clickhouse/praktika",
            path="./dockers/praktika",
            platforms=[Docker.Platforms.AMD, Docker.Platforms.ARM],
            depends_on=[],
        ),
        Docker.Config(
            name="clickhouse/praktika-test",
            path="./dockers/praktika-test",
            platforms=[Docker.Platforms.AMD, Docker.Platforms.ARM],
            depends_on=["clickhouse/praktika"],
        ),
    ],
    secrets=[
        Secret.Config(name=Settings.SECRET_CI_DB_CONNECTION, type=Secret.Type.AWS_SSM_PARAMETER),
        Secret.Config(name=Settings.SECRET_DOCKER_REGISTRY, type=Secret.Type.AWS_SSM_PARAMETER),
        # External result-export CIDB (result_export `external_cidb`, direct mode).
        # workflow.get_secret() resolves ONLY against this registered list, so the
        # secret must be registered here — the runner IAM allow-list alone is not
        # enough. `getattr(..., "")` keeps an older praktika (whose Settings lacks
        # this field) importing without AttributeError; there it resolves to "" and
        # the destination is simply skipped (best-effort).
        *(
            [
                Secret.Config(
                    name=getattr(Settings, "SECRET_CI_DB_CONNECTION_EXTERNAL", ""),
                    type=Secret.Type.AWS_SSM_PARAMETER,
                )
            ]
            if getattr(Settings, "SECRET_CI_DB_CONNECTION_EXTERNAL", "")
            else []
        ),
    ],
    enable_report=True,
    enable_cache=True,
    enable_merge_ready_status=True,
    enable_cidb=True,
    enable_gh_summary_comment=True,
    enable_exit_code_result=True,
    # Repo snapshot + ephemeral merge-commit are enabled project-wide via
    # Settings.ENABLE_S3_REPO_SNAPSHOT / ENABLE_PR_EPHEMERAL_MERGE_COMMIT
    # (ci/settings/settings.py), not per workflow. See praktika/docs/repo-git-management.md.
)

WORKFLOWS = [workflow]
