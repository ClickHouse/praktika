"""Tests for stamping the host (instance_id + pool) into a Result's ext:
the `_host_ext` helper, the job-level projection in JobState.published_result,
and the top-level projection in publish_report's top_ext."""
import json
import types

import praktika.orchestrator.state as state_mod
from praktika.orchestrator.state import JobState, JobStatus, _host_ext
from test_rerun_state import _make_state, _FakeS3


def _job(name, runs_on):
    return types.SimpleNamespace(
        name=name, runs_on=runs_on, requires=[], run_after=[], provides=[]
    )


def _js(result, runner_instance_id, runs_on, rerun_count=0, workflow_state=None):
    js = JobState.__new__(JobState)
    js.job = _job("A", runs_on)
    js.result = result
    js.runner_instance_id = runner_instance_id
    js.rerun_count = rerun_count
    js._workflow_state = workflow_state  # None => effective_pool uses own runs_on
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


def test_effective_pool_skips_self_hosted_label():
    # The pool is the first MEANINGFUL runs_on label, matching dispatch's
    # _queue_for_runs_on (self-hosted is a GH runner-group label, not a pool).
    js = _js(
        {"name": "A", "status": "success"},
        runner_instance_id="i-0abc123",
        runs_on=["self-hosted", "arm-small"],
    )
    assert js.effective_pool() == "arm-small"
    assert js.published_result()["ext"]["host"]["pool"] == "arm-small"


def test_effective_pool_uses_chain_effective_route():
    # A job-chain member runs on the chain's effective pool, not its own runs_on.
    ws = types.SimpleNamespace(
        workflow=types.SimpleNamespace(
            job_chain_head_name=lambda name: "HEAD",
            get_job_chain=lambda head: ["HEAD", "A"],  # len > 1 => chained
            job_chain_effective_runs_on=lambda head: ["bedrock-pool"],
        )
    )
    js = _js(
        {"name": "A", "status": "success"},
        runner_instance_id="i-0abc123",
        runs_on=["arm-small"],  # the member's own label, overridden by the chain
        workflow_state=ws,
    )
    assert js.effective_pool() == "bedrock-pool"
    assert js.published_result()["ext"]["host"]["pool"] == "bedrock-pool"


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
    # pool comes from the praktika_pool IMDS tag (via _orchestrator_pool), not env.
    monkeypatch.setattr(state_mod, "_orchestrator_pool", lambda: "workflow-orchestrator")
    top_ext = _publish_and_capture_top_ext(monkeypatch)
    assert top_ext["host"] == {
        "instance_id": "i-orch123",
        "pool": "workflow-orchestrator",
    }


def test_publish_report_no_host_on_local_run(monkeypatch):
    # Local run: no instance id, IMDS unreachable (pool "") -> nothing stamped.
    monkeypatch.delenv("INSTANCE_ID", raising=False)
    monkeypatch.setattr(state_mod, "_orchestrator_pool", lambda: "")
    top_ext = _publish_and_capture_top_ext(monkeypatch)
    assert "host" not in top_ext


def test_publish_report_stamps_host_on_running_row(monkeypatch):
    # In-flight (RUNNING, no terminal result) jobs go through running_rows, not
    # published_result; they must still get ext.host so a stuck job is reachable
    # in the datalake. instance_id appears once the heartbeat sets it.
    import praktika.result as result_mod
    from praktika.result import Result

    captured = {}
    monkeypatch.setattr(
        result_mod._ResultS3,
        "update_workflow_results_inmem",
        staticmethod(lambda *a, **kw: captured.update(kw)),
    )
    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.RUNNING, "B": JobStatus.PENDING})
    state.workflow = types.SimpleNamespace(name="PR", enable_report=True)
    state._report_env_ok = True
    state._summary_result = Result.create_new("PR", Result.Status.RUNNING)
    state.jobs["A"].runner_instance_id = "i-run99"  # heartbeat landed
    state.jobs["A"].job.runs_on = ["arm-small"]
    state.publish_report()

    rows = {r.name: r for r in captured.get("new_sub_results", [])}
    assert rows["A"].ext["host"] == {"instance_id": "i-run99", "pool": "arm-small"}
    # Legacy flat instance_id stays for the live-debug shell link.
    assert rows["A"].ext["instance_id"] == "i-run99"


