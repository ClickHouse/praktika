"""Tests for the partial re-run state machinery on WorkflowState:
apply_rerun (reset a failed job + its failed downstream), the state.json
snapshot round-trip (save_snapshot / seed_from_snapshot), and sweep_rerun
(apply + consume S3 re-run requests)."""
import io
import json
import types

from praktika.orchestrator.state import JobState, JobStatus, WorkflowState


class _FakeS3:
    def __init__(self):
        self.store = {}

    def put_object(self, Bucket, Key, Body, **kwargs):  # noqa: N803
        self.store[(Bucket, Key)] = Body

    def get_object(self, Bucket, Key):  # noqa: N803
        if (Bucket, Key) not in self.store:
            raise KeyError(f"NoSuchKey {Key}")
        return {"Body": io.BytesIO(self.store[(Bucket, Key)])}

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.store.pop((Bucket, Key), None)

    def list_objects_v2(self, Bucket, Prefix):  # noqa: N803
        return {
            "Contents": [
                {"Key": k} for (b, k) in self.store if b == Bucket and k.startswith(Prefix)
            ]
        }


def _job(name, always_run=False):
    return types.SimpleNamespace(
        name=name, runs_on=[], requires=[], run_after=[], provides=[], always_run=always_run
    )


def _make_state(s3, statuses, always_run=()):
    """Build a WorkflowState for the linear DAG A -> B -> C with given statuses."""
    state = WorkflowState.__new__(WorkflowState)
    # A -> B -> C is a plain data DAG, not a job chain: each job is its own 1-element
    # chain, so apply_rerun's job chain-driver deferral guard is inert here.
    state.workflow = types.SimpleNamespace(
        name="PR",
        job_chain_head_name=lambda name: name,
        get_job_chain=lambda name: [name],
    )
    state.local_mode = False
    state._s3 = s3
    state._cancel_s3_bucket = "test-bucket"
    state._run_id = "run42"
    state._runs_s3_prefix = "runs/run42"
    state._job_data_s3_prefix = "PRs/job-data/run42"
    state._state_s3_key = "runs/run42/state.json"
    state._rerun_request_prefix = "runs/run42/rerun-request/"
    state._repo = "owner/repo"
    state._head_sha = "a" * 40
    state._pr_number = 7
    state._event_ts = 1000.0
    state._environment = {"WORKFLOW_CONFIG": {}}
    state._snapshot_sha = ""
    state._repo_snapshot_key = ""
    state._ci_config = {}
    state._gh_token = None  # can_post_checks False -> no check API calls
    state.cancelled = False
    # In-memory authoritative summary (seeded by create_initial_report in a real
    # run). None here; the two publish_report tests seed it so the single-writer
    # path doesn't try to lazy-load from S3.
    state._summary_result = None
    state._summary_dirty = False
    state.jobs = {}
    for name, status in statuses.items():
        js = JobState.__new__(JobState)
        js.job = _job(name, always_run=name in always_run)
        js.check = None
        js.status = status
        js.rc = 0 if status == JobStatus.SUCCESS else (1 if status == JobStatus.FAILURE else None)
        js.non_blocking = False
        js.result = None
        js.started_at = None
        js.finished_at = None
        js.last_heartbeat_ts = None
        js.runner_instance_id = None
        js.last_heartbeat_phase = None
        js.attempt = 1
        js.attempt_history = []
        js.stale_flagged = False
        js.filter_reason = None
        js.skip_details_url = None
        js.rerun_count = 0
        js.run_attempt_started_at = 0.0
        js.rerun_is_entry = False
        js.cancel_reason = None
        js._workflow_state = state
        state.jobs[name] = js
    state._deps = {"A": (), "B": ("A",), "C": ("B",)}
    state._dependents = {"A": {"B"}, "B": {"C"}}
    return state


def test_apply_rerun_resets_job_and_failed_downstream():
    s3 = _FakeS3()
    # A failed; its downstream cascade-cancelled.
    state = _make_state(
        s3,
        {"A": JobStatus.FAILURE, "B": JobStatus.CANCELLED, "C": JobStatus.CANCELLED},
    )
    reset, _failed = state.apply_rerun(["A"])
    assert reset == {"A", "B", "C"}
    assert all(state.jobs[n].status == JobStatus.PENDING for n in ("A", "B", "C"))
    # Reset bumps the per-job re-run counter (surfaced in the check output).
    assert state.jobs["A"].rerun_count == 1
    # A second re-run only counts once the job has finished again (the guard
    # skips a job still mid-re-run).
    state.jobs["A"].status = JobStatus.FAILURE
    state.apply_rerun(["A"])
    assert state.jobs["A"].rerun_count == 2


def test_apply_rerun_clears_attempt_history():
    """A re-run must drop the prior run's per-attempt history, else a clean
    re-run would reuse attempt 1's stale `lost` entry and falsely warn."""
    s3 = _FakeS3()
    # The helper wires A -> B -> C dependents, so include the cascade.
    state = _make_state(
        s3,
        {"A": JobStatus.FAILURE, "B": JobStatus.CANCELLED, "C": JobStatus.CANCELLED},
    )
    state.jobs["A"].attempt_history = [
        {
            "attempt": 1,
            "instance_id": "i-dead",
            "pool": "amd-medium",
            "last_phase": "running_job",
            "outcome": "lost (no heartbeat)",
        }
    ]
    state.apply_rerun(["A"])
    assert state.jobs["A"].attempt_history == []


