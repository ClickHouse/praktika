"""Tests for WorkflowState.sweep_liveness — the orchestrator's S3-heartbeat
based pickup detector and dead-job detector.

Rules under test:
  1. QUEUED + heartbeat seen → RUNNING.
  2. RUNNING + heartbeat age > HEARTBEAT_TIMEOUT_S → fail_dead.
  3. QUEUED + no heartbeat ever + age since kick > RUNNER_PICKUP_TIMEOUT_S
     → fail_dead.
A fresh QUEUED job (within grace, no heartbeat yet) must stay QUEUED.

The S3 client is faked with a dict-backed stub so the tests don't need
boto3 or network access. ``_make_queued_state`` builds a minimal
WorkflowState with one or more QUEUED jobs and a stubbed _s3 — enough
surface for sweep_liveness without booting the full DAG init.
"""

import io
import json
import time
import types

import pytest

from praktika.orchestrator import state as state_mod
from praktika.orchestrator.state import (
    HEARTBEAT_STALL_S,
    HEARTBEAT_TIMEOUT_S,
    JobState,
    JobStatus,
    RUNNER_PICKUP_TIMEOUT_S,
    WorkflowState,
    _normalize_job_name_for_s3,
)


class _FakeS3:
    """Minimal in-memory get_object stub (returns bytes wrapped in a
    Body-like object). Missing keys raise the same way moto/boto would."""

    def __init__(self, store=None):
        self._store = store or {}

    def put(self, bucket, key, body):
        self._store[(bucket, key)] = body

    def get_object(self, Bucket, Key):  # noqa: N803 — boto3 signature
        if (Bucket, Key) not in self._store:
            raise KeyError(f"NoSuchKey {Bucket}/{Key}")
        return {"Body": io.BytesIO(self._store[(Bucket, Key)])}


def _make_queued_state(job_names, started_at_offsets, fake_s3, run_id="run42"):
    """Build a WorkflowState with the given jobs already QUEUED.

    ``started_at_offsets`` is a dict {name: seconds_ago} for each job's
    ``started_at`` relative to ``time.time()``.
    """
    state = WorkflowState.__new__(WorkflowState)
    state.jobs = {}
    state._deps = {}
    state._s3 = fake_s3
    state._cancel_s3_bucket = "test-bucket"
    state._run_id = run_id
    state._runs_s3_prefix = f"runs/{run_id}"
    state.local_mode = False
    state.cancelled = False
    now = time.time()
    for name in job_names:
        js = JobState.__new__(JobState)
        js.job = types.SimpleNamespace(
            name=name,
            runs_on=[],
            requires=[],
            run_after=[],
            provides=[],
            always_run=False,
        )
        js.check = None
        js.status = JobStatus.QUEUED
        js.rc = None
        js.started_at = now - started_at_offsets[name]
        js.finished_at = None
        js.filter_reason = None
        js.skip_details_url = None
        js.last_heartbeat_ts = None
        js.last_heartbeat_phase = None
        js.runner_instance_id = None
        js.attempt = 1
        js.attempt_history = []
        js.stale_flagged = False
        js.rerun_count = 0
        js.result = None
        js._workflow_state = state
        state.jobs[name] = js
    return state


def _put_heartbeat(fake_s3, run_id, job_name, ts, **fields):
    key = f"runs/{run_id}/{_normalize_job_name_for_s3(job_name)}/heartbeat.json"
    body = {"ts": ts, "status": "running"}
    body.update(fields)
    fake_s3.put("test-bucket", key, json.dumps(body).encode())


class _FakeCheck:
    def __init__(self):
        self.in_progress = []
        self.updated = []
        self.completed = []

    def set_in_progress(self, output=None, details_url=None):
        self.in_progress.append({"output": output, "details_url": details_url})

    def update(self, output=None, details_url=None, status=None, conclusion=None):
        self.updated.append(
            {
                "output": output,
                "details_url": details_url,
                "status": status,
                "conclusion": conclusion,
            }
        )

    def complete(self, conclusion, output=None, details_url=None, actions=None):
        self.completed.append(
            {"conclusion": conclusion, "output": output, "details_url": details_url}
        )


