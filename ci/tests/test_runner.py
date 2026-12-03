"""End-to-end tests for orchestrator.job_runner.run_job.

Drives the standalone-engine entry point against a feature-rich dummy
workflow so the tests exercise both ``_build_ci_environment`` and
``Runner.run`` (with the full pre/post-run pipeline). Runs in local-fs
S3 mode (``PRAKTIKA_LOCAL_RUN=1``) so no real S3 calls happen.

The dummy workflow is gated behind ``PRAKTIKA_TEST_ACTIVE`` so the
live paths — and the ``native_jobs`` subprocess Config Workflow spawns
— only see it when the test sets the env var. The same env var flips
``ci/settings/_test_overrides.py`` into a mock-Settings mode that
redirects ``Settings.TEMP_DIR`` to ``./ci/tmp/_test_runner`` (so test
state never collides with the outer praktika job's ``./ci/tmp``) and
points ``Settings.SECRET_CI_DB_*`` at non-existent dummy secrets.
"""
import os
import shutil
import unittest
from pathlib import Path
from types import SimpleNamespace


_TEST_TEMP_DIR = "./ci/tmp/_test_runner"
_DUMMY_DB_CONNECTION = "DUMMY_TEST_CI_DB_CONNECTION_NONEXISTENT"


def test_runner_commit_status_posting_is_only_for_non_praktika_engines():
    from praktika.runner import _should_post_commit_status
    from praktika.workflow import Workflow

    assert _should_post_commit_status(
        SimpleNamespace(engine=Workflow.Engine.GH_ACTIONS)
    )
    assert not _should_post_commit_status(
        SimpleNamespace(engine=Workflow.Engine.PRAKTIKA)
    )
    assert _should_post_commit_status(SimpleNamespace(engine="custom-engine"))


def test_workflow_start_time_uses_current_time(monkeypatch):
    from praktika.native_jobs import _resolve_workflow_start_time
    from praktika.utils import Utils

    monkeypatch.setattr(Utils, "timestamp", staticmethod(lambda: 123))

    env = SimpleNamespace(WORKFLOW_START_TIME=0.0, RUN_ID="i-123-456")

    assert _resolve_workflow_start_time(env) == 123


def test_job_python_env_prefers_runtime_paths_before_repo_paths(monkeypatch, tmp_path):
    from praktika.runner import _job_python_env

    monkeypatch.chdir(tmp_path)
    other_path = tmp_path / "other"
    other_path.mkdir()
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([".", str(tmp_path), str(other_path)]),
    )

    env = _job_python_env()
    pythonpath = env["PYTHONPATH"].split(os.pathsep)

    assert env["PYTHONSAFEPATH"] == "1"
    # The native-job subprocess must import the SAME praktika that is running now
    # (the checkout, under the PYTHONPATH runtime model), not a stale installed
    # copy — so the executing package's root is first on the path.
    import praktika

    runtime_root = os.path.dirname(os.path.dirname(os.path.abspath(praktika.__file__)))
    assert pythonpath[0] == runtime_root
    assert "." in pythonpath
    # "./ci" must NOT be on the path: it would let a bare `import praktika`
    # resolve to the repo's vendored ci/praktika instead of the installed one.
    assert "./ci" not in pythonpath
    assert str(other_path) in pythonpath
    assert str(tmp_path) in pythonpath

    site_paths = [
        entry
        for entry in pythonpath[: pythonpath.index(".")]
        if "site-packages" in entry or "dist-packages" in entry
    ]
    assert site_paths