def test_apply_rerun_skips_job_already_rerunning():
    # A job that is not terminal (already reset / re-running) must not be reset
    # again — otherwise a lingering rerun-request would runaway rerun_count.
    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.PENDING, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS})
    reset, _failed = state.apply_rerun(["A"])
    assert reset == set()
    assert state.jobs["A"].rerun_count == 0


def test_apply_rerun_hard_caps_reruns(monkeypatch):
    # A job at the per-job re-run cap is not reset again — the loop backstop.
    import praktika.orchestrator.state as state_mod
    monkeypatch.setattr(state_mod, "MAX_RERUNS_PER_JOB", 5)
    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.FAILURE, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS})
    state.jobs["A"].rerun_count = 5
    reset, _failed = state.apply_rerun(["A"])
    assert reset == set()
    assert state.jobs["A"].status == JobStatus.FAILURE
    assert state.jobs["A"].rerun_count == 5


def test_apply_rerun_leaves_successful_downstream_alone():
    s3 = _FakeS3()
    # B succeeded (e.g. A was a non-blocking failure); it must not be reset.
    state = _make_state(
        s3,
        {"A": JobStatus.FAILURE, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS},
    )
    reset, _failed = state.apply_rerun(["A"])
    assert reset == {"A"}
    assert state.jobs["A"].status == JobStatus.PENDING
    assert state.jobs["B"].status == JobStatus.SUCCESS
    assert state.jobs["C"].status == JobStatus.SUCCESS


def test_apply_rerun_resets_successful_always_run_downstream():
    s3 = _FakeS3()
    # C is always_run (e.g. Finish Workflow): it succeeds even though A failed,
    # so it must still be reset so its aggregate/merge-readiness re-runs.
    state = _make_state(
        s3,
        {"A": JobStatus.FAILURE, "B": JobStatus.CANCELLED, "C": JobStatus.SUCCESS},
        always_run=("C",),
    )
    reset, _failed = state.apply_rerun(["A"])
    assert reset == {"A", "B", "C"}
    assert state.jobs["C"].status == JobStatus.PENDING


def test_reset_deletes_stale_final_json_and_heartbeat():
    s3 = _FakeS3()
    s3.put_object("test-bucket", "PRs/job-data/run42/A/final.json", b"{}")
    s3.put_object("test-bucket", "PRs/job-data/run42/A/heartbeat.json", b"{}")
    state = _make_state(s3, {"A": JobStatus.FAILURE, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS})
    state.apply_rerun(["A"])
    assert ("test-bucket", "PRs/job-data/run42/A/final.json") not in s3.store
    assert ("test-bucket", "PRs/job-data/run42/A/heartbeat.json") not in s3.store


def test_snapshot_roundtrip():
    s3 = _FakeS3()
    state = _make_state(
        s3, {"A": JobStatus.SUCCESS, "B": JobStatus.FAILURE, "C": JobStatus.CANCELLED}
    )
    state.jobs["B"].rc = 1
    state.jobs["B"].rerun_count = 2
    state.save_snapshot(finalized=True)

    raw = s3.store[("test-bucket", "runs/run42/state.json")]
    snap = json.loads(raw)
    assert snap["finalized"] is True
    assert snap["workflow_name"] == "PR"
    assert snap["jobs"]["A"]["status"] == "success"

    fresh = _make_state(s3, {"A": JobStatus.PENDING, "B": JobStatus.PENDING, "C": JobStatus.PENDING})
    fresh.seed_from_snapshot(snap)
    assert fresh.jobs["A"].status == JobStatus.SUCCESS
    assert fresh.jobs["B"].status == JobStatus.FAILURE
    assert fresh.jobs["C"].status == JobStatus.CANCELLED
    assert fresh.jobs["B"].rerun_count == 2
    assert fresh._environment == {"WORKFLOW_CONFIG": {}}


def test_ci_config_frozen_and_preserved_across_resume():
    """The controller-resolved CI config is frozen into run state (first-write-wins),
    persisted in state.json, and restored on resume — so a resumed run reuses the
    original config instead of re-reading SSM."""
    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.SUCCESS})
    state.seed_ci_config({"force_merge_commit": True})
    # First-write-wins: a later env read must not overwrite the frozen value.
    state.seed_ci_config({"force_merge_commit": False})
    assert state._ci_config == {"force_merge_commit": True}
    state.save_snapshot(finalized=True)

    snap = json.loads(s3.store[("test-bucket", "runs/run42/state.json")])
    assert snap["ci_config"] == {"force_merge_commit": True}

    # A resumed orchestrator restores the config from state.json (not SSM).
    fresh = _make_state(s3, {"A": JobStatus.PENDING})
    fresh.seed_from_snapshot(snap)
    assert fresh._ci_config == {"force_merge_commit": True}


