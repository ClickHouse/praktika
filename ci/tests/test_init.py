import base64
import re
import sys
from types import SimpleNamespace

from praktika.__main__ import create_parser, main
from praktika.interactive import UserPrompt
from praktika.mangle import _get_infra_config, _get_workflows
from praktika.project_init import (
    detect_aws_account_ids,
    detect_aws_profile_account_ids,
    detect_default_branch,
    detect_aws_profiles,
    has_nested_git_repositories,
    has_praktika_project_files,
    _prompt_aws_account_id,
    _prompt_aws_profile,
    run_init_interactive,
    _validate_aws_profile,
)
from praktika.settings import Settings
from praktika.version import current_praktika_version, release_version


EXPECTED_GITHUB_TOKEN_MINTER_PERMISSIONS = {
    "checks": "write",
    "contents": "write",
    "issues": "write",
    "metadata": "read",
    "pages": "write",
    "pull_requests": "write",
    "statuses": "write",
}


def _decode_embedded_file(command: str) -> str:
    payload = command.split("'")[3]
    return base64.b64decode(payload).decode("utf-8")


def _apply_scaffold_settings(tmp_path, monkeypatch):
    """Apply the scaffold's generated settings onto the Settings singleton.

    The infra template reads project values (name, S3 buckets, base venv) from
    Settings.* at load time rather than embedding literals, so _get_infra_config
    needs the scaffold's settings applied — mirroring praktika's real settings
    loader. Monkeypatch restores the host repo's values afterward.
    """
    from praktika.settings import _USER_DEFINED_SETTINGS

    ns: dict = {}
    exec((tmp_path / "ci/settings/settings.py").read_text(encoding="utf8"), ns)
    for name in _USER_DEFINED_SETTINGS:
        if name in ns:
            monkeypatch.setattr(Settings, name, ns[name])


def test_init_parser_supports_command():
    parser = create_parser()
    args = parser.parse_args(["init"])

    assert args.command == "init"


def test_orchestrate_workflow_parser_supports_workflow_name():
    parser = create_parser()
    args = parser.parse_args(["orchestrate", "workflow", "--name", "PR Fast"])

    assert args.command == "orchestrate"
    assert args.orch_command == "workflow"
    assert args.name == "PR Fast"


def test_has_praktika_project_files_detects_markers(tmp_path):
    assert has_praktika_project_files(tmp_path) is False

    settings = tmp_path / "ci/settings/settings.py"
    settings.parent.mkdir(parents=True)
    settings.write_text("AWS_REGION = 'us-east-1'\n", encoding="utf8")

    assert has_praktika_project_files(tmp_path) is True


def test_has_nested_git_repositories_detects_workspace_layout(tmp_path):
    nested_repo = tmp_path / "child-repo"
    nested_repo.mkdir()
    (nested_repo / ".git").mkdir()

    assert has_nested_git_repositories(tmp_path) is True


def test_detect_default_branch_prefers_origin_head(monkeypatch, tmp_path):
    calls = iter(
        [
            SimpleNamespace(returncode=0, stdout="origin/trunk\n"),
            SimpleNamespace(returncode=0, stdout="feature-branch\n"),
        ]
    )

    monkeypatch.setattr(
        "praktika.project_init.subprocess.run",
        lambda *args, **kwargs: next(calls),
    )

    assert detect_default_branch(tmp_path) == "trunk"


def test_detect_aws_profiles_reads_config_and_credentials(tmp_path, monkeypatch):
    aws_dir = tmp_path / ".aws"
    aws_dir.mkdir()
    config_path = aws_dir / "config"
    credentials_path = aws_dir / "credentials"
    config_path.write_text(
        "[default]\nregion=us-east-1\n[profile Box]\nregion=eu-north-1\n",
        encoding="utf8",
    )
    credentials_path.write_text(
        "[personal]\naws_access_key_id=test\naws_secret_access_key=test\n",
        encoding="utf8",
    )

    monkeypatch.setenv("AWS_CONFIG_FILE", str(config_path))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials_path))

    assert detect_aws_profiles() == {"default", "Box", "personal"}


