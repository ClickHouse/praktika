from praktika.infrastructure.cloud import CloudInfrastructure
from praktika.infrastructure import Components, ImageBuilder, Storage, VPC
from ci.infrastructure import image_builder
from ci.settings.settings import (
    SECRET_CI_DB_CONNECTION,
    SECRET_CI_DB_CONNECTION_EXTERNAL,
    SECRET_DOCKER_REGISTRY,
    SECRET_PYPI_TOKEN,
)


_PRAKTIKA_PACKAGE_BASE_URL = (
    "https://praktika-artifacts-eu-north-1.s3.amazonaws.com/packages"
)
# Frozen base: the exact wheel baked into the AMI venv. A specific published
# build (not the moving head alias), so image builds are reproducible and the
# `-base` pools exercise a pinned version; bump = AMI rebake. The "+" local-version
# separator must be %2B in the URL (a literal "+" 403s on S3; pip decodes it).
_PRAKTIKA_BASE_VERSION = "0.1.35.dev0+gf5d4986ffbf2"
_BASE_VERSION_URL = _PRAKTIKA_BASE_VERSION.replace("+", "%2B")
_PRAKTIKA_BASE_WHL = (
    f"{_PRAKTIKA_PACKAGE_BASE_URL}/praktika-{_BASE_VERSION_URL}-py3-none-any.whl"
)
_PRAKTIKA_CONTROLLER_BASE_WHL = (
    f"{_PRAKTIKA_PACKAGE_BASE_URL}/praktika_controller-{_BASE_VERSION_URL}-py3-none-any.whl"
)
# Head alias (overwritten on every merge): the boot-time controller update and
# the S3/debug proxy track main from here. See docs/releases.md.
_PRAKTIKA_CONTROLLER_WHL = (
    f"{_PRAKTIKA_PACKAGE_BASE_URL}/head/praktika_controller-0.0.0-py3-none-any.whl"
)
_PRAKTIKA_HEAD_WHL = (
    f"{_PRAKTIKA_PACKAGE_BASE_URL}/head/praktika-0.0.0-py3-none-any.whl"
)
_RUNTIME_BASE_VENV = "praktika-runtime"


def _runtime_prebuilt_venvs():
    # Shared base venv baked into the AMI: Praktika (+infrastructure extra pulls
    # boto3/PyJWT/cryptography/requests), pytest + reportlog for the runner, ruff
    # for style jobs, and the Bedrock AI SDK (imported lazily by the orchestrator's
    # AI advisor). runtime_source="." pools import Praktika from the checkout via
    # PYTHONPATH on this venv; the `-base` pools run the baked version as-is.
    return [
        ImageBuilder.PrebuiltVenv(
            name=_RUNTIME_BASE_VENV,
            packages=[
                "pytest>=7.0.0",
                "pytest-reportlog>=0.4.0",
                "anthropic[bedrock]",
                "ruff==0.15.21",
                f"praktika[infrastructure] @ {_PRAKTIKA_BASE_WHL}",
            ],
            description="CI runtime venv",
        ),
    ]


def _custom_image_tests():
    return [
        image_builder.create_image_test_component(
            name="praktika-project-image-test",
            commands=[
                "test -d /opt/praktika/work",
                "test -w /opt/praktika/work",
            ],
        ),
    ]


def _image_builders():
    # All recipes share the praktika-controller build component
    # (_praktika_controller_component), whose Image Builder version is taken from
    # the recipe version. Component versions are IMMUTABLE: re-registering an
    # existing name+version silently keeps the old content (see
    # ImageBuilder._ensure_inline_components). So the recipes MUST share one
    # version and bump together -- otherwise a "new" version for one recipe can
    # collide with a praktika-controller version already created by another,
    # shipping a stale build component against fresh test assertions (which is
    # exactly what broke the ubuntu build when awslinux/ubuntu versions skewed).
    #
    # Bump on any change to the baked venv (_runtime_prebuilt_venvs) or the
    # controller component. All recipes share one version and bump together.
    recipe_version = "1.2.11"

    # Full image recipe lives in ci/infrastructure/image_builder.py (project-owned,
    # not hidden in praktika). Baked base venv (_runtime_prebuilt_venvs) carries
    # Praktika + job deps; the controller is baked at the frozen base and
    # force-reinstalled to head at boot (user_data).
    return [
        image_builder.build_awslinux_image(
            name="ci-arm64-image",
            version=recipe_version,
            controller_package=_PRAKTIKA_CONTROLLER_BASE_WHL,
            prebuilt_venvs=_runtime_prebuilt_venvs(),
            instance_types=["c8g.xlarge"],
        ),
        image_builder.build_awslinux_image(
            name="ci-x86_64-image",
            version=recipe_version,
            controller_package=_PRAKTIKA_CONTROLLER_BASE_WHL,
            prebuilt_venvs=_runtime_prebuilt_venvs(),
            instance_types=["c7a.xlarge"],
        ),
        image_builder.build_ubuntu_image(
            name="ci-ubuntu-x86_64-image",
            version=recipe_version,
            controller_package=_PRAKTIKA_CONTROLLER_BASE_WHL,
            prebuilt_venvs=_runtime_prebuilt_venvs(),
            components=_custom_image_tests(),
            instance_types=["c7a.xlarge"],
        ),
    ]