def test_queued_check_output_names_state_and_pool(monkeypatch):
    job = types.SimpleNamespace(name="A", runs_on=["arm-small"])
    js = JobState(
        job,
        workflow_state=types.SimpleNamespace(
            can_post_checks=True,
            workflow=types.SimpleNamespace(name="CI"),
            _gh_token="token",
            _repo="org/repo",
            _head_sha="sha",
        ),
    )
    calls = []

    def fake_queue(token, repo, head_sha, name, output=None, external_id=None):
        calls.append(
            {
                "token": token,
                "repo": repo,
                "head_sha": head_sha,
                "name": name,
                "output": output,
            }
        )
        return _FakeCheck()

    monkeypatch.setattr(state_mod.JobCheckRun, "queue", fake_queue)

    js._create_check()

    assert calls == [
        {
            "token": "token",
            "repo": "org/repo",
            "head_sha": "sha",
            "name": "CI / A",
            "output": {
                "title": "QUEUED",
                "summary": "QUEUED: job dispatched to runner pool `arm-small`.",
            },
        }
    ]


def test_dispatch_failure_to_undeployed_pool_gives_clear_message(monkeypatch):
    """A job kicked to a pool whose SQS queue does not exist must fail with a
    clear check message (not the stale QUEUED summary), hinting the pool is
    likely not deployed."""
    job = types.SimpleNamespace(
        name="Code Review", runs_on=["arm-2xsmall-bedrock"], always_run=False
    )
    fake_check = _FakeCheck()
    ws = types.SimpleNamespace(
        can_post_checks=True,
        workflow=types.SimpleNamespace(
            name="CI",
            # Non-job chain job: kick() consults these to decide dispatch routing
            # (a 1-element chain means "not a job chain").
            job_chain_head_name=lambda name: name,
            get_job_chain=lambda name: [name],
            job_chain_effective_runs_on=lambda name: ["arm-2xsmall-bedrock"],
        ),
        _gh_token="token",
        _repo="org/repo",
        _head_sha="sha",
        local_mode=False,
        # Queue does not exist -> get_queue_url raised -> (False, reason).
        _dispatch=lambda job_state, target: (
            False,
            "QueueDoesNotExist: The specified queue does not exist.",
        ),
    )
    monkeypatch.setattr(state_mod.JobCheckRun, "queue", lambda *a, **k: fake_check)

    js = JobState(job, workflow_state=ws)
    js.status = JobStatus.READY
    js.kick()

    assert js.status == JobStatus.FAILURE
    assert fake_check.completed, "check must be completed, not left QUEUED"
    last = fake_check.completed[-1]
    assert last["conclusion"] == "failure"
    assert last["output"]["title"] == "Dispatch failed"
    summary = last["output"]["summary"]
    assert "not configured or not deployed" in summary
    assert "arm-2xsmall-bedrock" in summary
    assert "QUEUED: job dispatched" not in summary


def test_fresh_queued_job_stays_queued():
    """No heartbeat yet, kicked seconds ago — must NOT be marked dead."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": 5}, s3)
    state.sweep_liveness()
    assert state.jobs["A"].status == JobStatus.QUEUED


def test_pickup_timeout_expired_with_no_heartbeat_marks_dead():
    """Job queued longer than RUNNER_PICKUP_TIMEOUT_S with no heartbeat → FAILURE."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": RUNNER_PICKUP_TIMEOUT_S + 30}, s3)
    state.sweep_liveness()
    assert state.jobs["A"].status == JobStatus.FAILURE
    assert state.jobs["A"].rc == 1


def test_transient_heartbeat_read_error_does_not_mark_dead():
    """Unknown S3 read errors should not be treated as a missing heartbeat."""

    class _TransientS3:
        def get_object(self, **_):
            raise RuntimeError("temporary")

    state = _make_queued_state(
        ["A"], {"A": RUNNER_PICKUP_TIMEOUT_S + 30}, _TransientS3()
    )

    state.sweep_liveness()

    assert state.jobs["A"].status == JobStatus.QUEUED


def test_pickup_grace_reason_mentions_runner_pool():
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": RUNNER_PICKUP_TIMEOUT_S + 30}, s3)
    state.jobs["A"].job.runs_on = ["arm-2xsmall"]
    reasons = []
    state.jobs["A"].fail_dead = reasons.append

    state.sweep_liveness()

    assert reasons == [
        (
            "runner pool `arm-2xsmall` never started job "
            f"(no heartbeat in {RUNNER_PICKUP_TIMEOUT_S + 30}s, "
            f"timeout={RUNNER_PICKUP_TIMEOUT_S}s)"
        )
    ]