def test_detect_aws_account_ids_reads_values_from_local_aws_files(
    tmp_path, monkeypatch
):
    aws_dir = tmp_path / ".aws"
    aws_dir.mkdir()
    config_path = aws_dir / "config"
    credentials_path = aws_dir / "credentials"
    config_path.write_text(
        "[default]\nsso_account_id=123456789012\n[profile Box]\naccount_id=210987654321\n",
        encoding="utf8",
    )
    credentials_path.write_text(
        "[personal]\naws_access_key_id=test\naws_secret_access_key=test\n",
        encoding="utf8",
    )

    monkeypatch.setenv("AWS_CONFIG_FILE", str(config_path))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials_path))

    assert detect_aws_account_ids() == {"123456789012", "210987654321"}


def test_detect_aws_profile_account_ids_reads_values_per_profile(tmp_path, monkeypatch):
    aws_dir = tmp_path / ".aws"
    aws_dir.mkdir()
    config_path = aws_dir / "config"
    credentials_path = aws_dir / "credentials"
    config_path.write_text(
        "[default]\nsso_account_id=123456789012\n[profile Box]\naccount_id=210987654321\n",
        encoding="utf8",
    )
    credentials_path.write_text(
        "[personal]\naccount_id=609927696493\naws_access_key_id=test\naws_secret_access_key=test\n",
        encoding="utf8",
    )

    monkeypatch.setenv("AWS_CONFIG_FILE", str(config_path))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials_path))

    assert detect_aws_profile_account_ids() == {
        "default": {"123456789012"},
        "Box": {"210987654321"},
        "personal": {"609927696493"},
    }


def test_validate_aws_profile_requires_existing_profile_when_available(monkeypatch):
    monkeypatch.setattr(
        "praktika.project_init.detect_aws_profiles",
        lambda: {"default", "Box"},
    )

    assert _validate_aws_profile("Box") is True
    assert _validate_aws_profile("missing") is False


def test_prompt_aws_profile_retries_with_available_profiles(monkeypatch, capsys):
    answers = iter(["B", "Box"])

    monkeypatch.setattr(
        "praktika.project_init.detect_aws_profiles",
        lambda: {"default", "Box"},
    )
    monkeypatch.setattr(
        UserPrompt,
        "_safe_input",
        staticmethod(lambda _: next(answers)),
    )

    assert _prompt_aws_profile(default="default") == "Box"
    out = capsys.readouterr().out
    assert "Unknown AWS profile [B]" in out
    assert "Available profiles: Box, default" in out


def test_prompt_aws_account_id_auto_uses_profile_match(monkeypatch, capsys):
    monkeypatch.setattr(
        "praktika.project_init.detect_aws_profile_account_ids",
        lambda: {"Box": {"123456789012"}},
    )

    assert _prompt_aws_account_id(profile="Box") == "123456789012"
    out = capsys.readouterr().out
    assert (
        "Using AWS account ID [123456789012] from local config for profile [Box]" in out
    )


def test_prompt_aws_account_id_retries_with_available_account_ids(monkeypatch, capsys):
    answers = iter(["1", "123456789012"])

    monkeypatch.setattr(
        "praktika.project_init.detect_aws_profile_account_ids",
        lambda: {},
    )
    monkeypatch.setattr(
        "praktika.project_init.detect_aws_account_ids",
        lambda: {"123456789012", "210987654321"},
    )
    monkeypatch.setattr(
        UserPrompt,
        "_safe_input",
        staticmethod(lambda _: next(answers)),
    )

    assert _prompt_aws_account_id() == "123456789012"
    out = capsys.readouterr().out
    assert "Invalid AWS account ID [1]" in out
    assert "Available account IDs: 123456789012, 210987654321" in out