_IMAGE_BUILDERS = _image_builders()
_IMAGE_BUILDERS_BY_NAME = {builder.name: builder for builder in _IMAGE_BUILDERS}
# SSM parameters every runner may read — needed broadly (CI DB connection, docker
# registry creds). Granted to all pools, trusted and untrusted alike.
_RUNNER_ALLOWED_SSM_PARAMETERS = [
    SECRET_CI_DB_CONNECTION,
    SECRET_DOCKER_REGISTRY,
    # external result-export CIDB connection (result_export external_cidb)
    *([SECRET_CI_DB_CONNECTION_EXTERNAL] if SECRET_CI_DB_CONNECTION_EXTERNAL else []),
]
# Trusted-only SSM parameters, tiered like the S3 prefixes below: untrusted pr-*
# pools (which run fork PR code) are NOT granted these. The PyPI release token
# must never be readable by fork code; the release runs on a trusted (non-pr)
# pool. Applied in _runner_pool only when `untrusted` is False.
_TRUSTED_RUNNER_ALLOWED_SSM_PARAMETERS = [
    SECRET_PYPI_TOKEN,  # read by ci/scripts/release.py to twine-upload releases
]
_RUNNER_ALLOWED_SECRETS = []
# Per-trust-tier runner S3 scopes, as positive allow-lists (no Deny carve-outs):
# a tier simply isn't granted what it must not touch, so the boundary reads off
# these lists directly.
#
#   - Untrusted (pr-*) pools run fork PR code: WRITE their own PRs/ tier + the
#     shared ci_cache; READ-ONLY the trusted REFs/ tier (to restore trusted
#     snapshots/cache) and runs/ (poll state.json). No REFs write -> can't poison a
#     trusted run, including its REFs/job-data/ output.
#   - Trusted (non-pr-*) pools run push/main: WRITE REFs/ + ci_cache; READ-ONLY
#     runs/. No PRs/ grant -> never consume untrusted artifacts (best-effort only:
#     the bucket is public-read for the report viewer, so an unsigned request can
#     still fetch a PR object — defense-in-depth, not a hard confidentiality line).
#
# runs/<run_id>/ (state.json, cancel, rerun-request/, resume.lock) is the
# workflow-orchestrator + lambda control plane; runners only READ it, so a job can't
# forge the state.json the partial-rerun handler trusts. Per-job output nests under
# the run's tier (PRs/|REFs//job-data/<run_id>/, see
# praktika.orchestrator.state.JOB_DATA_S3_PREFIX), so these tier grants cover it.
# Bare bucket names are namespaced to praktika-artifacts-eu-north-1 by the deploy sweep.
_UNTRUSTED_RUNNER_S3_PREFIXES = [
    "artifacts-eu-north-1/PRs",         # own (untrusted) report tree + snapshot + merge-base-pin + job-data
    "artifacts-eu-north-1/ci_cache",    # shared cache records + submodule archives
    "artifacts-eu-north-1/ci-results",  # result_export s3_parquet datalake
]
_UNTRUSTED_RUNNER_S3_PREFIXES_READONLY = [
    "artifacts-eu-north-1/REFs",      # read trusted snapshots/cache for restore
    "artifacts-eu-north-1/runs",      # poll state.json
]
_TRUSTED_RUNNER_S3_PREFIXES = [
    "artifacts-eu-north-1/REFs",        # trusted report tree + snapshot + job-data
    "artifacts-eu-north-1/ci_cache",    # shared cache records + submodule archives
    "artifacts-eu-north-1/packages",    # Publish wheel / Publish controller wheel uploads
    "artifacts-eu-north-1/ci-results",  # result_export s3_parquet datalake
]
_TRUSTED_RUNNER_S3_PREFIXES_READONLY = [
    "artifacts-eu-north-1/runs",      # poll state.json
]
_RUNNER_ALLOW_ALL_SSM_PARAMETERS = False
_RUNNER_ALLOW_ALL_SECRETS = False
_RUNNER_ALLOW_ALL_S3_PREFIXES = False
_RUNNER_ALLOW_SSM_DEBUG = False

