"""Tests for stamping the host (instance_id + pool) into a Result's ext:
the `_host_ext` helper, the job-level projection in JobState.published_result,
and the top-level projection in publish_report's top_ext."""
import types

from praktika.orchestrator.state import JobState, JobStatus, _host_ext
from test_rerun_state import _make_state, _FakeS3


def _job(name, runs_on):
    return types.SimpleNamespace(
        name=name, runs_on=runs_on, requires=[], run_after=[], provides=[]
    )


def _js(result, runner_instance_id, runs_on, rerun_count=0):
    js = JobState.__new__(JobState)
    js.job = _job("A", runs_on)
    js.result = result
    js.runner_instance_id = runner_instance_id
    js.rerun_count = rerun_count
    return js


def test_host_ext_none_when_empty():
    # Local run: no instance / no pool -> nothing to stamp.
    assert _host_ext("", "") is None
    assert _host_ext(None, None) is None
    assert _host_ext("  ", "\t") is None


def test_host_ext_strips_and_builds():
    assert _host_ext(" i-abc ", " arm-small ") == {
        "instance_id": "i-abc",
        "pool": "arm-small",
    }
    # Either field alone is enough to stamp; the other stays empty.
    assert _host_ext("i-abc", "") == {"instance_id": "i-abc", "pool": ""}
    assert _host_ext("", "arm-small") == {"instance_id": "", "pool": "arm-small"}


def test_published_result_stamps_host():
    js = _js(
        {"name": "A", "status": "success"},
        runner_instance_id="i-0abc123",
        runs_on=["arm-small"],
    )
    pub = js.published_result()
    assert pub["ext"]["host"] == {"instance_id": "i-0abc123", "pool": "arm-small"}
    # run_attempt is projected alongside; both survive together.
    assert pub["ext"]["run_attempt"] == 1


def test_published_result_joins_multiple_runs_on():
    js = _js(
        {"name": "A", "status": "success"},
        runner_instance_id="i-0abc123",
        runs_on=["style-check", "arm"],
    )
    pub = js.published_result()
    assert pub["ext"]["host"]["pool"] == "style-check, arm"


def test_published_result_no_host_without_instance_or_pool():
    # No runner instance id yet (never heartbeated) and no runs_on: nothing stamped.
    js = _js(
        {"name": "A", "status": "error"},
        runner_instance_id=None,
        runs_on=[],
    )
    pub = js.published_result()
    assert "host" not in pub["ext"]


def test_published_result_pool_only_when_no_instance():
    # runs_on known but the job errored before any runner heartbeat: pool still useful.
    js = _js(
        {"name": "A", "status": "error"},
        runner_instance_id=None,
        runs_on=["arm-small"],
    )
    pub = js.published_result()
    assert pub["ext"]["host"] == {"instance_id": "", "pool": "arm-small"}


def test_published_result_does_not_mutate_stored_result():
    stored = {"name": "A", "status": "success"}
    js = _js(stored, runner_instance_id="i-0abc123", runs_on=["arm-small"])
    js.published_result()
    # published_result works on a deepcopy; the runner's raw result stays plain.
    assert "ext" not in stored


def _publish_and_capture_top_ext(monkeypatch):
    """Run publish_report via the single-writer path and return the captured
    top_ext (the dict merged into the top-level workflow Result's ext)."""
    import praktika.result as result_mod
    from praktika.result import Result

    captured = {}
    monkeypatch.setattr(
        result_mod._ResultS3,
        "update_workflow_results_inmem",
        staticmethod(lambda *a, **kw: captured.update(kw)),
    )
    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.SUCCESS, "B": JobStatus.PENDING})
    state.workflow = types.SimpleNamespace(name="PR", enable_report=True)
    state._report_env_ok = True
    state._summary_result = Result.create_new("PR", Result.Status.RUNNING)
    state.jobs["A"].result = {"name": "A", "status": "success"}
    state.jobs["A"].job.runs_on = ["arm-small"]
    state.publish_report()
    return captured.get("top_ext") or {}


def test_publish_report_stamps_orchestrator_host(monkeypatch):
    monkeypatch.setenv("INSTANCE_ID", "i-orch123")
    monkeypatch.setenv("PRAKTIKA_POOL", "workflow-orchestrator")
    top_ext = _publish_and_capture_top_ext(monkeypatch)
    assert top_ext["host"] == {
        "instance_id": "i-orch123",
        "pool": "workflow-orchestrator",
    }


def test_publish_report_no_host_on_local_run(monkeypatch):
    # Local run: neither env is set -> no host object stamped on the top summary.
    monkeypatch.delenv("INSTANCE_ID", raising=False)
    monkeypatch.delenv("PRAKTIKA_POOL", raising=False)
    top_ext = _publish_and_capture_top_ext(monkeypatch)
    assert "host" not in top_ext