def test_run_init_interactive_writes_configs_praktika_can_read(tmp_path, monkeypatch):
    # confirm order: create infrastructure, is_oss, enable_ai, enable_s3_proxy
    confirm_answers = iter([True, False, False, False])
    string_answers = iter(
        [
            "main",
            "us-east-1",
            "us-east-1a",
            "awslinux",
        ]
    )

    monkeypatch.setattr(
        UserPrompt,
        "confirm",
        staticmethod(lambda _: next(confirm_answers)),
    )
    monkeypatch.setattr(
        UserPrompt,
        "get_string",
        staticmethod(lambda *args, **kwargs: next(string_answers)),
    )
    monkeypatch.setattr(
        "praktika.project_init._prompt_aws_profile",
        lambda default="default": "default",
    )
    monkeypatch.setattr(
        "praktika.project_init._prompt_aws_account_id",
        lambda profile="": "123456789012",
    )

    run_init_interactive(tmp_path)

    monkeypatch.syspath_prepend(str(tmp_path))
    module_names = ("ci.settings.settings", "ci.settings")
    missing_module = object()
    previous_modules = {
        module_name: sys.modules.get(module_name, missing_module)
        for module_name in module_names
    }
    for module_name in module_names:
        sys.modules.pop(module_name, None)
    monkeypatch.setattr(
        Settings,
        "WORKFLOWS_DIRECTORY",
        str(tmp_path / "ci/workflows"),
    )
    monkeypatch.setattr(
        Settings,
        "CLOUD_INFRASTRUCTURE_CONFIG_PATH",
        str(tmp_path / "ci/infrastructure/projects.py"),
    )
    _apply_scaffold_settings(tmp_path, monkeypatch)
    monkeypatch.setattr(Settings, "ENABLED_WORKFLOWS", None)
    monkeypatch.setattr(Settings, "DISABLED_WORKFLOWS", None)

    try:
        workflows = _get_workflows(_for_validation_check=True)
        cloud = _get_infra_config()
    finally:
        for module_name in module_names:
            sys.modules.pop(module_name, None)
        for module_name, previous_module in previous_modules.items():
            if previous_module is not missing_module:
                sys.modules[module_name] = previous_module

    def _builder_arch(builder):
        return "arm64" if builder.instance_types[0].startswith("c8g.") else "x86_64"

    builders_by_arch = {
        _builder_arch(builder): builder for builder in cloud.image_builders
    }
    project_slug = re.sub(r"[^a-z0-9]+", "", tmp_path.name.lower())

    assert {workflow.name for workflow in workflows} == {
        "Pull Request CI",
        "Main CI",
    }
    workflows_by_name = {workflow.name: workflow for workflow in workflows}
    assert workflows_by_name["Pull Request CI"].ai_assist is None
    assert all(workflow.enable_cache for workflow in workflows)
    assert (
        workflows_by_name["Pull Request CI"].jobs[0].command
        == "python3 -c 'print(\"hello from praktika\")'"
    )
    assert (
        workflows_by_name["Main CI"].jobs[0].command
        == "python3 -c 'print(\"hello from main ci\")'"
    )
    assert cloud.name == tmp_path.name
    assert cloud.min_praktika_version == release_version(current_praktika_version())
    assert (
        cloud.github_token_minters[0].permissions
        == EXPECTED_GITHUB_TOKEN_MINTER_PERMISSIONS
    )
    # Runners get read+write on the bucket's DATA prefixes only; the trusted
    # control plane (runs/) is read-only and allow_all_s3_prefixes stays off, so a
    # job runner can't overwrite another run's state.json. See project_init.py.
    assert {tuple(pool.allowed_s3_prefixes) for pool in cloud.runner_pools} == {
        (
            f"{project_slug}-artifacts-us-east-1/PRs/*",
            f"{project_slug}-artifacts-us-east-1/REFs/*",
            f"{project_slug}-artifacts-us-east-1/ci_cache/*",
        )
    }
    assert {tuple(pool.allowed_s3_prefixes_readonly) for pool in cloud.runner_pools} == {
        (f"{project_slug}-artifacts-us-east-1/runs/*",)
    }
    assert {tuple(pool.allowed_ssm_parameters) for pool in cloud.runner_pools} == {()}
    assert {tuple(pool.allowed_secrets) for pool in cloud.runner_pools} == {()}
    assert all(pool.allow_all_ssm_parameters for pool in cloud.runner_pools)
    assert all(pool.allow_all_secrets for pool in cloud.runner_pools)
    assert not any(pool.allow_all_s3_prefixes for pool in cloud.runner_pools)
    assert all(pool.allow_ssm_debug is False for pool in cloud.runner_pools)
    assert set(builders_by_arch) == {"arm64", "x86_64"}
    assert all(len(builder.inline_components) == 7 for builder in cloud.image_builders)
    assert {
        arch: builder.instance_profile_name
        for arch, builder in builders_by_arch.items()
    } == {
        "arm64": f"{project_slug}-imagebuilder-profile",
        "x86_64": f"{project_slug}-imagebuilder-profile",
    }
    assert {arch: builder.vpc_name for arch, builder in builders_by_arch.items()} == {
        "arm64": f"{project_slug}-vpc",
        "x86_64": f"{project_slug}-vpc",
    }
    assert {
        arch: builder.security_group_names for arch, builder in builders_by_arch.items()
    } == {
        "arm64": [f"{project_slug}-vpc-sg"],
        "x86_64": [f"{project_slug}-vpc-sg"],
    }
    for builder in cloud.image_builders:
        assert [component["name"] for component in builder.inline_components] == [
            f"{project_slug}-praktika-controller-setup",
            f"{project_slug}-praktika-controller-runtime",
            f"{project_slug}-praktika-controller",
            f"{project_slug}-praktika-log-exporter-src",
            f"{project_slug}-praktika-log-exporter",
            f"{project_slug}-praktika-boot-watchdog-disarm",
            f"{project_slug}-project-image-test",
        ]
        project_test_component = builder.inline_components[6]
        assert project_test_component["phase"] == "test"
        assert project_test_component["commands"] == [
            "test -d /opt/praktika/work",
            "test -w /opt/praktika/work",
        ]
        agent_component = next(
            component
            for component in builder.inline_components
            if component["name"] == f"{project_slug}-praktika-controller"
        )
        cloudwatch_configure = _decode_embedded_file(
            next(
                cmd
                for cmd in agent_component["commands"]
                if "/usr/local/bin/praktika-configure-cloudwatch-agent" in cmd
                and "printf" in cmd
            )
        )
        assert (
            "latest/meta-data/tags/instance/praktika_project_slug"
            in cloudwatch_configure
        )
        assert (
            '"log_group_name": "/${PRAKTIKA_PROJECT_SLUG}/praktika-controller"'
            in cloudwatch_configure
        )
        # Host-install (no-venv) mode: no base venv; Praktika and the project's
        # job deps are baked into host python by the controller-runtime component.
        assert builder.prebuilt_venvs == []
        runtime_component = builder.inline_components[1]
        assert (
            runtime_component["name"]
            == f"{project_slug}-praktika-controller-runtime"
        )
        runtime_cmds = "\n".join(runtime_component["commands"])
        assert "pytest>=7.0.0" in runtime_cmds
        assert "anthropic[bedrock]" not in runtime_cmds
        # Praktika's runtime deps (boto3/PyJWT/cryptography/requests) come from the
        # `infrastructure` extra rather than being enumerated. The scaffolding pins
        # praktika from PyPI at the current release version (dev suffix stripped)
        # so image builds are reproducible.
        version = release_version(current_praktika_version())
        assert f"praktika[infrastructure]=={version}" in runtime_cmds
    assert cloud.orchestrator_pool.vpc_name == f"{project_slug}-vpc"
    assert cloud.orchestrator_pool.launch_template.vpc_name == f"{project_slug}-vpc"
    assert cloud.orchestrator_pool.autoscaling_group.vpc_name == f"{project_slug}-vpc"
    assert {pool.name: pool.vpc_name for pool in cloud.runner_pools} == {
        "arm_2cpu_4g": f"{project_slug}-vpc",
        "amd_2cpu_4g": f"{project_slug}-vpc",
    }
    assert cloud.orchestrator_pool.image_builder is builders_by_arch["arm64"]
    assert (
        cloud.orchestrator_pool.launch_template.image_builder
        is builders_by_arch["arm64"]
    )
    assert {
        pool.name: _builder_arch(pool.image_builder) for pool in cloud.runner_pools
    } == {
        "arm_2cpu_4g": "arm64",
        "amd_2cpu_4g": "x86_64",
    }
    assert {
        pool.name: _builder_arch(pool.launch_template.image_builder)
        for pool in cloud.runner_pools
    } == {
        "arm_2cpu_4g": "arm64",
        "amd_2cpu_4g": "x86_64",
    }
    # The S3 report proxy is opt-in and was declined here.
    assert cloud.s3_proxy is None