def test_sweep_rerun_applies_and_consumes_requests():
    s3 = _FakeS3()
    s3.put_object(
        "test-bucket", "runs/run42/rerun-request/d1.json", json.dumps({"jobs": ["A"]}).encode()
    )
    state = _make_state(
        s3,
        {"A": JobStatus.FAILURE, "B": JobStatus.CANCELLED, "C": JobStatus.CANCELLED},
    )
    changed = state.sweep_rerun()
    assert changed is True
    assert state.jobs["A"].status == JobStatus.PENDING
    assert state.jobs["C"].status == JobStatus.PENDING
    # request consumed
    assert ("test-bucket", "runs/run42/rerun-request/d1.json") not in s3.store
    # snapshot written after reset
    assert ("test-bucket", "runs/run42/state.json") in s3.store


def test_clear_stale_cancel_deletes_markers():
    # A resume of a cancelled run must drop the old cancel-request + kill flag,
    # else the reset job is cancelled immediately.
    s3 = _FakeS3()
    s3.put_object("test-bucket", "runs/run42/cancel-request", b"requested")
    s3.put_object("test-bucket", "runs/run42/cancel", b"cancelled")
    state = _make_state(s3, {"A": JobStatus.FAILURE, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS})
    state._cancel_request_s3_key = "runs/run42/cancel-request"
    state._cancel_s3_key = "runs/run42/cancel"
    state.cancelled = True

    state.clear_stale_cancel()

    assert state.cancelled is False
    assert ("test-bucket", "runs/run42/cancel-request") not in s3.store
    assert ("test-bucket", "runs/run42/cancel") not in s3.store


class _DenyDeleteS3(_FakeS3):
    def __init__(self, deny_substr):
        super().__init__()
        self._deny = deny_substr

    def delete_object(self, Bucket, Key):  # noqa: N803
        if self._deny in Key:
            err = Exception("denied")
            err.response = {"Error": {"Code": "AccessDenied"}}
            raise err
        return super().delete_object(Bucket=Bucket, Key=Key)


class _ReadFailS3(_FakeS3):
    def get_object(self, Bucket, Key):  # noqa: N803
        if "rerun-request" in Key:
            err = Exception("throttled")
            err.response = {"Error": {"Code": "SlowDown"}}
            raise err
        return super().get_object(Bucket=Bucket, Key=Key)


def test_reset_job_not_reset_when_final_delete_fails():
    # If the stale final.json can't be removed, the job must NOT be reset (else a
    # stale completion finishes the new attempt without it running).
    s3 = _DenyDeleteS3("final.json")
    s3.put_object("test-bucket", "PRs/job-data/run42/A/final.json", b"{}")
    state = _make_state(s3, {"A": JobStatus.FAILURE, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS})
    reset, _failed = state.apply_rerun(["A"])
    assert reset == set()
    assert state.jobs["A"].status == JobStatus.FAILURE
    assert state.jobs["A"].rerun_count == 0


def test_sweep_rerun_retains_request_when_reset_fails():
    # A request whose job could not be reset (stale final.json delete failed)
    # must be RETAINED for the next sweep, not silently consumed.
    s3 = _DenyDeleteS3("final.json")
    s3.put_object("test-bucket", "PRs/job-data/run42/A/final.json", b"{}")
    s3.put_object(
        "test-bucket", "runs/run42/rerun-request/d1.json", json.dumps({"jobs": ["A"]}).encode()
    )
    state = _make_state(s3, {"A": JobStatus.FAILURE, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS})
    assert state.sweep_rerun() is False  # nothing reset
    assert state.jobs["A"].status == JobStatus.FAILURE
    # request kept so the re-run is retried, not lost
    assert ("test-bucket", "runs/run42/rerun-request/d1.json") in s3.store


def test_sweep_rerun_consumes_good_request_retains_failed():
    # With two independent requests, the one whose job reset is consumed; the one
    # whose job could not be reset is retained.
    s3 = _DenyDeleteS3("A/final.json")  # only A's final.json delete is denied
    s3.put_object("test-bucket", "PRs/job-data/run42/A/final.json", b"{}")
    s3.put_object("test-bucket", "PRs/job-data/run42/B/final.json", b"{}")
    s3.put_object(
        "test-bucket", "runs/run42/rerun-request/dA.json", json.dumps({"jobs": ["A"]}).encode()
    )
    s3.put_object(
        "test-bucket", "runs/run42/rerun-request/dB.json", json.dumps({"jobs": ["B"]}).encode()
    )
    state = _make_state(s3, {"A": JobStatus.FAILURE, "B": JobStatus.FAILURE, "C": JobStatus.SUCCESS})
    assert state.sweep_rerun() is True  # B reset
    assert state.jobs["B"].status == JobStatus.PENDING
    assert state.jobs["A"].status == JobStatus.FAILURE
    assert ("test-bucket", "runs/run42/rerun-request/dA.json") in s3.store  # retained
    assert ("test-bucket", "runs/run42/rerun-request/dB.json") not in s3.store  # consumed


