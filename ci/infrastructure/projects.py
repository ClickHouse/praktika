from praktika.infrastructure.cloud import CloudInfrastructure
from praktika.infrastructure import Components, ImageBuilder, Storage, VPC
from ci.settings.settings import SECRET_CI_DB_CONNECTION, SECRET_DOCKER_REGISTRY


_PRAKTIKA_PACKAGE_BASE_URL = (
    "https://praktika-artifacts-eu-north-1.s3.amazonaws.com/packages"
)
# The praktika and praktika-controller wheels are versioned in lockstep (single
# source of truth: `version` in the root pyproject.toml), so one frozen base
# version pins BOTH baked AMI wheels. The baked AMI venv pins this exact version
# so image builds are reproducible and a bump forces a fresh AMI (see
# _image_builders). This is deliberately frozen (it lags head) and only moves on
# an AMI rebake — don't auto-track the head pyproject version.
_PRAKTIKA_BASE_VERSION = "0.1.33"
_PRAKTIKA_BASE_WHL = (
    f"{_PRAKTIKA_PACKAGE_BASE_URL}/praktika-{_PRAKTIKA_BASE_VERSION}-py3-none-any.whl"
)
_PRAKTIKA_CONTROLLER_BASE_WHL = (
    f"{_PRAKTIKA_PACKAGE_BASE_URL}/"
    f"praktika_controller-{_PRAKTIKA_BASE_VERSION}-py3-none-any.whl"
)
# The latest controller wheel uses the same fixed, version-less "latest" S3
# location as praktika. MainCI publish scripts also mirror it to a major.minor
# compat version.
_PRAKTIKA_CONTROLLER_LATEST_WHL_NAME = "praktika_controller-0.0.0-py3-none-any.whl"
_PRAKTIKA_CONTROLLER_WHL = (
    f"{_PRAKTIKA_PACKAGE_BASE_URL}/latest/{_PRAKTIKA_CONTROLLER_LATEST_WHL_NAME}"
)
# The S3/debug proxy pip-installs praktika at boot and runs the SigV4 signer +
# live-debug wrapper as modules (no inlining). Track the version-less "latest"
# alias so the proxy follows main like the controller runtime does.
_PRAKTIKA_LATEST_WHL = (
    f"{_PRAKTIKA_PACKAGE_BASE_URL}/latest/praktika-0.0.0-py3-none-any.whl"
)
_RUNTIME_BASE_VENV = "praktika-runtime"


def _runtime_prebuilt_venvs():
    # The `infrastructure` extra pulls Praktika's runtime deps
    # (boto3/PyJWT/cryptography/requests) automatically; pytest and the Bedrock
    # AI SDK are optional extras the runner/orchestrator need, so list them
    # explicitly. The orchestrator's AI advisor (AI_PROVIDER="bedrock-anthropic") imports
    # `anthropic[bedrock]` lazily at decide() time; baking it into this shared
    # venv keeps it present on every AMI — including the base pool, which has no
    # boot-time user_data to pip-install into (harmless on job runners).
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
            description=(
                "Shared Python base venv: Praktika (+infrastructure extra), "
                "pytest, ruff, and the Bedrock AI SDK"
            ),
        ),
    ]