def test_within_pickup_grace_with_no_heartbeat_stays_queued():
    """Queue/ASG delays must not be flagged before grace expires."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": RUNNER_PICKUP_TIMEOUT_S - 30}, s3)
    state.sweep_liveness()
    assert state.jobs["A"].status == JobStatus.QUEUED


def test_recent_heartbeat_marks_job_running():
    """Heartbeat was within the dead threshold — job is alive."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": RUNNER_PICKUP_TIMEOUT_S + 60}, s3)
    _put_heartbeat(s3, "run42", "A", time.time() - 10)
    state.sweep_liveness()
    assert state.jobs["A"].status == JobStatus.RUNNING
    assert state.jobs["A"].last_heartbeat_ts is not None


def test_heartbeat_sets_check_in_progress_with_runner_id():
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": 5}, s3)
    check = _FakeCheck()
    state.jobs["A"].check = check
    key = f"runs/run42/{_normalize_job_name_for_s3('A')}/heartbeat.json"
    s3.put(
        "test-bucket",
        key,
        json.dumps(
            {
                "ts": time.time() - 1,
                "status": "running",
                "instance_id": "i-runner",
                "phase": "cloning",
            }
        ).encode(),
    )

    state.sweep_liveness()

    assert state.jobs["A"].status == JobStatus.RUNNING
    assert state.jobs["A"].runner_instance_id == "i-runner"
    assert state.jobs["A"].last_heartbeat_phase == "cloning"
    assert check.in_progress == [
        {
            "output": {
                "title": "RUNNING",
                "summary": "RUNNING on runner `i-runner` in pool `default`. Phase: `cloning`.",
            },
            "details_url": None,
        }
    ]


def test_attempt_bump_surfaces_retry(capsys):
    """A redelivered re-run (higher SQS receive count) is surfaced, not silent."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": 5}, s3)
    check = _FakeCheck()
    state.jobs["A"].check = check

    _put_heartbeat(
        s3, "run42", "A", time.time() - 1, instance_id="i-runner-1", attempt=1
    )
    state.sweep_liveness()
    assert state.jobs["A"].status == JobStatus.RUNNING
    assert state.jobs["A"].attempt == 1

    _put_heartbeat(
        s3, "run42", "A", time.time(), instance_id="i-runner-2", attempt=2
    )
    state.sweep_liveness()

    assert state.jobs["A"].attempt == 2
    assert "[RETRY]" in capsys.readouterr().out
    assert check.in_progress[-1] == {
        "output": {
            "title": "RUNNING",
            "summary": (
                "RUNNING: re-running on runner `i-runner-2` after the previous "
                "runner was lost (attempt 2)."
            ),
        },
        "details_url": None,
    }


def test_stall_flags_unresponsive_without_failing_then_recovers(capsys):
    """Between STALL and TIMEOUT the job is flagged, not failed; a fresh
    heartbeat clears it."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": 5}, s3)
    check = _FakeCheck()
    state.jobs["A"].check = check

    _put_heartbeat(s3, "run42", "A", time.time() - 1, instance_id="i-1", attempt=1)
    state.sweep_liveness()
    assert state.jobs["A"].status == JobStatus.RUNNING

    _put_heartbeat(
        s3, "run42", "A", time.time() - (HEARTBEAT_STALL_S + 30), instance_id="i-1"
    )
    state.sweep_liveness()
    assert state.jobs["A"].status == JobStatus.RUNNING
    assert state.jobs["A"].stale_flagged is True
    out = capsys.readouterr().out
    assert "[STALE]" in out
    assert check.in_progress[-1]["output"]["title"] == "RUNNING (runner unresponsive)"

    _put_heartbeat(s3, "run42", "A", time.time(), instance_id="i-1", attempt=1)
    state.sweep_liveness()
    assert state.jobs["A"].status == JobStatus.RUNNING
    assert state.jobs["A"].stale_flagged is False
    assert "[ALIVE]" in capsys.readouterr().out


