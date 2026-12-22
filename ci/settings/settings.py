PROJECT_SLUG = "praktika"

class RunnerLabels:
    SMALL_ARM = "arm-2xsmall"
    SMALL_ARM_BASE = "arm-2xsmall-base"
    # Dedicated pool whose instance role can call Bedrock (for the Code Review job).
    SMALL_ARM_BEDROCK = "arm-2xsmall-bedrock"
    SMALL_AMD = "amd-2xsmall"
    SMALL_AMD_UBUNTU = "amd-2xsmall-ubuntu"

CI_CONFIG_RUNS_ON = [RunnerLabels.SMALL_ARM]

# Attach each job's full controller log (clone/restore/dispatch/teardown) to the
# job result for debugging. See Settings.PRAKTIKA_DEBUG.
PRAKTIKA_DEBUG = True

# Snapshot the repo to S3 once (Config Workflow) so downstream jobs restore instead
# of cloning; for PRs, snapshot the ephemeral merge of head into the target tip.
ENABLE_S3_REPO_SNAPSHOT = True
ENABLE_PR_EPHEMERAL_MERGE_COMMIT = True

# Sticky merge base: within this many hours of a PR's previous run, reuse the same
# pinned target-branch commit for the merge (keeps the digest cache warm across
# rapid iterations). 0 disables. Tune to taste — see Settings.STICKY_MERGE_BASE_HOURS.
STICKY_MERGE_BASE_HOURS = 6

AWS_REGION = "eu-north-1"

AWS_PROFILE = "Box"

S3_ARTIFACT_BUCKET = "praktika-artifacts-eu-north-1"
S3_REPORT_BUCKET = S3_ARTIFACT_BUCKET

CACHE_S3_PATH = f"{S3_ARTIFACT_BUCKET}/ci_cache"

S3_BUCKET_TO_HTTP_ENDPOINT = {S3_ARTIFACT_BUCKET: f"{S3_ARTIFACT_BUCKET}.s3.amazonaws.com", S3_REPORT_BUCKET: f"{S3_REPORT_BUCKET}.s3.amazonaws.com"}

DOCKER_MERGE_RUNS_ON = [RunnerLabels.SMALL_ARM]
DOCKER_BUILD_ARM_RUNS_ON = [RunnerLabels.SMALL_ARM]
DOCKER_BUILD_AMD_RUNS_ON = [RunnerLabels.SMALL_AMD]

SECRET_DOCKER_REGISTRY = "praktika-docker-registry-connection"

# PyPI API token for publishing releases (ci/scripts/release.py). SSM parameter
# holding a token string; twine uploads with username "__token__". Provision the
# parameter in AWS SSM; the release runner is granted read via
# _RUNNER_ALLOWED_SSM_PARAMETERS in ci/infrastructure/projects.py.
SECRET_PYPI_TOKEN = "praktika-pypi-token"

# Runner controller heartbeat write interval, in seconds.
HEARTBEAT_INTERVAL_S = 30
# Maximum time a dispatched job may stay QUEUED before a runner heartbeat.
RUNNER_PICKUP_TIMEOUT_S = 3600
# RUNNING liveness is two-stage. HEARTBEAT_STALL_S: flag the runner
# unresponsive and show a pending retry on the check, without failing it.
HEARTBEAT_STALL_S = 300
# HEARTBEAT_TIMEOUT_S: hard-fail deadline, held well above the runner queue
# visibility timeout so a job whose runner died mid-job is redelivered and
# re-heartbeats first; the gap budgets redelivery plus a cold ASG launch.
HEARTBEAT_TIMEOUT_S = 900

# Shared base venv baked into the runner AMI (see ci/infrastructure/image_builder
# .py + projects.py::_runtime_prebuilt_venvs). The controller runs Praktika from
# it (or from the run's checkout via PYTHONPATH on it when runtime_source=".").
PRAKTIKA_BASE_VENV = "praktika-runtime"
GH_AUTH_LAMBDA_NAME = "praktika-gh-token"
GH_AUTH_LAMBDA_REGION = AWS_REGION

# GitHub Checks API rate-limit tuning (see docs/gh-app-rate-limits.md).
# TOP_CHECK_MIN_PATCH_INTERVAL_S = 60
# JOB_CHECKS_MODE = "minimal"

CI_DB_DB_NAME = "default"
CI_DB_TABLE_NAME = "checks"
# JSON connection blob auto-published by Components.CIDBCluster.deploy().
SECRET_CI_DB_CONNECTION = "praktika-cidb-connection"
# External ClickHouse (staging) connection blob — set manually in SSM:
#   {"url": "https://xy8c38q4lw.us-east-2.aws.clickhouse-staging.com",
#    "user": "praktika_writer", "password": "<set-me>"}
SECRET_CI_DB_CONNECTION_EXTERNAL = "praktika-cidb-external-connection"

# Fan out CI results to every backend (praktika/result_export.py). Plain dicts
# (not ResultExport objects) so this file stays import-free — the baked
# praktika-controller reads it standalone, before praktika is reinstalled from
# the checkout, so a `from praktika...` import here breaks the controller.
# Best-effort: a down/misconfigured destination logs a warning, never fails CI.
#   - s3_parquet   -> the artifact-bucket datalake (readable via the S3 proxy).
#   - legacy_cidb  -> internal `checks` (legacy schema), reuses the settings above.
#   - cidb         -> internal `praktika_checks` (refined schema).
#   - external_cidb-> the external staging ClickHouse, `praktika_checks` (refined).
RESULT_EXPORT = [
    {"destination": "s3_parquet", "bucket": S3_ARTIFACT_BUCKET, "prefix": "ci-results"},
    {"destination": "legacy_cidb"},
    {"destination": "cidb", "table": "praktika_checks"},
    {
        "destination": "external_cidb",
        "secret": SECRET_CI_DB_CONNECTION_EXTERNAL,
        "database": "default",
        "table": "praktika_checks",
    },
]

DEFAULT_LOCAL_TEST_WORKFLOW = "PR"