def _custom_image_tests():
    return [
        Components.create_image_test_component(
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
    # Bump on any change to the baked venv contents (_runtime_prebuilt_venvs) or
    # the baked controller component (_praktika_controller_component).
    recipe_version = "1.0.30"

    return [
        Components.create_awslinux_image_builder_config(
            name="ci-arm64-image",
            version=recipe_version,
            controller_package=_PRAKTIKA_CONTROLLER_BASE_WHL,
            prebuilt_venvs=_runtime_prebuilt_venvs(),
            instance_types=["t4g.xlarge"],
        ),
        Components.create_awslinux_image_builder_config(
            name="ci-x86_64-image",
            version=recipe_version,
            controller_package=_PRAKTIKA_CONTROLLER_BASE_WHL,
            prebuilt_venvs=_runtime_prebuilt_venvs(),
            instance_types=["t3.xlarge"],
        ),
        Components.create_ubuntu_image_builder_config(
            name="ci-ubuntu-x86_64-image",
            version=recipe_version,
            controller_package=_PRAKTIKA_CONTROLLER_BASE_WHL,
            prebuilt_venvs=_runtime_prebuilt_venvs(),
            components=_custom_image_tests(),
            instance_types=["t3.xlarge"],
        ),
    ]


_IMAGE_BUILDERS = _image_builders()
_IMAGE_BUILDERS_BY_NAME = {builder.name: builder for builder in _IMAGE_BUILDERS}
_RUNNER_ALLOWED_SSM_PARAMETERS = [
    SECRET_CI_DB_CONNECTION,
    SECRET_DOCKER_REGISTRY,
]
_RUNNER_ALLOWED_SECRETS = []
# Runner instance roles get read+write on the artifact bucket's DATA prefixes
# only — NOT the trusted run-control plane (runs/<run_id>/: state.json, cancel,
# cancel-request, rerun-request/, resume.lock), which belongs to the
# workflow-orchestrator role + webhook lambda. A job runner must not be able to
# overwrite ANOTHER run's state.json: the partial-rerun handler trusts it for PR
# authorization (event_type + repo_snapshot_key gate the live-head / fork checks).
# runs/ is granted read-only below so runners can still poll state.json. Enumerated
# (not whole-bucket / allow_all) so the trust boundary is visible here. Per-job
# output nests under the run's tier (PRs/|REFs//job-data/<run_id>/, see
# praktika.orchestrator.state.JOB_DATA_S3_PREFIX), so it is covered by the PRs//REFs/
# grants below AND by the per-pool trust Deny: untrusted pr-* pools are denied
# *write* to the trusted REFs/ tier (and trusted pools denied PRs/), which also
# stops a job forging another TIER's final.json. Bare bucket names are namespaced
# to praktika-artifacts-eu-north-1 by the deploy sweep.
_RUNNER_ALLOWED_S3_PREFIXES = [
    "artifacts-eu-north-1/PRs",       # PR report tree + repo-snapshot + merge-base-pin + job-data
    "artifacts-eu-north-1/REFs",      # push report tree + repo-snapshot + job-data
    "artifacts-eu-north-1/ci_cache",  # cache success records + submodule archives
]
# Trusted control plane — runners poll state.json; read-only, never write.
_RUNNER_ALLOWED_S3_PREFIXES_READONLY = [
    "artifacts-eu-north-1/runs",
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


# OSS trust boundary: the bucket-wide runner grant is carved back per pool so
# untrusted pr-* pools can't WRITE the trusted REFs/* tier (no poisoning) and
# trusted pools can't WRITE the untrusted PRs/* tier. The WRITE denies are the
# enforced integrity boundary. The trusted no-READ of PRs/* is only best-effort:
# the bucket is public-read (for the report viewer), so a trusted job could still
# fetch a PR object via an unsigned request that bypasses this identity-policy
# Deny — treat it as defense-in-depth, not a hard confidentiality boundary.
# Snapshots nest under these prefixes, so one per-tier rule covers both. Bare
# bucket names are namespaced to praktika-artifacts-eu-north-1 by the deploy sweep.
_UNTRUSTED_DENY_WRITE_TRUSTED_STATEMENT = {
    "Sid": "DenyUntrustedWriteToTrusted",
    "Effect": "Deny",
    "Action": [
        "s3:PutObject",
        "s3:PutObjectTagging",
        "s3:DeleteObject",
        "s3:AbortMultipartUpload",
    ],
    "Resource": "arn:aws:s3:::artifacts-eu-north-1/REFs/*",
}
_TRUSTED_DENY_ACCESS_UNTRUSTED_STATEMENT = {
    "Sid": "DenyTrustedAccessToUntrusted",
    "Effect": "Deny",
    "Action": [
        "s3:GetObject",
        "s3:GetObjectTagging",
        "s3:PutObject",
        "s3:PutObjectTagging",
        "s3:DeleteObject",
        "s3:AbortMultipartUpload",
    ],
    "Resource": "arn:aws:s3:::artifacts-eu-north-1/PRs/*",
}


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
):
    ext = dict(ext) if ext is not None else {}
    # Opt-in CPU/mem/disk metrics to the CWAgent namespace so a runner that dies
    # mid-job leaves a resource curve (OOM vs CPU lockup vs full disk) next to
    # its log stream. Off by default: custom metrics are billed per metric.
    if host_metrics:
        ext["host_metrics"] = True
    # Append (don't replace) so pools that already carry ext statements (e.g. the
    # bedrock pool) keep them.
    trust_deny = (
        _UNTRUSTED_DENY_WRITE_TRUSTED_STATEMENT
        if untrusted
        else _TRUSTED_DENY_ACCESS_UNTRUSTED_STATEMENT
    )
    ext["iam_statements"] = list(ext.get("iam_statements", [])) + [trust_deny]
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
        allowed_ssm_parameters=list(_RUNNER_ALLOWED_SSM_PARAMETERS),
        allowed_secrets=list(_RUNNER_ALLOWED_SECRETS),
        allowed_s3_prefixes=list(_RUNNER_ALLOWED_S3_PREFIXES),
        allowed_s3_prefixes_readonly=list(_RUNNER_ALLOWED_S3_PREFIXES_READONLY),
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
    praktika_wheel=_PRAKTIKA_LATEST_WHL,
    # proxied_buckets defaults to every project Storage bucket.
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
