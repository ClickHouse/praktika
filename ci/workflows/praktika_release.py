"""Praktika Release — manually dispatched release workflow.

Exposes a "Run workflow" button in the GitHub Actions UI (GH_IGNITION engine:
a thin GitHub trigger signs the dispatch inputs and POSTs them to the gh-trigger
lambda; the real job runs on the native Praktika engine, where the runner has the
AWS instance-role credentials the S3 publish needs).

Cutting a release is now an explicit action: merges to main only publish the
floating head wheel (ci/workflows/praktika_push.py); this workflow bumps the
version, tags, writes a changelog, creates a GitHub Release, and publishes the
versioned + latest/compat wheels. See docs/proposals/releases.md.

`dry_run` defaults to "true": a plain dispatch prints the plan and makes no
changes. Set it to "false" to actually cut the release.
"""

from ci.settings.settings import RunnerLabels, SECRET_PYPI_TOKEN
from praktika import Job, Secret, Workflow

_INSTALL_BUILD = (
    "python3 -m pip install --break-system-packages build twine "
    "|| python3 -m pip install build twine"
)

workflow = Workflow.Config(
    name="Praktika Release",
    event=Workflow.Event.DISPATCH,
    engine=Workflow.Engine.GH_IGNITION,
    jobs=[
        Job.Config(
            name="Release",
            runs_on=[RunnerLabels.SMALL_ARM],
            command="python3 ./ci/scripts/release.py",
            pre_hooks=[_INSTALL_BUILD],
            enable_gh_auth=True,
        ),
    ],
    inputs=[
        Workflow.Config.InputConfig(
            name="bump",
            is_required=False,
            default_value="patch",
            description="Next dev version bump after release - patch, minor, or major",
        ),
        Workflow.Config.InputConfig(
            name="dry_run",
            is_required=False,
            default_value="false",
            is_boolean=True,
            description="Dry run - print the plan and make no changes",
        ),
    ],
    secrets=[
        Secret.Config(name=SECRET_PYPI_TOKEN, type=Secret.Type.AWS_SSM_PARAMETER),
    ],
    enable_report=True,
    enable_exit_code_result=True,
)

WORKFLOWS = [workflow]