def test_seed_from_snapshot_reloads_terminal_job_results():
    # Resume must restore each terminal job's serialized result from final.json,
    # so publish_report's usage aggregate stays whole (not clobbered down to the
    # re-run subset) across the resume.
    s3 = _FakeS3()
    src = _make_state(s3, {"A": JobStatus.SUCCESS, "B": JobStatus.FAILURE, "C": JobStatus.PENDING})
    s3.put_object(
        "test-bucket", "PRs/job-data/run42/A/final.json",
        json.dumps({"result": {"name": "A", "status": "OK", "ext": {}}}).encode(),
    )
    s3.put_object(
        "test-bucket", "PRs/job-data/run42/B/final.json",
        json.dumps({"result": {"name": "B", "status": "FAIL", "ext": {}}}).encode(),
    )
    src.save_snapshot(finalized=True)
    snap = json.loads(s3.store[("test-bucket", "runs/run42/state.json")])

    fresh = _make_state(s3, {"A": JobStatus.PENDING, "B": JobStatus.PENDING, "C": JobStatus.PENDING})
    fresh.seed_from_snapshot(snap)
    assert fresh.jobs["A"].result == {"name": "A", "status": "OK", "ext": {}}
    assert fresh.jobs["B"].result == {"name": "B", "status": "FAIL", "ext": {}}
    # A non-terminal job has no final.json to reload — stays None.
    assert fresh.jobs["C"].result is None


def test_sweep_rerun_keeps_unreadable_request():
    # A request key we couldn't read must be left for the next sweep, not deleted.
    s3 = _ReadFailS3()
    s3.put_object("test-bucket", "runs/run42/rerun-request/d1.json", b'{"jobs":["A"]}')
    state = _make_state(s3, {"A": JobStatus.FAILURE, "B": JobStatus.CANCELLED, "C": JobStatus.CANCELLED})
    assert state.sweep_rerun() is False
    assert ("test-bucket", "runs/run42/rerun-request/d1.json") in s3.store


def test_sweep_rerun_no_requests_is_noop():
    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.SUCCESS, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS})
    assert state.sweep_rerun() is False


def test_delete_resume_lock_removes_key():
    s3 = _FakeS3()
    s3.put_object("test-bucket", "runs/run42/resume.lock", b"{}")
    state = _make_state(s3, {"A": JobStatus.SUCCESS, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS})
    state.delete_resume_lock()
    assert ("test-bucket", "runs/run42/resume.lock") not in s3.store
    # Idempotent: deleting an absent lock is a no-op, not an error.
    state.delete_resume_lock()


def test_save_snapshot_required_raises_on_failure(monkeypatch):
    import praktika.orchestrator.state as state_mod
    monkeypatch.setattr(state_mod.time, "sleep", lambda *_: None)

    class _PutFailS3(_FakeS3):
        def put_object(self, Bucket, Key, Body, **k):  # noqa: N803
            raise RuntimeError("s3 down")

    state = _make_state(_PutFailS3(), {"A": JobStatus.SUCCESS, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS})
    # best-effort write: logs, does not raise
    state.save_snapshot(finalized=False)
    # required write: must raise so the caller can abort as INFRA
    raised = False
    try:
        state.save_snapshot(required=True)
    except RuntimeError:
        raised = True
    assert raised


def test_publish_report_aggregates_usage_idempotently(monkeypatch):
    """Orchestrator recomputes the full usage aggregate from each finished job's
    Result and SETs it (replace_usage=True) — so re-publishing every loop is
    idempotent and never multiplies the totals."""
    import dataclasses as dc

    import praktika.result as result_mod
    from praktika.result import Result

    captured = {}
    # publish_report now uses the single-writer in-memory path; capture its
    # kwargs (workflow_result + version come positionally, so accept *a).
    monkeypatch.setattr(
        result_mod._ResultS3,
        "update_workflow_results_inmem",
        staticmethod(lambda *a, **kw: captured.update(kw)),
    )

    s3 = _FakeS3()
    state = _make_state(
        s3, {"A": JobStatus.SUCCESS, "B": JobStatus.SUCCESS, "C": JobStatus.PENDING}
    )
    state.workflow = types.SimpleNamespace(name="PR", enable_report=True)
    state._report_env_ok = True  # short-circuit orchestrator report-env setup
    # Seed the in-memory summary so publish_report skips the lazy S3 load.
    state._summary_result = Result.create_new("PR", Result.Status.RUNNING)

    def _result_dict(name, duration, downloaded, uploaded):
        r = Result.create_new(name, Result.Status.OK)
        r.duration = duration
        r.ext = {
            "storage_usage": {
                "downloaded": downloaded,
                "uploaded": uploaded,
                "downloaded_details": {},
                "uploaded_details": {},
            }
        }
        return dc.asdict(r)

    state.jobs["A"].result = _result_dict("A", 10, 5, 0)
    state.jobs["A"].job.runs_on = ["arm-small"]
    state.jobs["B"].result = _result_dict("B", 20, 3, 7)
    state.jobs["B"].job.runs_on = ["arm-small"]

    state.publish_report()
    assert captured["replace_usage"] is True
    assert {r.name for r in captured["new_sub_results"]} == {"A", "B"}  # only terminal
    assert captured["storage_usage"].downloaded == 8  # 5 + 3
    assert captured["storage_usage"].uploaded == 7  # 0 + 7
    assert captured["compute_usage"].runners_usage["arm-small"] == 30  # 10 + 20

    # Idempotent: a second publish yields the same totals, not doubled.
    captured.clear()
    state.publish_report()
    assert captured["storage_usage"].downloaded == 8
    assert captured["compute_usage"].runners_usage["arm-small"] == 30