def _runner_user_data(controller_update_cmd: str) -> str:
    return "\n".join(
        [
            "#!/usr/bin/env bash",
            "set -xeuo pipefail",
            "",
            controller_update_cmd,
            "# Add any host customization you need above this line.",
            "/usr/local/bin/praktika-configure-cloudwatch-agent",
            "/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -c file:/etc/praktika/amazon-cloudwatch-agent.json -s",
            # Praktika itself is installed at run time from the pool's
            # `ext["runtime_source"]` (the run's checkout, `.`), not baked into
            # the base venv here. See praktika/docs/installing-praktika.md.
            "systemctl enable --now praktika-controller",
            "",
        ]
    )


def _runner_pool(
    name: str,
    instance_type: str,
    image_builder: str,
    max_size: int = 10,
    capacity_reserve: int = 1,
    user_data: str = "",
    ext=None,
    untrusted: bool = False,
    runtime_source: str = ".",
    host_metrics: bool = False,
    # Export the controller (+system) logs, grep-able by instance_id, alongside
    # CloudWatch. Value = destination(s): True/"s3_parquet", "cidb", or a list for
    # both. TEST: dual-export to S3 Parquet + CIDB to compare; dial back to True
    # (S3 only) once settled. Needs the CIDB component_logs table applied first.
    log_export=("s3_parquet", "cidb"),
):
    ext = dict(ext) if ext is not None else {}
    # Opt-in CPU/mem/disk metrics to the CWAgent namespace so a runner that dies
    # mid-job leaves a resource curve (OOM vs CPU lockup vs full disk) next to
    # its log stream. Off by default: custom metrics are billed per metric.
    if host_metrics:
        ext["host_metrics"] = True
    if log_export:
        ext["log_export"] = log_export
    # Pick the per-trust-tier S3 scopes (positive allow-lists; see the constants
    # above). Untrusted pr-* pools write their own PRs/ tier, trusted pools write
    # REFs/ — so an untrusted runner simply has no grant to write a trusted run's
    # artifacts (incl. its REFs/job-data/ output). No Deny statements needed.
    s3_rw = _UNTRUSTED_RUNNER_S3_PREFIXES if untrusted else _TRUSTED_RUNNER_S3_PREFIXES
    s3_ro = (
        _UNTRUSTED_RUNNER_S3_PREFIXES_READONLY
        if untrusted
        else _TRUSTED_RUNNER_S3_PREFIXES_READONLY
    )
    # SSM parameters are tiered the same way: trusted pools additionally get the
    # trusted-only set (e.g. the PyPI release token), untrusted pr-* pools do not.
    ssm_parameters = list(_RUNNER_ALLOWED_SSM_PARAMETERS)
    if not untrusted:
        ssm_parameters += _TRUSTED_RUNNER_ALLOWED_SSM_PARAMETERS
    # Praktika is developed in this repo, so by default these pools install
    # Praktika at run time from each run's own checkout (`runtime_source="."`)
    # instead of the AMI-baked version — a PR's Praktika changes are tested by
    # that PR's own CI, and diverged branches each run their own Praktika. The
    # `-base` pool opts out (runtime_source="") to stay pinned to the AMI as a
    # stable reference. See praktika/docs/installing-praktika.md.
    if runtime_source:
        ext["runtime_source"] = runtime_source
    return Components.RunnerPool(
        name=name,
        instance_type=instance_type,
        scaling=Components.RunnerPool.Scaling.Auto,
        size=0,
        max_size=max_size,
        capacity_reserve=capacity_reserve,
        # Close the whole backlog gap in one autoscaler iteration (one instance
        # per queued/in-flight task) instead of the gradual 0.3 ramp, trading
        # transient over-provisioning for the lowest queue wait time.
        scale_coefficient=1.0,
        image_builder=_IMAGE_BUILDERS_BY_NAME[image_builder],
        allowed_ssm_parameters=ssm_parameters,
        allowed_secrets=list(_RUNNER_ALLOWED_SECRETS),
        allowed_s3_prefixes=list(s3_rw),
        allowed_s3_prefixes_readonly=list(s3_ro),
        allow_all_ssm_parameters=_RUNNER_ALLOW_ALL_SSM_PARAMETERS,
        allow_all_secrets=_RUNNER_ALLOW_ALL_SECRETS,
        allow_all_s3_prefixes=_RUNNER_ALLOW_ALL_S3_PREFIXES,
        allow_ssm_debug=_RUNNER_ALLOW_SSM_DEBUG,
        user_data=user_data,
        ext=ext,
    )