def _load_cloud_config_from_scaffold(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    module_names = ("ci.settings.settings", "ci.settings")
    missing_module = object()
    previous_modules = {
        module_name: sys.modules.get(module_name, missing_module)
        for module_name in module_names
    }
    for module_name in module_names:
        sys.modules.pop(module_name, None)
    monkeypatch.setattr(
        Settings,
        "CLOUD_INFRASTRUCTURE_CONFIG_PATH",
        str(tmp_path / "ci/infrastructure/projects.py"),
    )
    _apply_scaffold_settings(tmp_path, monkeypatch)
    try:
        return _get_infra_config()
    finally:
        for module_name in module_names:
            sys.modules.pop(module_name, None)
        for module_name, previous_module in previous_modules.items():
            if previous_module is not missing_module:
                sys.modules[module_name] = previous_module


def test_run_init_interactive_scaffolds_s3_proxy_for_private_project(
    tmp_path, monkeypatch
):
    # confirm order: create infrastructure, is_oss, enable_ai, enable_s3_proxy
    confirm_answers = iter([True, False, False, True])
    string_answers = iter(["main", "eu-north-1", "eu-north-1a", "awslinux"])

    monkeypatch.setattr(
        UserPrompt, "confirm", staticmethod(lambda _: next(confirm_answers))
    )
    monkeypatch.setattr(
        UserPrompt,
        "get_string",
        staticmethod(lambda *args, **kwargs: next(string_answers)),
    )
    monkeypatch.setattr(
        "praktika.project_init._prompt_aws_profile",
        lambda default="default": "default",
    )
    monkeypatch.setattr(
        "praktika.project_init._prompt_aws_account_id",
        lambda profile="": "123456789012",
    )

    run_init_interactive(tmp_path)

    cloud = _load_cloud_config_from_scaffold(tmp_path, monkeypatch)
    project_slug = re.sub(r"[^a-z0-9]+", "", tmp_path.name.lower())

    assert cloud.s3_proxy is not None
    proxy = cloud.s3_proxy
    assert proxy.hostname == f"{project_slug}-ci-reports"
    # Defaults to serving every project Storage bucket.
    assert proxy.proxied_buckets == [f"{project_slug}-artifacts-eu-north-1"]
    assert proxy.autoscaling_group.name == f"{project_slug}-s3-proxy"
    assert proxy.launch_template.vpc_name == f"{project_slug}-vpc"
    assert any(
        lt.name == f"{project_slug}-s3-proxy-lt" for lt in cloud.launch_templates
    )
    assert any(
        asg.name == f"{project_slug}-s3-proxy" for asg in cloud.autoscaling_groups
    )

    # Report links are rewritten to the Tailscale proxy endpoint.
    settings_ns = {}
    exec(
        (tmp_path / "ci/settings/settings.py").read_text(encoding="utf8"),
        settings_ns,
    )
    report_bucket = settings_ns["S3_REPORT_BUCKET"]
    endpoint = settings_ns["S3_BUCKET_TO_HTTP_ENDPOINT"][report_bucket]
    assert endpoint == f"{project_slug}-ci-reports.{settings_ns['TAILSCALE_TAILNET']}/{report_bucket}"
    assert "s3.amazonaws.com" not in endpoint


def test_run_init_interactive_supports_oss_storage_and_ubuntu_images(
    tmp_path, monkeypatch
):
    confirm_answers = iter([True, True, True])
    project_slug = re.sub(r"[^a-z0-9]+", "", tmp_path.name.lower())
    string_answers = iter(
        [
            "main",
            "eu-north-1",
            "eu-north-1a",
            "ubuntu",
        ]
    )

    monkeypatch.setattr(
        UserPrompt,
        "confirm",
        staticmethod(lambda _: next(confirm_answers)),
    )
    monkeypatch.setattr(
        UserPrompt,
        "get_string",
        staticmethod(lambda *args, **kwargs: next(string_answers)),
    )
    monkeypatch.setattr(
        "praktika.project_init._prompt_aws_profile",
        lambda default="default": "default",
    )
    monkeypatch.setattr(
        "praktika.project_init._prompt_aws_account_id",
        lambda profile="": "123456789012",
    )

    run_init_interactive(tmp_path)

    settings_path = tmp_path / "ci/settings/settings.py"
    infra_path = tmp_path / "ci/infrastructure/projects.py"
    settings_text = settings_path.read_text(encoding="utf8")
    infra_text = infra_path.read_text(encoding="utf8")

    assert (
        'S3_ARTIFACT_BUCKET = f"{PROJECT_SLUG}-artifacts-{AWS_REGION}"'
        in settings_text
    )
    # The image recipe lives in the scaffolded, project-owned
    # ci/infrastructure/image_builder.py; projects.py calls build_* from it.
    assert "from ci.infrastructure import image_builder" in infra_text
    assert "image_builder.build_ubuntu_image(" in infra_text
    assert infra_text.count("image_builder.build_ubuntu_image(") == 2
    assert "image_builder.create_image_test_component(" in infra_text
    assert "image_builder.build_awslinux_image(" not in infra_text
    image_builder_text = (
        tmp_path / "ci/infrastructure/image_builder.py"
    ).read_text(encoding="utf8")
    assert "def build_ubuntu_image(" in image_builder_text
    assert "def build_awslinux_image(" in image_builder_text
    assert 'name="artifacts-eu-north-1"' in infra_text
    assert "ai_assist=Workflow.AIAssist.Config(" in (
        tmp_path / "ci/workflows/pull_request.py"
    ).read_text(encoding="utf8")
    assert '"anthropic[bedrock]"' in infra_text
    assert '"Action": ["bedrock:InvokeModel"]' in infra_text
    assert (
        'ext={"allowed_push_branches": [\'main\'], '
        '"allowed_pr_base_branches": [\'main\'], '
        '"system_logs": False, "host_metrics": False, '
        '"iam_statements": [_ORCHESTRATOR_BEDROCK_IAM_STATEMENT]}'
    ) in infra_text
    # Opt-in observability knobs are scaffolded off on every runner pool too.
    assert infra_text.count('ext={"system_logs": False, "host_metrics": False}') == 2
    assert "allowed_ssm_parameters=[]" in infra_text
    assert "allowed_secrets=[]" in infra_text
    assert "allowed_s3_prefixes=_PROJECT_S3_PREFIXES" in infra_text
    assert "allow_all_ssm_parameters=False" in infra_text
    assert infra_text.count("allow_all_ssm_parameters=False") == 2
    assert "allow_all_secrets=False" in infra_text
    assert infra_text.count("allow_all_secrets=False") == 2
    assert "allow_all_s3_prefixes=False" in infra_text
    assert infra_text.count("allow_all_s3_prefixes=False") == 2
    assert "public=True" in infra_text

    compile(settings_text, str(settings_path), "exec")
    compile(infra_text, str(infra_path), "exec")

    monkeypatch.syspath_prepend(str(tmp_path))
    module_names = ("ci.settings.settings", "ci.settings")
    missing_module = object()
    previous_modules = {
        module_name: sys.modules.get(module_name, missing_module)
        for module_name in module_names
    }
    for module_name in module_names:
        sys.modules.pop(module_name, None)
    monkeypatch.setattr(
        Settings,
        "CLOUD_INFRASTRUCTURE_CONFIG_PATH",
        str(tmp_path / "ci/infrastructure/projects.py"),
    )
    _apply_scaffold_settings(tmp_path, monkeypatch)

    try:
        cloud = _get_infra_config()
    finally:
        for module_name in module_names:
            sys.modules.pop(module_name, None)
        for module_name, previous_module in previous_modules.items():
            if previous_module is not missing_module:
                sys.modules[module_name] = previous_module

    assert cloud.storages[0].name == f"{project_slug}-artifacts-eu-north-1"
    assert cloud.storages[0].public is True
    assert {
        component["name"]
        for builder in cloud.image_builders
        for component in builder.inline_components
    } >= {
        f"{project_slug}-praktika-controller-ubuntu-setup",
        f"{project_slug}-praktika-controller-ubuntu-runtime",
        f"{project_slug}-praktika-controller-ubuntu-image-test",
        f"{project_slug}-project-image-test",
    }

    captured_component_names = []

    class _Client:
        def list_components(self, **req):
            return {"componentVersionList": []}

        def create_component(self, **req):
            captured_component_names.append(req["name"])
            return {
                "componentBuildVersionArn": (
                    f"arn:component/{req['name']}/{req['semanticVersion']}/1"
                )
            }

    for builder in cloud.image_builders:
        monkeypatch.setattr(builder, "_client", lambda: _Client())
        builder._ensure_inline_components()

    assert all("." not in name for name in captured_component_names)
    assert f"{project_slug}-project-image-test" in captured_component_names
    # Host-install (no-venv) mode: Praktika is baked into host python by the
    # controller-runtime component, so NO prebaked base-venv component is created.
    assert f"{project_slug}-praktika-controller-ubuntu-runtime" in captured_component_names
    assert not any(name.endswith("-venv") for name in captured_component_names)


def test_run_init_interactive_auto_creates_missing_settings_and_workflow(
    tmp_path, monkeypatch
):
    prompts = []
    answers = {
        "Default branch name": "main",
        "AWS region (for example us-east-1)": "us-east-1",
        "Primary availability zone": "us-east-1a",
    }

    monkeypatch.setattr(
        UserPrompt,
        "confirm",
        staticmethod(lambda question: prompts.append(question) or False),
    )
    monkeypatch.setattr(
        UserPrompt,
        "get_string",
        staticmethod(lambda question, **kwargs: answers[question]),
    )
    monkeypatch.setattr(
        "praktika.project_init._prompt_aws_profile",
        lambda default="default": "default",
    )
    monkeypatch.setattr(
        "praktika.project_init._prompt_aws_account_id",
        lambda profile="": "123456789012",
    )

    written = run_init_interactive(tmp_path)

    written_rel = {path.relative_to(tmp_path).as_posix() for path in written}
    assert written_rel == {
        "ci/settings/settings.py",
        "ci/workflows/pull_request.py",
        "ci/workflows/main_ci.py",
    }
    assert prompts == [
        "Create ci/infrastructure/projects.py? Required only for standalone Praktika CI (not GitHub Actions), and only if this repo should manage the infrastructure.",
        "Is this an OSS project that should use public artifact storage?",
        "Enable AI capabilities for the pull request workflow?",
    ]


def test_main_without_args_prints_help_and_exits():
    try:
        main([])
    except SystemExit as ex:
        assert ex.code == 1


def test_main_orchestrate_without_subcommand_prints_help_and_exits():
    try:
        main(["orchestrate"])
    except SystemExit as ex:
        assert ex.code == 1