def test_publish_report_surfaces_lost_runners_mid_flight(monkeypatch):
    """A still-RUNNING job that already lost an earlier runner surfaces that loss
    as a warning on its RUNNING report row AND on the top summary — in real time,
    before the job reaches a terminal state."""
    import praktika.result as result_mod
    from praktika.result import Result

    captured = {}
    monkeypatch.setattr(
        result_mod._ResultS3,
        "update_workflow_results_inmem",
        staticmethod(lambda *a, **kw: captured.update(kw)),
    )

    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.RUNNING})
    state.workflow = types.SimpleNamespace(name="PR", enable_report=True)
    state._report_env_ok = True
    state._summary_result = Result.create_new("PR", Result.Status.RUNNING)
    state.jobs["A"].started_at = 100.0
    state.jobs["A"].attempt_history = [
        {
            "attempt": 1,
            "instance_id": "i-dead",
            "pool": "amd-medium",
            "last_phase": "running_job",
            "outcome": "lost (no heartbeat)",
        }
    ]

    state.publish_report()

    rows = {r.name: r for r in captured["new_sub_results"]}
    assert rows["A"].status == Result.Status.RUNNING
    row_warnings = (rows["A"].ext or {}).get("warnings") or []
    assert any("i-dead" in w["message"] for w in row_warnings)
    top_msgs = captured.get("report_messages") or []
    assert any(
        "i-dead" in m["message"] and m["kind"] == "warning" for m in top_msgs
    )


def test_publish_report_authors_skipped_rows(monkeypatch):
    """The orchestrator — not the Config job's hook_html.configure — authors the
    cached/filtered SKIPPED rows on the native path (orchestrator-backlog
    "sole summary writer"). A cache hit links to its reused report; a filtered job carries its
    reason. Skipped rows carry no usage (the job never ran)."""
    import dataclasses as dc

    import praktika.result as result_mod
    from praktika.result import Result

    captured = {}
    monkeypatch.setattr(
        result_mod._ResultS3,
        "update_workflow_results_inmem",
        staticmethod(lambda *a, **kw: captured.update(kw)),
    )

    s3 = _FakeS3()
    state = _make_state(
        s3, {"A": JobStatus.SUCCESS, "B": JobStatus.SKIPPED, "C": JobStatus.SKIPPED}
    )
    state.workflow = types.SimpleNamespace(name="PR", enable_report=True)
    state._report_env_ok = True  # short-circuit orchestrator report-env setup
    # Seed the in-memory summary so publish_report skips the lazy S3 load.
    state._summary_result = Result.create_new("PR", Result.Status.RUNNING)

    a = Result.create_new("A", Result.Status.OK)
    a.duration = 10
    state.jobs["A"].result = dc.asdict(a)
    state.jobs["A"].job.runs_on = ["arm-small"]

    # B: cache hit — carries a reused-report link. C: filtered — no link.
    state.jobs["B"].filter_reason = "reused from cache"
    state.jobs["B"].skip_details_url = "https://reports/B"
    state.jobs["C"].filter_reason = "not affected by this diff"
    state.jobs["C"].skip_details_url = None

    state.publish_report()

    rows = {r.name: r for r in captured["new_sub_results"]}
    assert set(rows) == {"A", "B", "C"}
    assert rows["B"].status == Result.Status.SKIPPED
    assert rows["B"].links == ["https://reports/B"]
    assert rows["B"].info == "reused from cache"
    assert rows["C"].status == Result.Status.SKIPPED
    assert not rows["C"].links
    assert rows["C"].info == "not affected by this diff"
    # Only the job that actually ran (A) contributes compute usage.
    assert captured["compute_usage"].runners_usage["arm-small"] == 10