# The Code Review job (`praktika review`) calls an OpenAI model on Bedrock via
# the Converse API, which requires bedrock:InvokeModel. Only the dedicated
# code-review runner pool below carries this grant (scoped to Bedrock
# foundation-model / inference-profile resources) -- general job runners stay
# Bedrock-less, so an arbitrary job cannot reach the model API.
_CODE_REVIEW_BEDROCK_IAM_STATEMENT = {
    "Sid": "BedrockRuntimeInference",
    "Effect": "Allow",
    "Action": ["bedrock:InvokeModel"],
    "Resource": [
        "arn:aws:bedrock:*::foundation-model/*",
        "arn:aws:bedrock:*:*:inference-profile/*",
    ],
}

_runner_pools = [
    _runner_pool(
        name="arm-2xsmall",
        instance_type="c7g.medium",
        image_builder="ci-arm64-image",
        host_metrics=True,
        capacity_reserve=3,
        user_data=_runner_user_data(
            "# Update the controller if changed (to test new version w/o image rebuild)\n"
            f"python3 -m pip install --force-reinstall {_PRAKTIKA_CONTROLLER_WHL} --break-system-packages"
        ),
    ),
    _runner_pool(
        name="arm-2xsmall-base",
        instance_type="c7g.medium",
        image_builder="ci-arm64-image",
        # Runs praktika_pr_simple, a pull_request workflow (untrusted), despite the
        # non-"pr-" name — so it must be untrusted: allowed the PRs/ snapshot tier,
        # denied writes to REFs/.
        untrusted=True,
        # Stays pinned to the AMI-baked Praktika (no runtime install) as a stable
        # reference, unlike the other pools which run the checkout's Praktika.
        runtime_source="",
    ),
    _runner_pool(
        name="amd-2xsmall",
        instance_type="c7i.large",
        image_builder="ci-x86_64-image",
        host_metrics=True,
        user_data=_runner_user_data(
            "# Update the controller if changed (to test new version w/o image rebuild)\n"
            f"python3 -m pip install --force-reinstall {_PRAKTIKA_CONTROLLER_WHL} --break-system-packages"
        ),
    ),
    _runner_pool(
        name="amd-2xsmall-ubuntu",
        instance_type="c7i.large",
        image_builder="ci-ubuntu-x86_64-image",
        host_metrics=True,
        user_data=_runner_user_data(
            "# Update the controller if changed (to test new version w/o image rebuild)\n"
            f"python3 -m pip install --ignore-installed {_PRAKTIKA_CONTROLLER_WHL} --break-system-packages"
        ),
    ),
    _runner_pool(
        name="pr-arm-2xsmall",
        instance_type="c7g.medium",
        image_builder="ci-arm64-image",
        capacity_reserve=3,
        untrusted=True,
        user_data=_runner_user_data(
            "# Update the controller if changed (to test new version w/o image rebuild)\n"
            f"python3 -m pip install --force-reinstall {_PRAKTIKA_CONTROLLER_WHL} --break-system-packages"
        ),
    ),
    _runner_pool(
        name="pr-amd-2xsmall",
        instance_type="c7i.large",
        image_builder="ci-x86_64-image",
        untrusted=True,
        user_data=_runner_user_data(
            "# Update the controller if changed (to test new version w/o image rebuild)\n"
            f"python3 -m pip install --force-reinstall {_PRAKTIKA_CONTROLLER_WHL} --break-system-packages"
        ),
    ),
    _runner_pool(
        name="pr-amd-2xsmall-ubuntu",
        instance_type="c7i.large",
        image_builder="ci-ubuntu-x86_64-image",
        untrusted=True,
        user_data=_runner_user_data(
            "# Update the controller if changed (to test new version w/o image rebuild)\n"
            f"python3 -m pip install --ignore-installed {_PRAKTIKA_CONTROLLER_WHL} --break-system-packages"
        ),
    ),
    # Dedicated pool for the AI Code Review job. Identical to arm-2xsmall, plus a
    # scoped bedrock:InvokeModel grant via ext["iam_statements"] so only this
    # pool's role can call the Bedrock model API.
    _runner_pool(
        name="pr-arm-2xsmall-bedrock",
        instance_type="c7g.medium",
        image_builder="ci-arm64-image",
        untrusted=True,
        ext={"iam_statements": [_CODE_REVIEW_BEDROCK_IAM_STATEMENT]},
        user_data=_runner_user_data(
            "# Update the controller if changed (to test new version w/o image rebuild)\n"
            f"python3 -m pip install --force-reinstall {_PRAKTIKA_CONTROLLER_WHL} --break-system-packages"
        ),
    ),
]