def test_stalled_then_replaced_attempt_is_marked_lost():
    """A runner flagged unresponsive (stall) and then replaced by a fresh
    attempt must be recorded as lost — not left 'unresponsive', which
    sweep_completions would drop from the succeed-after-retry warnings."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": 5}, s3)

    # Attempt 1 picks up, then stalls (flagged unresponsive, not yet failed).
    _put_heartbeat(s3, "run42", "A", time.time() - 1, instance_id="i-1", attempt=1)
    state.sweep_liveness()
    _put_heartbeat(
        s3, "run42", "A", time.time() - (HEARTBEAT_STALL_S + 30), instance_id="i-1"
    )
    state.sweep_liveness()
    assert state.jobs["A"].stale_flagged is True

    # Attempt 2 lands on a fresh runner (redelivery) before the timeout.
    _put_heartbeat(s3, "run42", "A", time.time(), instance_id="i-2", attempt=2)
    state.sweep_liveness()

    hist = {e["attempt"]: e for e in state.jobs["A"].attempt_history}
    assert hist[1]["instance_id"] == "i-1"
    assert "lost" in hist[1]["outcome"]
    assert hist[2]["instance_id"] == "i-2"


def test_top_level_report_surfaces_retry_and_stall():
    """The workflow-level summary and table flag retried and unresponsive jobs."""
    s3 = _FakeS3()
    state = _make_queued_state(["A", "B"], {"A": 20, "B": 20}, s3)
    state._event = {"type": "push", "action": ""}
    state._head_sha = "deadbeefcafe"
    state.jobs["A"].status = JobStatus.RUNNING
    state.jobs["A"].attempt = 2
    state.jobs["B"].status = JobStatus.RUNNING
    state.jobs["B"].stale_flagged = True

    summary = state.md_status_summary()
    assert "1 retried" in summary
    assert "1 runner-unresponsive" in summary

    table = state.md_status()
    assert "| Job | Status | Duration | Notes |" in table
    assert "attempt 2" in table
    assert "runner unresponsive" in table


def test_stale_heartbeat_marks_dead():
    """Stale heartbeat after pickup → FAILURE (runner died mid-job)."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": RUNNER_PICKUP_TIMEOUT_S + 200}, s3)
    _put_heartbeat(s3, "run42", "A", time.time() - (HEARTBEAT_TIMEOUT_S + 30))
    state.sweep_liveness()
    assert state.jobs["A"].status == JobStatus.FAILURE


def test_stale_heartbeat_reason_names_runner_and_phase():
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": RUNNER_PICKUP_TIMEOUT_S + 200}, s3)
    state.jobs["A"].status = JobStatus.RUNNING
    state.jobs["A"].job.runs_on = ["arm-medium"]
    reasons = []
    state.jobs["A"].fail_dead = reasons.append
    _put_heartbeat(
        s3,
        "run42",
        "A",
        time.time() - (HEARTBEAT_TIMEOUT_S + 30),
        instance_id="i-runner",
        phase="cloning",
    )

    state.sweep_liveness()

    assert reasons == [
        (
            "runner `i-runner` in pool `arm-medium` stopped heartbeating "
            f"during phase `cloning` (no heartbeat in {HEARTBEAT_TIMEOUT_S + 30}s, "
            f"timeout={HEARTBEAT_TIMEOUT_S}s)"
        )
    ]


def test_dead_job_gets_terminal_result_with_attempt_history():
    """fail_dead must stash an ERROR Result so publish_report overwrites the
    job's stale RUNNING report row, and fold the per-attempt runner identity in
    as warnings (so the report names the runner that died)."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": RUNNER_PICKUP_TIMEOUT_S + 200}, s3)
    state.jobs["A"].status = JobStatus.RUNNING
    state.jobs["A"].job.runs_on = ["arm-medium"]
    _put_heartbeat(
        s3,
        "run42",
        "A",
        time.time() - (HEARTBEAT_TIMEOUT_S + 30),
        instance_id="i-runner",
        phase="running_job",
    )

    state.sweep_liveness()

    js = state.jobs["A"]
    assert js.status == JobStatus.FAILURE
    # A terminal result dict is what lets publish_report finalize the row.
    assert isinstance(js.result, dict)
    assert js.result["status"] == "ERROR"
    msgs = " ".join(
        w["message"] for w in js.result.get("ext", {}).get("warnings", [])
    )
    assert "i-runner" in msgs
    assert "lost (no heartbeat)" in msgs


def test_pickup_timeout_result_records_never_started():
    """A job never picked up also gets a terminal Result (so its RUNNING/queued
    row is finalized) recording that no runner ever started it."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": RUNNER_PICKUP_TIMEOUT_S + 60}, s3)
    state.jobs["A"].job.runs_on = ["arm-medium"]

    state.sweep_liveness()

    js = state.jobs["A"]
    assert js.status == JobStatus.FAILURE
    assert isinstance(js.result, dict)
    msgs = " ".join(
        w["message"] for w in js.result.get("ext", {}).get("warnings", [])
    )
    assert "never started" in msgs