def test_oom_kill_fails_an_otherwise_ok_job(monkeypatch, tmp_path):
    """An OOM during the job fails it even on a clean (exit 0 / OK) Result —
    'green despite an OOM' is the silent failure we surface — and the warning is
    attached. An already-failed status is preserved."""
    from types import SimpleNamespace

    from praktika.result import Result
    from praktika.runner import Runner
    from praktika.settings import Settings

    monkeypatch.setattr(Settings, "TEMP_DIR", str(tmp_path))
    job = SimpleNamespace(name="oomjob")
    proc = SimpleNamespace(
        timeout_exceeded=False, get_latest_log=lambda max_lines=20: ""
    )

    # OK Result + OOM + clean exit -> promoted to ERROR with an OOM warning.
    Result.create_new("oomjob", Result.Status.OK).dump()
    res = Runner._finalize_job_result(
        job,
        proc,
        exit_code=0,
        host_metrics={"oom_kill": 1, "peaks": {"mem_gb": 30}, "mem_total_gb": 32},
    )
    assert res.status == Result.Status.ERROR
    warnings = " ".join(w["message"] for w in (res.ext.get("warnings") or []))
    assert "OOM" in warnings

    # No OOM -> an OK job stays OK.
    Result.create_new("oomjob", Result.Status.OK).dump()
    res_ok = Runner._finalize_job_result(job, proc, exit_code=0, host_metrics={})
    assert res_ok.status == Result.Status.OK

    # Already-failed status is preserved, not rewritten.
    Result.create_new("oomjob", Result.Status.FAIL).dump()
    res_fail = Runner._finalize_job_result(
        job, proc, exit_code=1, host_metrics={"oom_kill": 2}
    )
    assert res_fail.status == Result.Status.FAIL