# The AI advisor (AI_PROVIDER="bedrock") reaches Claude through Bedrock Runtime,
# which the orchestrator's instance role must be allowed to invoke. Both
# orchestrator pools share one role and get the grant (the base pool doesn't run
# the advisor today, but the permission is harmless there).
_ORCHESTRATOR_BEDROCK_IAM_STATEMENT = {
    "Sid": "BedrockRuntimeInference",
    "Effect": "Allow",
    "Action": ["bedrock:InvokeModel"],
    "Resource": "*",
}

_orchestrator_pool = Components.OrchestratorPool(
    name="workflow-orchestrator",
    instance_type="t4g.xlarge",
    scaling=Components.OrchestratorPool.Scaling.Auto,
    size=0,
    max_size=10,
    capacity_reserve=1,
    image_builder=_IMAGE_BUILDERS_BY_NAME["ci-arm64-image"],
    ext={
        "iam_statements": [_ORCHESTRATOR_BEDROCK_IAM_STATEMENT],
        # No external_pr_autoapprove_paths: with runtime_source="." this
        # orchestrator installs and runs the checkout's Praktika under its
        # trusted IAM role, so autoapproving external-PR pushes (even scoped to
        # `praktika/*`) would let an untrusted head supply the engine. External
        # PRs go through manual approval instead.
        # Ship kernel/OOM/systemd-kill evidence to /praktika/praktika-system so
        # a silently killed controller (e.g. OOM) leaves a trace. See
        # praktika/docs/logging.md.
        "system_logs": True,
        # Ship the orchestrator log to the artifact-bucket datalake as Parquet
        # (chDB), grep-able by instance_id, alongside the CloudWatch streams.
        "log_export": True,
        # Run the orchestrator on the checkout's Praktika (not the AMI-baked
        # version), so PR/branch changes to the engine are exercised in
        # orchestration too. The `-base` orchestrator stays pinned. See
        # praktika/docs/installing-praktika.md.
        "runtime_source": ".",
        # This is the pool that runs "Praktika MainCI" (push to main), so it must
        # accept main push events. The library default is now "no pushes", so list
        # the branch explicitly here; the `-base` pool leaves it unset and thus
        # rejects pushes (it only runs the PR-event "PR Prev Version").
        # Entries are matched exact-or-regex in the webhook Lambda
        # (_is_allowed_push_branch), mirroring the orchestrator; main-test-*
        # branches are allowed so push CI can be exercised off-main (publish jobs
        # self-gate to main, so these never overwrite released wheels).
        "allowed_push_branches": ["main", "main-test-.*"],
    },
    user_data="\n".join(
        [
            "#!/usr/bin/env bash",
            "set -xeuo pipefail",
            "",
            "# Update the controller if changed (to test new version w/o image rebuild)",
            f"python3 -m pip install --force-reinstall {_PRAKTIKA_CONTROLLER_WHL} --break-system-packages",
            "# Add any host customization you need above this line.",
            "/usr/local/bin/praktika-configure-cloudwatch-agent",
            "/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -c file:/etc/praktika/amazon-cloudwatch-agent.json -s",
            # Praktika itself is installed at run time from ext["runtime_source"]
            # ("."), not baked into the base venv here.
            "systemctl enable --now praktika-controller",
            "",
        ]
    ),
)