def test_sweep_is_noop_in_local_mode():
    """No S3 client in local mode — sweep must short-circuit."""
    state = _make_queued_state(["A"], {"A": RUNNER_PICKUP_TIMEOUT_S + 60}, _FakeS3())
    state._s3 = None
    state.sweep_liveness()
    # Job stays QUEUED despite the long age — sweep didn't run.
    assert state.jobs["A"].status == JobStatus.QUEUED


def test_normalized_job_name_in_heartbeat_key():
    """Job names with spaces use the same normalization as the orchestrator
    side, so the heartbeat written by the agent is the one read here."""
    s3 = _FakeS3()
    state = _make_queued_state(
        ["Build And Test"], {"Build And Test": RUNNER_PICKUP_TIMEOUT_S + 60}, s3
    )
    _put_heartbeat(s3, "run42", "Build And Test", time.time() - 5)
    state.sweep_liveness()
    assert state.jobs["Build And Test"].status == JobStatus.RUNNING


def test_sweep_with_no_running_jobs_is_noop():
    """If nothing is in flight, sweep returns immediately without any S3 calls."""
    s3 = _FakeS3()
    state = _make_queued_state(["A"], {"A": 0}, s3)
    state.jobs["A"].status = JobStatus.SUCCESS

    # Replace _s3 with one that fails on any call to ensure no S3 traffic.
    class _BoomS3:
        def get_object(self, **_):
            raise AssertionError("S3 must not be called when nothing is running")

    state._s3 = _BoomS3()
    state.sweep_liveness()  # must not raise


def test_job_chain_orphaned_tail_dispatched_after_driver_give_up(monkeypatch):
    """When a job chain driver gives up mid-chain (its member finalized via infra
    give-up -> predecessor driver_lost), the next uncovered member must be dispatched
    as a FRESH chain entry — not suppressed as 'run by the chain driver', since no
    driver remains to walk the tail."""
    dispatched = []
    fake_check = _FakeCheck()
    monkeypatch.setattr(state_mod.JobCheckRun, "queue", lambda *a, **k: fake_check)

    def _ws(b_driver_lost):
        return types.SimpleNamespace(
            can_post_checks=True,
            workflow=types.SimpleNamespace(
                name="CI",
                job_chain_head_name=lambda name: "A",
                get_job_chain=lambda name: ["A", "B", "C"],
                job_chain_effective_runs_on=lambda name: ["arm-small"],
            ),
            _gh_token="token",
            _repo="org/repo",
            _head_sha="sha",
            local_mode=False,
            _dispatch=lambda job_state, target: (dispatched.append(target), (True, ""))[1],
            jobs={
                "A": types.SimpleNamespace(
                    status=JobStatus.SUCCESS, driver_lost=False, runner_instance_id=""
                ),
                "B": types.SimpleNamespace(
                    status=JobStatus.FAILURE,
                    driver_lost=b_driver_lost,
                    runner_instance_id="",
                ),
            },
        )

    # Driver gave up at B -> C is dispatched as a fresh entry.
    job = types.SimpleNamespace(name="C", runs_on=["arm-small"], always_run=False)
    js = JobState(job, workflow_state=_ws(b_driver_lost=True))
    js.status = JobStatus.READY
    js.kick()
    assert dispatched, "orphaned successor must be dispatched as a fresh chain entry"

    # Control: B finalized normally (driver alive) -> C stays suppressed, no dispatch.
    dispatched.clear()
    job2 = types.SimpleNamespace(name="C", runs_on=["arm-small"], always_run=False)
    js2 = JobState(job2, workflow_state=_ws(b_driver_lost=False))
    js2.status = JobStatus.READY
    js2.kick()
    assert not dispatched, "a member the driver still covers must not self-dispatch"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