class TestRunner(unittest.TestCase):
    def setUp(self):
        from praktika.settings import Settings

        # Subprocesses spawned by Runner.run inherit these and run
        # ``ci/settings/_test_overrides.py`` on praktika.settings import.
        # The parent test process imported praktika.settings at unittest
        # discovery time (before this setUp), so the override file's
        # ``if`` branch was False then; mirror its mutations manually.
        os.environ["PRAKTIKA_TEST_ACTIVE"] = "1"
        os.environ["PRAKTIKA_LOCAL_RUN"] = "1"
        Settings.TEMP_DIR = _TEST_TEMP_DIR
        Settings.OUTPUT_DIR = _TEST_TEMP_DIR
        Settings.INPUT_DIR = _TEST_TEMP_DIR
        Settings.SECRET_CI_DB_CONNECTION = _DUMMY_DB_CONNECTION

        # Start from a clean tmp dir so prior runs don't leak state.
        # Settings.TEMP_DIR is now the test-only override, so this
        # cannot touch the outer praktika job's ./ci/tmp.
        if Path(Settings.TEMP_DIR).is_dir():
            shutil.rmtree(Settings.TEMP_DIR)

    def tearDown(self):
        os.environ.pop("PRAKTIKA_TEST_ACTIVE", None)
        os.environ.pop("PRAKTIKA_LOCAL_RUN", None)

    def _bootstrap_workflow_state(self, task):
        """Mimic what Config Workflow's push_pending_ci_report would do
        on a real run: build the env, build a workflow-level Result,
        and dump it to local-fs S3 so subsequent jobs' html hook can
        update it."""
        from praktika.mangle import _get_workflows
        from praktika.orchestrator.job_runner import _build_ci_environment
        from praktika.result import Result, _ResultS3
        from praktika.utils import Utils

        _build_ci_environment(task, job_name=task["job_name"], local_run=True)
        workflow = _get_workflows(name=task["workflow_name"])[0]
        sub_results = [
            Result.create_new(j.name, Result.Status.PENDING)
            for j in workflow.jobs
        ]
        summary = Result.create_new(
            workflow.name, Result.Status.RUNNING, results=sub_results
        )
        summary.start_time = Utils.timestamp()
        summary.dump()
        _ResultS3.copy_result_to_s3_with_version(summary, version=0)
        return workflow

    def test_run_job_full_pipeline_local(self):
        from praktika.orchestrator.job_runner import run_job
        from praktika.result import Result

        task = {
            "workflow_name": "DummyRunnerTest",
            "job_name": "dummy",
            # PR-event shape: pr_number + base_ref + sha.
            "pr_number": 1,
            # Required by _build_ci_environment: event_type is never defaulted,
            # and a pull_request task must carry head_repo (internal PR -> == repo).
            "event_type": "pull_request",
            "head_repo": "test-org/test-repo",
            "base_ref": "main",
            "head_ref": "test-branch",
            "head_sha": "0" * 40,
            "repo": "test-org/test-repo",
        }
        self._bootstrap_workflow_state(task)
        rc = run_job(task, gh_token=None, local=True)
        self.assertEqual(rc, 0, f"run_job returned non-zero exit code [{rc}]")

        result = Result.from_fs("dummy")
        self.assertEqual(
            result.status,
            Result.Status.OK,
            f"Expected OK, got [{result.status}], info: [{result.info}]",
        )
        # After post-run hooks upload result.files to (local-fs) S3,
        # result.files is cleared and uploaded URLs land in result.links.
        self.assertEqual(
            result.files,
            [],
            f"Expected files cleared after upload, got: {result.files}",
        )
        # The S3 key includes both the normalized workflow and job names
        # so artifacts from concurrent workflows don't collide.
        self.assertTrue(
            any(
                "s3_local" in link
                and "/dummyrunnertest/dummy/job.log" in link
                for link in result.links
            ),
            f"Expected job.log under <workflow>/<job>/, got: {result.links}",
        )

    def test_build_ci_environment_prefers_task_commit_over_head(self):
        """In repo-snapshot merge mode HEAD is the synthetic merge commit, so the
        controller carries the real PR branch-head subject/authors on the task.
        _build_ci_environment must prefer them over ``git log HEAD``."""
        from praktika.orchestrator.job_runner import _build_ci_environment

        task = {
            "workflow_name": "DummyRunnerTest",
            "job_name": "dummy",
            "pr_number": 1,
            "event_type": "pull_request",
            "head_repo": "test-org/test-repo",
            "base_ref": "main",
            "head_ref": "test-branch",
            "head_sha": "0" * 40,
            "repo": "test-org/test-repo",
            "commit_message": "real PR head subject",
            "commit_authors": ["dev@example.com"],
        }
        env = _build_ci_environment(task, job_name="dummy", local_run=True)
        self.assertEqual(env.COMMIT_MESSAGE, "real PR head subject")
        self.assertEqual(env.COMMIT_AUTHORS, ["dev@example.com"])
        self.assertEqual(env.JOB_KV_DATA.get("commit_authors"), ["dev@example.com"])

    def test_build_ci_environment_falls_back_to_head_without_task_commit(self):
        """Snapshots/merge disabled: no commit_message on the task -> use the
        actual git HEAD subject of the checked-out tree (unchanged behavior)."""
        from praktika.orchestrator.job_runner import _build_ci_environment

        task = {
            "workflow_name": "DummyRunnerTest",
            "job_name": "dummy",
            "pr_number": 1,
            "event_type": "pull_request",
            "head_repo": "test-org/test-repo",
            "base_ref": "main",
            "head_ref": "test-branch",
            "head_sha": "0" * 40,
            "repo": "test-org/test-repo",
        }
        env = _build_ci_environment(task, job_name="dummy", local_run=True)
        # This repo has a real HEAD, so the subject is non-empty and is NOT the
        # sentinel we use in the override test.
        self.assertNotEqual(env.COMMIT_MESSAGE, "real PR head subject")

    def test_runner_crash_is_recorded_in_job_result(self):
        """A crash inside Runner.run (e.g. _post_run) must land an ERROR
        Result with the traceback, so the orchestrator's check-run / report
        shows the failure instead of a bare, info-less error."""
        from unittest import mock

        from praktika.orchestrator import job_runner
        from praktika.result import Result

        task = {
            "workflow_name": "DummyRunnerTest",
            "job_name": "dummy",
            "pr_number": 1,
            # Required by _build_ci_environment: event_type is never defaulted,
            # and a pull_request task must carry head_repo (internal PR -> == repo).
            "event_type": "pull_request",
            "head_repo": "test-org/test-repo",
            "base_ref": "main",
            "head_ref": "test-branch",
            "head_sha": "0" * 40,
            "repo": "test-org/test-repo",
        }
        self._bootstrap_workflow_state(task)

        def boom(*_a, **_k):
            raise FileNotFoundError(2, "No such file or directory", "")

        with mock.patch.object(job_runner.Runner, "run", boom):
            rc = job_runner.run_job(task, gh_token=None, local=True)

        self.assertEqual(rc, 1)
        result = Result.from_fs("dummy")
        self.assertEqual(result.status, Result.Status.ERROR)
        self.assertIn("Runner crashed", result.info)

    def test_exit_code_result_synthesizes_ok_on_zero_exit(self):
        """enable_exit_code_result=True + script that exits 0 without
        dumping a Result -> synthesized OK Result, run_job rc=0."""
        from praktika.orchestrator.job_runner import run_job
        from praktika.result import Result

        task = {
            "workflow_name": "DummyExitCodeResultTest",
            "job_name": "exit_ok",
            "pr_number": 1,
            # Required by _build_ci_environment: event_type is never defaulted,
            # and a pull_request task must carry head_repo (internal PR -> == repo).
            "event_type": "pull_request",
            "head_repo": "test-org/test-repo",
            "base_ref": "main",
            "head_ref": "test-branch",
            "head_sha": "0" * 40,
            "repo": "test-org/test-repo",
        }
        self._bootstrap_workflow_state(task)
        rc = run_job(task, gh_token=None, local=True)
        self.assertEqual(rc, 0, f"run_job returned non-zero rc [{rc}]")

        result = Result.from_fs("exit_ok")
        self.assertEqual(result.status, Result.Status.OK)
        # Duration should reflect actual job runtime, not zero — pre_run
        # set start_time and update_duration computes now - start_time.
        self.assertIsNotNone(result.duration)
        self.assertGreater(result.duration, 0)

    def test_non_docker_job_does_not_mutate_parent_pythonpath(self):
        from praktika.orchestrator.job_runner import run_job

        os.environ["PYTHONPATH"] = "/existing"
        task = {
            "workflow_name": "DummyExitCodeResultTest",
            "job_name": "exit_ok",
            "pr_number": 1,
            # Required by _build_ci_environment: event_type is never defaulted,
            # and a pull_request task must carry head_repo (internal PR -> == repo).
            "event_type": "pull_request",
            "head_repo": "test-org/test-repo",
            "base_ref": "main",
            "head_ref": "test-branch",
            "head_sha": "0" * 40,
            "repo": "test-org/test-repo",
        }
        self._bootstrap_workflow_state(task)

        try:
            rc = run_job(task, gh_token=None, local=True)
            self.assertEqual(rc, 0, f"run_job returned non-zero rc [{rc}]")
            self.assertEqual(os.environ["PYTHONPATH"], "/existing")
        finally:
            os.environ.pop("PYTHONPATH", None)

    def test_docker_job_mounts_installed_package_dir(self):
        Path(_TEST_TEMP_DIR).mkdir(parents=True, exist_ok=True)

        import sys
        import types
        from unittest import mock

        with mock.patch.dict(sys.modules, {"requests": types.ModuleType("requests")}):
            from praktika import runner

            captured = {}

            class DummyTeePopen:
                def __init__(self, command, **kwargs):
                    captured["command"] = command
                    self.timeout_exceeded = False

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc_val, exc_tb):
                    return False

                def wait(self):
                    return 0

                def get_latest_log(self, max_lines=20):
                    return ""

            staged_package_dir = Path(runner._staged_praktika_package_dir())
            staged_praktika_package = staged_package_dir / "praktika"
            job = SimpleNamespace(
                name="docker-job",
                run_in_docker="example/image:latest",
                timeout=1,
                timeout_shell_cleanup=None,
                enable_gh_auth=False,
                command="echo ok",
            )
            workflow = SimpleNamespace(name="workflow", enable_exit_code_result=False)

            with mock.patch.object(runner, "TeePopen", DummyTeePopen), mock.patch.object(
                runner.Shell, "check", lambda *args, **kwargs: False
            ), mock.patch.object(
                runner.Shell, "run", lambda *args, **kwargs: None
            ), mock.patch.object(
                runner.Result,
                "from_fs",
                staticmethod(
                    lambda *args, **kwargs: SimpleNamespace(
                        is_completed=lambda: True,
                        is_running=lambda: False,
                        is_error=lambda: False,
                        is_skipped=lambda: False,
                        add_ext_key_value=lambda *a, **k: None,
                        set_label=lambda *a, **k: None,
                        dump=lambda: None,
                    )
                ),
            ), mock.patch.object(
                runner._Environment,
                "get",
                staticmethod(
                    lambda: SimpleNamespace(
                        WORKFLOW_CONFIG=None,
                        dump=lambda: None,
                    )
                ),
            ):
                rc = runner.Runner()._run(workflow=workflow, job=job, no_docker=False)

            self.assertEqual(rc, 0)
            self.assertTrue(staged_package_dir.is_dir())
            self.assertTrue(staged_praktika_package.is_dir())
            self.assertIn(
                f"--volume {staged_package_dir}:{staged_package_dir}",
                captured["command"],
            )
            # Staged Praktika dir first (so `import praktika` resolves to the
            # installed copy, not the repo's vendored ci/praktika), then the
            # checkout root so the repo's own `ci.*` modules are importable.
            self.assertIn(
                f"-e PYTHONPATH={staged_package_dir}:{os.getcwd()}",
                captured["command"],
            )
            # Never the bare relative "." form.
            self.assertNotIn("PYTHONPATH=.", captured["command"])

    def test_exit_code_result_synthesizes_fail_on_nonzero_exit(self):
        """enable_exit_code_result=True + script that exits non-zero
        without dumping a Result -> synthesized FAIL Result with the
        exit code embedded in info, run_job rc!=0."""
        from praktika.orchestrator.job_runner import run_job
        from praktika.result import Result

        task = {
            "workflow_name": "DummyExitCodeResultTest",
            "job_name": "exit_fail",
            "pr_number": 1,
            # Required by _build_ci_environment: event_type is never defaulted,
            # and a pull_request task must carry head_repo (internal PR -> == repo).
            "event_type": "pull_request",
            "head_repo": "test-org/test-repo",
            "base_ref": "main",
            "head_ref": "test-branch",
            "head_sha": "0" * 40,
            "repo": "test-org/test-repo",
        }
        self._bootstrap_workflow_state(task)
        rc = run_job(task, gh_token=None, local=True)
        self.assertNotEqual(rc, 0, "non-zero exit must propagate to run_job rc")

        result = Result.from_fs("exit_fail")
        self.assertEqual(result.status, Result.Status.FAIL)
        self.assertIn("exited with code [7]", result.info)
        self.assertIsNotNone(result.duration)
        self.assertGreater(result.duration, 0)