def test_update_workflow_results_inmem_no_download_overwrite_on_change(monkeypatch):
    """Single-writer path: applies updates to the in-memory summary and plain-
    overwrites the object only when the content changed — never re-downloading and
    never versioning (the whole point of orchestrator ownership)."""
    import praktika.result as result_mod
    from praktika.result import Result, _ResultS3

    writes = []
    monkeypatch.setattr(
        result_mod._ResultS3,
        "overwrite_result_to_s3",
        staticmethod(lambda result: writes.append(result.name) or True),
    )

    def _no_download(*a, **k):
        raise AssertionError("in-memory path must not download the summary")

    # Neither the versioned nor the plain download may be called.
    monkeypatch.setattr(
        result_mod._ResultS3, "copy_result_from_s3_with_version", staticmethod(_no_download)
    )
    monkeypatch.setattr(
        result_mod._ResultS3, "copy_result_from_s3", staticmethod(_no_download)
    )
    # Isolate from the filesystem — _apply dumps the summary locally.
    monkeypatch.setattr(Result, "dump", lambda self, *a, **k: None)

    # A real summary always carries its job rows (seeded PENDING by
    # create_initial_report); update_sub_result asserts non-empty results.
    summary = Result.create_new(
        "PR", Result.Status.RUNNING, results=[Result.create_new("A", Result.Status.PENDING)]
    )
    # A's row changes PENDING -> OK -> one overwrite.
    _ResultS3.update_workflow_results_inmem(
        summary, new_sub_results=[Result.create_new("A", Result.Status.OK)]
    )
    assert writes == ["PR"]
    # Re-applying the identical row is a no-op -> no write.
    _ResultS3.update_workflow_results_inmem(
        summary, new_sub_results=[Result.create_new("A", Result.Status.OK)]
    )
    assert writes == ["PR"]


def test_update_workflow_results_inmem_retries_after_failed_overwrite(monkeypatch):
    """A failed overwrite sets dirty; the next publish retries even though the
    in-memory diff now reads 'unchanged' — otherwise S3 would stay stale forever
    (the in-memory copy is already mutated)."""
    import praktika.result as result_mod
    from praktika.result import Result, _ResultS3

    attempts = []

    def _flaky(result):
        attempts.append(result.name)
        if len(attempts) == 1:
            raise RuntimeError("transient S3 error")
        return True

    monkeypatch.setattr(
        result_mod._ResultS3, "overwrite_result_to_s3", staticmethod(_flaky)
    )
    monkeypatch.setattr(Result, "dump", lambda self, *a, **k: None)

    summary = Result.create_new(
        "PR", Result.Status.RUNNING, results=[Result.create_new("A", Result.Status.PENDING)]
    )
    rows = [Result.create_new("A", Result.Status.OK)]
    # First publish: content changed, but the overwrite raises -> dirty.
    dirty = _ResultS3.update_workflow_results_inmem(summary, False, new_sub_results=rows)
    assert dirty is True
    assert attempts == ["PR"]
    # Second publish: identical content (diff reads unchanged), but dirty forces
    # the retry, which now succeeds and clears dirty.
    dirty = _ResultS3.update_workflow_results_inmem(summary, dirty, new_sub_results=rows)
    assert dirty is False
    assert attempts == ["PR", "PR"]


def test_publish_report_overwrites_stale_is_cancelled(monkeypatch):
    """A non-cancelled run publishes is_cancelled=False so a resume of a
    cancelled run overwrites the stale True its summary carried."""
    import dataclasses as dc

    import praktika.result as result_mod
    from praktika.result import Result

    captured = {}
    monkeypatch.setattr(
        result_mod._ResultS3,
        "update_workflow_results_inmem",
        staticmethod(lambda *a, **kw: captured.update(kw)),
    )

    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.SUCCESS, "B": JobStatus.SUCCESS, "C": JobStatus.SUCCESS})
    state.workflow = types.SimpleNamespace(name="PR", enable_report=True)
    state._report_env_ok = True
    state._summary_result = Result.create_new("PR", Result.Status.RUNNING)
    state.cancelled = False
    a = Result.create_new("A", Result.Status.OK)
    a.duration = 1
    state.jobs["A"].result = dc.asdict(a)
    state.jobs["A"].job.runs_on = ["x"]

    state.publish_report()
    assert captured["top_ext"]["is_cancelled"] is False


def test_flush_report_retries_terminal_dirty(monkeypatch):
    """The terminal flush retries a failed final overwrite (no next loop to carry
    the dirty flag) until the summary lands."""
    import praktika.orchestrator.state as state_mod

    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.SUCCESS})
    state._summary_dirty = True
    calls = {"n": 0}

    def _publish():
        calls["n"] += 1
        if calls["n"] >= 2:  # succeeds on the second attempt
            state._summary_dirty = False

    monkeypatch.setattr(state, "publish_report", _publish)
    monkeypatch.setattr(state_mod.time, "sleep", lambda *a, **k: None)

    state.flush_report()
    assert state._summary_dirty is False
    assert calls["n"] == 2


def test_run_native_finalizers_comment_and_cancel(monkeypatch):
    """Orchestrator-side finalizers post the GH summary comment when enabled, and
    skip every side effect on a cancelled run."""
    import praktika.gh as gh_mod
    import praktika.gh_auth as gh_auth_mod
    from praktika.result import Result

    posted = []

    class _FakeSummaryForGH:
        def to_markdown(self, *a, **k):
            return "BODY"

    monkeypatch.setattr(gh_auth_mod.GHAuth, "auth", staticmethod(lambda *a, **k: True))
    monkeypatch.setattr(
        gh_mod.GH.ResultSummaryForGH,
        "from_result",
        classmethod(lambda cls, r, sha="": _FakeSummaryForGH()),
    )
    monkeypatch.setattr(
        gh_mod.GH,
        "post_updateable_comment",
        staticmethod(lambda **k: posted.append(k) or True),
    )

    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.SUCCESS})
    state.workflow = types.SimpleNamespace(
        name="PR",
        enable_report=True,
        enable_gh_summary_comment=True,
        enable_cidb=False,
        enable_automerge=False,
        enable_slack_feed=False,
    )
    state._report_env_ok = True
    state._summary_result = Result.create_new("PR", Result.Status.OK)

    state.run_native_finalizers()
    assert len(posted) == 1

    # Cancelled run: nothing to finalize on a runner, so no side effects.
    posted.clear()
    state.cancelled = True
    state.run_native_finalizers()
    assert posted == []