def test_orchestrator_pool_strips_project_slug(monkeypatch):
    # The praktika_pool tag is slug-namespaced; _orchestrator_pool strips the
    # project slug so it matches the un-namespaced job-level pool (runs_on).
    monkeypatch.setattr(state_mod, "_ORCHESTRATOR_POOL", "")  # reset the cache
    monkeypatch.setattr(state_mod, "_imds", lambda path, **kw: "praktika-workflow-orchestrator")
    monkeypatch.setenv("PRAKTIKA_PROJECT_SLUG", "praktika")
    assert state_mod._orchestrator_pool() == "workflow-orchestrator"


def test_orchestrator_pool_no_slug_passthrough(monkeypatch):
    # Tag not prefixed with the slug -> returned verbatim.
    monkeypatch.setattr(state_mod, "_ORCHESTRATOR_POOL", "")
    monkeypatch.setattr(state_mod, "_imds", lambda path, **kw: "workflow-orchestrator")
    monkeypatch.setenv("PRAKTIKA_PROJECT_SLUG", "praktika")
    assert state_mod._orchestrator_pool() == "workflow-orchestrator"


def test_orchestrator_pool_empty_when_imds_unavailable(monkeypatch):
    monkeypatch.setattr(state_mod, "_ORCHESTRATOR_POOL", "")
    monkeypatch.setattr(state_mod, "_imds", lambda path, **kw: "")
    assert state_mod._orchestrator_pool() == ""


def test_orchestrator_pool_is_cached(monkeypatch):
    # Resolved once: a second call does not hit IMDS again.
    monkeypatch.setattr(state_mod, "_ORCHESTRATOR_POOL", "")
    calls = []

    def _fake_imds(path, **kw):
        calls.append(path)
        return "praktika-arm-small"

    monkeypatch.setattr(state_mod, "_imds", _fake_imds)
    monkeypatch.setenv("PRAKTIKA_PROJECT_SLUG", "praktika")
    assert state_mod._orchestrator_pool() == "arm-small"
    assert state_mod._orchestrator_pool() == "arm-small"
    assert len(calls) == 1


def _read_snapshot(s3):
    for (_bucket, key), body in s3.store.items():
        if key.endswith("state.json"):
            return json.loads(body)
    raise AssertionError("save_snapshot wrote no state.json")


def test_runner_instance_id_survives_snapshot_resume(monkeypatch):
    # Resume round-trip: the runner that produced a terminal job must survive a
    # save_snapshot -> seed_from_snapshot cycle, so re-publishing untouched
    # completed jobs on resume keeps host.instance_id (the log-lookup key).
    s3 = _FakeS3()
    a = _make_state(s3, {"A": JobStatus.SUCCESS})
    a.jobs["A"].runner_instance_id = "i-keep"
    a.save_snapshot()

    snap = _read_snapshot(s3)
    assert snap["jobs"]["A"]["runner_instance_id"] == "i-keep"

    # A fresh orchestrator resumes; runner_instance_id starts None.
    b = _make_state(s3, {"A": JobStatus.SUCCESS})
    b.jobs["A"].runner_instance_id = None
    # Terminal jobs reload their Result from final.json; stub that S3 read.
    monkeypatch.setattr(
        type(b),
        "_load_job_result_from_s3",
        lambda self, name: {"name": name, "status": "success"},
    )
    b.seed_from_snapshot(snap)

    assert b.jobs["A"].runner_instance_id == "i-keep"
    assert (
        b.jobs["A"].published_result()["ext"]["host"]["instance_id"] == "i-keep"
    )