def test_load_final_payload_missing_and_infra_error(monkeypatch):
    """Resume read semantics (job_runner._load_final): a present object -> payload; a
    confirmed-missing key -> None (the member should run); a persistent non-missing S3
    error -> JobChainInfraError after retries, so the chain aborts instead of silently
    re-running an already-finalized member."""
    import io
    import json as _json

    from praktika.orchestrator import job_runner

    monkeypatch.setattr(job_runner.time, "sleep", lambda *_a, **_k: None)

    class _MissingKey(Exception):
        response = {"Error": {"Code": "NoSuchKey"}}

    class _S3:
        def __init__(self, mode):
            self.mode = mode
            self.calls = 0

        def get_object(self, Bucket, Key):
            self.calls += 1
            if self.mode == "ok":
                return {"Body": io.BytesIO(_json.dumps({"rc": 0}).encode())}
            if self.mode == "missing":
                raise _MissingKey()
            raise RuntimeError("throttled")  # non-missing, transient-looking

    assert job_runner._load_final(_S3("ok"), "b", "k") == {"rc": 0}
    assert job_runner._load_final(_S3("missing"), "b", "k") is None

    s3 = _S3("err")
    try:
        job_runner._load_final(s3, "b", "k")
        assert False, "expected JobChainInfraError"
    except job_runner.JobChainInfraError:
        pass
    assert s3.calls == 5  # retried every attempt before raising