def test_reset_posts_pending_check_at_reset_time(monkeypatch):
    """On re-run every reset job (target + downstream) gets a fresh QUEUED check
    immediately, so a downstream check doesn't linger stale until it re-runs.

    Verbose mode (the default): every reset job posts a pending check."""
    import praktika.orchestrator.state as state_mod

    monkeypatch.setattr(state_mod.Settings, "JOB_CHECKS_MODE", "verbose", raising=False)
    posted = []
    monkeypatch.setattr(
        state_mod.JobCheckRun,
        "queue",
        staticmethod(
            lambda token, repo, head_sha, name, output=None, external_id=None: (
                posted.append(name),
                types.SimpleNamespace(id=len(posted)),
            )[1]
        ),
    )
    s3 = _FakeS3()
    state = _make_state(
        s3, {"A": JobStatus.FAILURE, "B": JobStatus.CANCELLED, "C": JobStatus.CANCELLED}
    )
    state._gh_token = "tok"  # enable can_post_checks (repo + head_sha already set)
    reset, _failed = state.apply_rerun(["A"])
    assert reset == {"A", "B", "C"}
    assert len(posted) == 3  # a pending check for each reset job, at reset time


def test_reset_minimal_mode_only_previously_checked_job_reposts(monkeypatch):
    """Minimal mode: on re-run, only a reset job that already had a check (i.e. a
    prior attempt posted a red failure check) gets a fresh full-lifecycle check
    to supersede it. Reset downstream jobs that never had a check (cancelled /
    passing) stay silent, so a single root failure does not fan out into
    O(downstream) check writes."""
    import praktika.orchestrator.state as state_mod

    monkeypatch.setattr(state_mod.Settings, "JOB_CHECKS_MODE", "minimal", raising=False)
    posted = []
    monkeypatch.setattr(
        state_mod.JobCheckRun,
        "queue",
        staticmethod(
            lambda token, repo, head_sha, name, output=None, external_id=None: (
                posted.append(name),
                types.SimpleNamespace(id=len(posted)),
            )[1]
        ),
    )
    s3 = _FakeS3()
    state = _make_state(
        s3, {"A": JobStatus.FAILURE, "B": JobStatus.CANCELLED, "C": JobStatus.CANCELLED}
    )
    state._gh_token = "tok"
    # Only A failed and therefore carries a (red) check-run in minimal mode; the
    # cancelled downstream jobs never posted one.
    state.jobs["A"].check = types.SimpleNamespace(id=42)
    reset, _failed = state.apply_rerun(["A"])
    assert reset == {"A", "B", "C"}
    # only the previously-failed job (A) re-posts a check; B/C stay silent
    assert len(posted) == 1 and posted[0].endswith("/ A")


def test_snapshot_target_pinned_from_config_workflow_and_frozen_against_later_jobs():
    # Security: the repo-snapshot target is pinned once (Config Workflow, the DAG
    # root) and must not be redirected by a later untrusted job's WORKFLOW_CONFIG.
    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.PENDING})

    state.apply_workflow_config(
        {
            "snapshot_sha": "m1",
            "repo_snapshot_key": "PRs/repo-snapshot/v1/HASH1.tar.zst",
        }
    )
    assert state._snapshot_sha == "m1"
    assert state._repo_snapshot_key.endswith("HASH1.tar.zst")

    # A subsequent (untrusted) job attempts to redirect the snapshot target.
    state.apply_workflow_config(
        {
            "snapshot_sha": "evil",
            "repo_snapshot_key": "PRs/repo-snapshot/v1/EVIL.tar.zst",
        }
    )
    # Frozen: the attacker's values are ignored.
    assert state._snapshot_sha == "m1"
    assert state._repo_snapshot_key.endswith("HASH1.tar.zst")


def test_seed_repo_snapshot_from_controller_wins_over_config_job():
    # The controller establishes the run's single commit and seeds it BEFORE any
    # job is dispatched. That pin must win: a later job's WORKFLOW_CONFIG (even the
    # Config Workflow re-reporting, or an untrusted job) cannot redirect it.
    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.PENDING})

    state.seed_repo_snapshot("ctrl-merge", "PRs/repo-snapshot/v1/CTRL.tar.zst")
    assert state._snapshot_sha == "ctrl-merge"
    assert state._repo_snapshot_key.endswith("CTRL.tar.zst")

    # Config Workflow (or any later job) reports a different key -> ignored.
    state.apply_workflow_config(
        {
            "snapshot_sha": "other",
            "repo_snapshot_key": "PRs/repo-snapshot/v1/OTHER.tar.zst",
        }
    )
    assert state._snapshot_sha == "ctrl-merge"
    assert state._repo_snapshot_key.endswith("CTRL.tar.zst")