_orchestrator_pool_base = Components.OrchestratorPool(
    name="workflow-orchestrator-base",
    instance_type="t4g.small",
    scaling=Components.OrchestratorPool.Scaling.Auto,
    size=0,
    max_size=10,
    capacity_reserve=2,
    image_builder=_IMAGE_BUILDERS_BY_NAME["ci-arm64-image"],
    ext={
        "iam_statements": [_ORCHESTRATOR_BEDROCK_IAM_STATEMENT],
        # See praktika/docs/logging.md; captures OOM/kill traces for the controller.
        "system_logs": True,
        # Ship the orchestrator log to the artifact-bucket datalake (chDB -> Parquet),
        # grep-able by instance_id, alongside the CloudWatch streams.
        "log_export": True,
        # This pool only runs the PR-event "PR Prev Version" (orchestrator_filter="base");
        # it has no push workflow. Empty list = the webhook Lambda rejects all push
        # events, so a main push isn't enqueued here only to match nothing and post a
        # spurious "No workflow matched" check. (Same as leaving it unset, but explicit.)
        "allowed_push_branches": [],
    },
)

_cidb_cluster = Components.CIDBCluster(
    instance_type="t4g.large",
    size=1,
)

# Tailnet report proxy + live-job-debug jump host. A single-instance ASG on the
# project VPC that (a) serves reports over the tailnet and (b) hosts the ttyd
# web terminal at /term, SSH-jumping into a running job's runner. VPC / subnet /
# SG are inherited from the project VPC by _apply_pool_defaults, so only the
# tailnet identity + OAuth source are set here. The OAuth client SSM params must
# already exist (created out of band) for the node to join the tailnet at boot.
_s3_proxy = Components.S3Proxy(
    # Report / terminal URL: https://praktika-ci.tail983ac.ts.net/...
    hostname="praktika-ci",
    instance_type="t4g.large",
    # Must match a tag the OAuth client below is authorized for. These creds are
    # shared with the amber project, whose proxy mints keys under this tag, so
    # reuse it (a tag the client can't mint fails the tailnet join at boot).
    tailnet="tail983ac.ts.net",
    tailscale_tag="tag:svc-core-ci-github",
    tailscale_oauth_client_id_ssm="/praktika/tailscale/oauth-client-id",
    tailscale_oauth_client_secret_ssm="/praktika/tailscale/oauth-client-secret",
    # Signer + live-debug wrapper run from this wheel (installed at boot).
    praktika_wheel=_PRAKTIKA_HEAD_WHL,
    # proxied_buckets defaults to every project Storage bucket.
    # Serve ClickHouse over the tailnet, no login. Read endpoints inject a
    # read-only user; the write endpoint injects an external writer (passwordless
    # for the tailnet client — the proxy holds the credential).
    #   /cidb/           -> internal CIDB, read-only `reader` (passwordless by VPC)
    #   /cidb-ext/       -> external staging CH, read-only `play` user
    #   /cidb-ext-write/ -> external staging CH, writer from the blob (INSERT),
    #                       internal=True => VPC-only (runners), NOT via tailscale.
    #                       placeholder creds in praktika-cidb-external-writer;
    #                       set the real writer user/password + create the table.
    proxied_cidbs=[
        Components.S3Proxy.CIDB(
            path="cidb", secret="praktika-cidb-connection", user="reader"
        ),
        Components.S3Proxy.CIDB(
            path="cidb-ext", secret="praktika-cidb-external-reader"
        ),
        Components.S3Proxy.CIDB(
            path="cidb-ext-write",
            secret="praktika-cidb-external-writer",
            internal=True,
        ),
    ],
)

PROJECTS = [
    CloudInfrastructure.Config(
        name="praktika",
        min_praktika_version="0.1.6",
        vpcs=[
            VPC.Config(
                subnets=[
                    VPC.Subnet(availability_zone="eu-north-1a"),
                ],
            )
        ],
        storages=[
            Storage.Config(name="artifacts-eu-north-1", retention_days=90, public=True),
        ],
        report_pages=[
            Components.report_page_config,
        ],
        image_builders=_IMAGE_BUILDERS,
        github_token_minters=[Components.GitHubTokenMinter()],
        orchestrator_pools=[_orchestrator_pool, _orchestrator_pool_base],
        runner_pools=_runner_pools,
        cidb_cluster=_cidb_cluster,
        s3_proxy=_s3_proxy,
    ),
]