def test_write_terminal_failure_reports_publish_outcome(monkeypatch):
    """job_runner._write_terminal_failure returns True once published and False after
    exhausting retries, so the chain can stop + redeliver instead of stranding the
    tail behind a member the orchestrator never sees finalize."""
    from praktika.orchestrator import job_runner

    monkeypatch.setattr(job_runner.time, "sleep", lambda *_a, **_k: None)
    task = {
        "final_state_s3_bucket": "b",
        "final_state_s3_key": "runs/r/m/final.json",
        "job_name": "M",
    }

    class _OkS3:
        def put_object(self, **_):
            return {}

    class _FailS3:
        def __init__(self):
            self.calls = 0

        def put_object(self, **_):
            self.calls += 1
            raise RuntimeError("s3 down")

    assert job_runner._write_terminal_failure(_OkS3(), task, "stalled") is True
    f = _FailS3()
    assert job_runner._write_terminal_failure(f, task, "stalled") is False
    assert f.calls == 5  # retried every attempt before giving up
    # Nothing to publish (no final key) is treated as published.
    assert job_runner._write_terminal_failure(_OkS3(), {"job_name": "M"}, "x") is True


def test_write_infra_target_records_member_coordinates(monkeypatch, tmp_path):
    """job_runner._write_infra_target drops exactly the failed member's final-state
    coordinates (not the whole task) so the controller's give-up write can target it."""
    import json as _json

    from praktika.orchestrator import job_runner
    from praktika.settings import Settings

    monkeypatch.setattr(Settings, "TEMP_DIR", str(tmp_path))
    job_runner._write_infra_target(
        {
            "final_state_s3_bucket": "b",
            "final_state_s3_key": "runs/1/Member/final.json",
            "job_name": "Member",
            "environment": {"ignored": True},
        }
    )
    data = _json.loads((tmp_path / "job_chain_infra_target.json").read_text())
    assert data == {
        "final_state_s3_bucket": "b",
        "final_state_s3_key": "runs/1/Member/final.json",
        "job_name": "Member",
    }