def test_seed_repo_snapshot_is_noop_when_empty():
    # No controller snapshot (feature disabled): seeding empties leaves the pin
    # unset so the Config Workflow's own report can still establish it (fallback).
    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.PENDING})
    state.seed_repo_snapshot("", "")
    assert state._snapshot_sha == ""
    assert state._repo_snapshot_key == ""
    state.apply_workflow_config(
        {"snapshot_sha": "m1", "repo_snapshot_key": "PRs/repo-snapshot/v1/H.tar.zst"}
    )
    assert state._snapshot_sha == "m1"


def test_override_repo_snapshot_replaces_pinned_value():
    # Fresh-base resume: the controller re-merged against the current base and
    # published a new snapshot, which must REPLACE the one loaded from state.json.
    s3 = _FakeS3()
    state = _make_state(s3, {"A": JobStatus.PENDING})
    state.seed_repo_snapshot("orig", "PRs/repo-snapshot/v1/ORIG.tar.zst")

    state.override_repo_snapshot("fresh", "PRs/repo-snapshot/v1/FRESH.tar.zst")
    assert state._snapshot_sha == "fresh"
    assert state._repo_snapshot_key.endswith("FRESH.tar.zst")

    # Empty override is a no-op (a plain resume passes nothing to override).
    state.override_repo_snapshot("", "")
    assert state._snapshot_sha == "fresh"


def test_apply_rerun_defers_job_chain_member_while_driver_active():
    """A re-run must not dispatch a fresh chain driver for a reset job chain member
    while the ORIGINAL driver is still walking the chain — an in-flight later member
    (no final.json yet) would be run a second time. The reset is deferred and
    returned as `failed` so sweep_rerun retries once the driver leaves."""
    s3 = _FakeS3()
    # A -> B -> C are one job chain; A finished (FAILURE), B/C still in flight on the
    # original driver.
    state = _make_state(
        s3,
        {"A": JobStatus.FAILURE, "B": JobStatus.RUNNING, "C": JobStatus.QUEUED},
    )
    state.workflow.job_chain_head_name = lambda name: "A"
    state.workflow.get_job_chain = lambda name: ["A", "B", "C"]

    reset, failed = state.apply_rerun(["A"])
    assert reset == set()
    assert failed == {"A"}  # retained, not consumed
    # Untouched: still terminal, counter not bumped (so no re-dispatch).
    assert state.jobs["A"].status == JobStatus.FAILURE
    assert state.jobs["A"].rerun_count == 0

    # Driver has now left the chain (all members terminal) -> the retry resets A.
    state.jobs["B"].status = JobStatus.SUCCESS
    state.jobs["C"].status = JobStatus.SUCCESS
    reset2, failed2 = state.apply_rerun(["A"])
    assert reset2 == {"A"}
    assert failed2 == set()
    assert state.jobs["A"].status == JobStatus.PENDING
    assert state.jobs["A"].rerun_count == 1


def test_apply_rerun_elects_single_job_chain_entry_despite_count_skew():
    """apply_rerun must elect exactly one chain ENTRY per job chain (the earliest reset
    member), independent of each member's historical rerun_count. Regression for the
    second-driver case: job chain A -> B with counts A=0, B=1 both reset in one batch
    become A=1, B=2; a count-ordering heuristic (pred.rerun_count < self.rerun_count)
    would wrongly flag B as an entry and let it self-dispatch a second driver even
    though A's driver already covers it."""
    s3 = _FakeS3()
    # A -> B are one job chain, both terminal; C is unrelated (SUCCESS, not reset).
    state = _make_state(
        s3,
        {"A": JobStatus.FAILURE, "B": JobStatus.FAILURE, "C": JobStatus.SUCCESS},
    )
    state.workflow.job_chain_head_name = lambda name: "A"
    state.workflow.get_job_chain = lambda name: ["A", "B"]
    # B carries a higher historical count than A (independent earlier reruns).
    state.jobs["B"].rerun_count = 1

    reset, failed = state.apply_rerun(["A", "B"])
    assert reset == {"A", "B"}
    assert failed == set()
    assert state.jobs["A"].rerun_count == 1
    assert state.jobs["B"].rerun_count == 2  # 2 > 1, yet B is NOT the entry
    # Exactly one entry, and it is the earliest chain member.
    assert state.jobs["A"].rerun_is_entry is True
    assert state.jobs["B"].rerun_is_entry is False


def test_get_ready_fail_stop_cascades_chain_members():
    """Fail-stop: a chain predecessor is an ordinary cascading dep, so its blocking
    failure cancels the rest of the chain (no ordering-only exception)."""
    s3 = _FakeS3()
    state = _make_state(
        s3, {"A": JobStatus.FAILURE, "B": JobStatus.PENDING, "C": JobStatus.PENDING}
    )
    state.get_ready()
    assert state.jobs["B"].status == JobStatus.CANCELLED
    assert state.jobs["C"].status == JobStatus.CANCELLED