if __name__ == "__main__":
    unittest.main()


def test_infra_target_first_in_flight(monkeypatch, tmp_path):
    """State loaded → first NON-terminal member (skip the SUCCESS head). State
    unreadable → empty target (give-up writes nothing; never corrupt a terminal
    predecessor)."""
    import io
    import json as _json

    from praktika.orchestrator import job_runner
    from praktika.settings import Settings

    monkeypatch.setattr(Settings, "TEMP_DIR", str(tmp_path))
    marker = tmp_path / "job_chain_infra_target.json"
    state = {
        "jobs": {
            "A": {"status": "success"},
            "B": {"status": "running"},
            "C": {"status": "pending"},
        }
    }

    class _OkS3:
        def get_object(self, Bucket, Key):  # noqa: N803
            return {"Body": io.BytesIO(_json.dumps(state).encode())}

    job_runner._write_infra_target_first_in_flight(
        _OkS3(), "bkt", "runs/r/state.json", "r", ["A", "B", "C"]
    )
    data = _json.loads(marker.read_text())
    assert data["job_name"] == "B"
    assert data["final_state_s3_key"] == "runs/r/B/final.json"

    class _FailS3:
        def get_object(self, Bucket, Key):  # noqa: N803
            raise RuntimeError("s3 read down")

    job_runner._write_infra_target_first_in_flight(
        _FailS3(), "bkt", "runs/r/state.json", "r", ["A", "B", "C"]
    )
    data = _json.loads(marker.read_text())
    assert data["final_state_s3_key"] == ""
    assert data["job_name"] == ""
