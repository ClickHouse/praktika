import json
import sys
import types

import pytest

from praktika_controller import common, controller


class _Done(Exception):
    pass


class _Stopped(BaseException):
    """Sentinel for _await_termination in tests. Subclasses BaseException so it
    escapes poll()'s ``except Exception`` (the termination wait is reached from
    inside that try) instead of being swallowed into an infinite retry loop."""


class _Log:
    def __init__(self):
        self.events = []

    def info(self, *args, **_kwargs):
        self.events.append(("info", args))

    def warning(self, *args, **_kwargs):
        self.events.append(("warning", args))

    def error(self, *args, **_kwargs):
        self.events.append(("error", args))

    def exception(self, *args, **_kwargs):
        self.events.append(("exception", args))

    def debug(self, *args, **_kwargs):
        self.events.append(("debug", args))


class _NoopVisibilityHeartbeat:
    def __init__(self, *_args, **_kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


def test_runner_cleanup_failure_after_receive_releases_message_and_terminates(
    monkeypatch,
):
    events = []

    class _SQS:
        def get_queue_url(self, QueueName):
            return {"QueueUrl": "queue-url"}

        def get_queue_attributes(self, QueueUrl, AttributeNames):
            return {"Attributes": {"VisibilityTimeout": "30"}}

        def receive_message(self, **kwargs):
            assert kwargs["AttributeNames"] == ["ApproximateReceiveCount"]
            events.append("receive")
            return {
                "Messages": [
                    {
                        "ReceiptHandle": "receipt",
                        "Body": json.dumps(
                            {
                                "type": "job_task",
                                "job_name": "Test",
                            }
                        ),
                        "Attributes": {"ApproximateReceiveCount": "1"},
                    }
                ]
            }

        def delete_message(self, **_kwargs):
            events.append("delete")

        def change_message_visibility(self, **kwargs):
            events.append(("visibility", kwargs["VisibilityTimeout"]))

    def fake_terminate(**kwargs):
        events.append(("terminate", kwargs["reason"]))

    sqs = _SQS()
    monkeypatch.setitem(
        sys.modules,
        "boto3",
        types.SimpleNamespace(client=lambda *_args, **_kwargs: sqs),
    )
    monkeypatch.setattr(
        controller, "_resolve_role_and_queue", lambda: (controller.ROLE_RUNNER, "queue")
    )
    monkeypatch.setattr(controller, "configure_logging", lambda *_args: _Log())
    monkeypatch.setattr(controller, "VisibilityHeartbeat", _NoopVisibilityHeartbeat)
    monkeypatch.setattr(controller, "reclaim_stale_containers", lambda *_a, **_k: None)
    monkeypatch.setattr(
        controller,
        "clean_work_root",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("still dirty")),
    )
    monkeypatch.setattr(
        controller, "terminate_instance_for_replacement", fake_terminate
    )
    # After terminating, poll() stops polling (blocks until the OS kills the
    # box) instead of returning; stand in a sentinel so the test can unwind.
    monkeypatch.setattr(
        controller,
        "_await_termination",
        lambda *_a, **_k: (_ for _ in ()).throw(_Stopped()),
    )

    with pytest.raises(_Stopped):
        controller.poll()

    assert "delete" not in events
    assert ("visibility", 0) in events
    assert events[-1][0] == "terminate"
    assert "workdir cleanup failed" in events[-1][1]


def test_prepare_runner_reclaims_containers_before_cleaning_work_root(monkeypatch):
    order = []
    monkeypatch.setattr(
        controller,
        "reclaim_stale_containers",
        lambda *_a, **_k: order.append("reclaim"),
    )
    monkeypatch.setattr(
        controller, "clean_work_root", lambda *_a, **_k: order.append("clean")
    )
    assert controller._prepare_runner_for_task(controller.ROLE_RUNNER, _Log()) == ""
    # The reclaim must run first: clean_work_root deletes the work root the
    # leaked container is still mounted on, so the port-squatter has to die
    # before the root is recreated under it.
    assert order == ["reclaim", "clean"]


def test_prepare_runner_fails_closed_when_reclaim_fails(monkeypatch):
    cleaned = []
    monkeypatch.setattr(
        controller,
        "reclaim_stale_containers",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("docker rm -f failed")),
    )
    monkeypatch.setattr(
        controller, "clean_work_root", lambda *_a, **_k: cleaned.append("clean")
    )
    err = controller._prepare_runner_for_task(controller.ROLE_RUNNER, _Log())
    # A non-empty return routes the caller into terminate_instance_for_replacement.
    assert "stale container reclaim failed" in err
    # Fail closed: we do NOT reuse a box whose host network may still be poisoned.
    assert cleaned == []


def test_reclaim_stale_containers_force_removes_found_and_raises_on_error(monkeypatch):
    class _Completed:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    calls = []

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        if argv[:3] == ["docker", "ps", "-aq"]:
            return _Completed(0, stdout="praktika_aaa\npraktika_bbb\n")
        if argv[:3] == ["docker", "rm", "-f"]:
            return _Completed(1, stderr="boom")
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(common.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="docker rm -f failed"):
        common.reclaim_stale_containers(_Log())
    # Both found containers are force-removed in one call.
    assert calls[1] == ["docker", "rm", "-f", "praktika_aaa", "praktika_bbb"]


def test_reclaim_stale_containers_noop_when_none_present(monkeypatch):
    class _Completed:
        returncode = 0
        stdout = "   \n"
        stderr = ""

    calls = []

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        return _Completed()

    monkeypatch.setattr(common.subprocess, "run", fake_run)
    common.reclaim_stale_containers(_Log())  # must not raise
    # No containers listed -> no removal attempted.
    assert all(argv[:3] != ["docker", "rm", "-f"] for argv in calls)


def test_reclaim_stale_containers_noop_without_docker(monkeypatch):
    def fake_run(_argv, **_kwargs):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(common.subprocess, "run", fake_run)
    common.reclaim_stale_containers(_Log())  # missing docker is not an error


def test_poll_leaves_processing_exception_for_retry(monkeypatch):
    events = []

    class _SQS:
        def get_queue_url(self, QueueName):
            return {"QueueUrl": "queue-url"}

        def get_queue_attributes(self, QueueUrl, AttributeNames):
            return {"Attributes": {"VisibilityTimeout": "30"}}

        def receive_message(self, **_kwargs):
            events.append("receive")
            if events.count("receive") == 1:
                return {
                    "Messages": [
                        {
                            "ReceiptHandle": "receipt",
                            "Body": json.dumps(
                                {
                                    "type": "job_task",
                                    "job_name": "Test",
                                }
                            ),
                            "Attributes": {"ApproximateReceiveCount": "1"},
                        }
                    ]
                }
            raise _Done()

        def delete_message(self, **_kwargs):
            events.append("delete")

        def change_message_visibility(self, **kwargs):
            events.append(("visibility", kwargs["VisibilityTimeout"]))

    sqs = _SQS()
    monkeypatch.setitem(
        sys.modules,
        "boto3",
        types.SimpleNamespace(client=lambda *_args, **_kwargs: sqs),
    )
    monkeypatch.setattr(
        controller, "_resolve_role_and_queue", lambda: (controller.ROLE_RUNNER, "queue")
    )
    monkeypatch.setattr(controller, "configure_logging", lambda *_args: _Log())
    monkeypatch.setattr(controller, "_prepare_runner_for_task", lambda *_args: "")
    monkeypatch.setattr(controller, "VisibilityHeartbeat", _NoopVisibilityHeartbeat)
    monkeypatch.setattr(
        controller,
        "handle_task",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with pytest.raises(_Done):
        controller.poll()

    assert "delete" not in events
    assert ("visibility", 0) in events


def test_poll_retries_infra_failure_before_max_receives(monkeypatch):
    events = []

    class _SQS:
        def get_queue_url(self, QueueName):
            return {"QueueUrl": "queue-url"}

        def get_queue_attributes(self, QueueUrl, AttributeNames):
            return {"Attributes": {"VisibilityTimeout": "30"}}

        def receive_message(self, **_kwargs):
            events.append("receive")
            if events.count("receive") == 1:
                return {
                    "Messages": [
                        {
                            "ReceiptHandle": "receipt",
                            "Body": json.dumps(
                                {
                                    "type": "job_task",
                                    "job_name": "Test",
                                    "final_state_s3_bucket": "bucket",
                                    "final_state_s3_key": "runs/1/Test/final.json",
                                }
                            ),
                            "Attributes": {"ApproximateReceiveCount": "2"},
                        }
                    ]
                }
            raise _Done()

        def delete_message(self, **_kwargs):
            events.append("delete")

        def change_message_visibility(self, **kwargs):
            events.append(("visibility", kwargs["VisibilityTimeout"]))

    sqs = _SQS()
    monkeypatch.setitem(
        sys.modules,
        "boto3",
        types.SimpleNamespace(client=lambda *_args, **_kwargs: sqs),
    )
    monkeypatch.setattr(
        controller, "_resolve_role_and_queue", lambda: (controller.ROLE_RUNNER, "queue")
    )
    monkeypatch.setattr(controller, "configure_logging", lambda *_args: _Log())
    monkeypatch.setattr(controller, "_prepare_runner_for_task", lambda *_args: "")
    monkeypatch.setattr(controller, "VisibilityHeartbeat", _NoopVisibilityHeartbeat)
    monkeypatch.setattr(
        controller,
        "_write_infra_failure_final",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("must not write final before max receives")
        ),
    )
    monkeypatch.setattr(
        controller,
        "handle_task",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with pytest.raises(_Done):
        controller.poll()

    assert "delete" not in events
    assert ("visibility", 0) in events


def test_poll_deletes_after_infra_failure_final_state_at_max_receives(monkeypatch):
    events = []

    class _SQS:
        def get_queue_url(self, QueueName):
            return {"QueueUrl": "queue-url"}

        def get_queue_attributes(self, QueueUrl, AttributeNames):
            return {"Attributes": {"VisibilityTimeout": "30"}}

        def receive_message(self, **_kwargs):
            events.append("receive")
            if events.count("receive") == 1:
                return {
                    "Messages": [
                        {
                            "ReceiptHandle": "receipt",
                            "Body": json.dumps(
                                {
                                    "type": "job_task",
                                    "job_name": "Test",
                                    "final_state_s3_bucket": "bucket",
                                    "final_state_s3_key": "runs/1/Test/final.json",
                                }
                            ),
                            "Attributes": {"ApproximateReceiveCount": "3"},
                        }
                    ]
                }
            raise _Done()

        def delete_message(self, **_kwargs):
            events.append("delete")

    sqs = _SQS()
    monkeypatch.setitem(
        sys.modules,
        "boto3",
        types.SimpleNamespace(client=lambda *_args, **_kwargs: sqs),
    )
    monkeypatch.setattr(
        controller, "_resolve_role_and_queue", lambda: (controller.ROLE_RUNNER, "queue")
    )
    monkeypatch.setattr(controller, "configure_logging", lambda *_args: _Log())
    monkeypatch.setattr(controller, "_prepare_runner_for_task", lambda *_args: "")
    monkeypatch.setattr(controller, "VisibilityHeartbeat", _NoopVisibilityHeartbeat)
    monkeypatch.setattr(controller, "_write_infra_failure_final", lambda *_args: True)
    monkeypatch.setattr(
        controller,
        "handle_task",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with pytest.raises(_Done):
        controller.poll()

    assert "delete" in events


def test_poll_runner_holds_task_hidden_during_self_update(monkeypatch):
    """A runner whose pinned controller version differs from the running one must
    self-update and exit to restart WITHOUT releasing the task to visibility 0 and
    without handling or deleting it. The task stays hidden (under a visibility
    heartbeat) during the install so that on a cold pool stale peers cannot
    re-receive and re-release it in a loop and burn it to the DLQ before any install
    finishes; it reappears for a converged runner once the heartbeat lapses."""
    events = []

    class _SQS:
        def get_queue_url(self, QueueName):
            return {"QueueUrl": "queue-url"}

        def get_queue_attributes(self, QueueUrl, AttributeNames):
            return {"Attributes": {"VisibilityTimeout": "30"}}

        def receive_message(self, **_kwargs):
            events.append("receive")
            return {
                "Messages": [
                    {
                        "ReceiptHandle": "receipt",
                        "Body": json.dumps(
                            {
                                "type": "job_task",
                                "job_name": "Test",
                                "ci_config": {
                                    "praktika_controller_version": (
                                        "praktika-controller==9.0"
                                    )
                                },
                            }
                        ),
                        "Attributes": {"ApproximateReceiveCount": "1"},
                    }
                ]
            }

        def delete_message(self, **_kwargs):
            events.append("delete")

        def change_message_visibility(self, **kwargs):
            events.append(("visibility", kwargs["VisibilityTimeout"]))

    sqs = _SQS()
    monkeypatch.setitem(
        sys.modules,
        "boto3",
        types.SimpleNamespace(client=lambda *_args, **_kwargs: sqs),
    )
    monkeypatch.setattr(
        controller, "_resolve_role_and_queue", lambda: (controller.ROLE_RUNNER, "queue")
    )
    monkeypatch.setattr(controller, "configure_logging", lambda *_args: _Log())
    monkeypatch.setattr(controller, "_prepare_runner_for_task", lambda *_args: "")
    monkeypatch.setattr(controller, "update_pending", lambda *_args, **_kwargs: True)

    def _self_update(pin, _log, **_kwargs):
        events.append(("self_update", pin))
        return True

    monkeypatch.setattr(controller, "maybe_self_update", _self_update)
    monkeypatch.setattr(
        controller,
        "handle_task",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("must not handle a task that triggers self-update")
        ),
    )

    # poll() returns (does not loop) once it self-updates, so a single receive.
    assert controller.poll() is None
    assert events.count("receive") == 1
    assert "delete" not in events
    assert ("self_update", "praktika-controller==9.0") in events
    # The task must NOT be released to visibility 0 — doing so lets stale cold-pool
    # peers re-receive it and burn ApproximateReceiveCount to the DLQ before any
    # install finishes. It stays hidden under the heartbeat instead.
    assert ("visibility", 0) not in events


def _workflow_sqs(events, receive_count, stop_after_first):
    class _SQS:
        def get_queue_url(self, QueueName):
            return {"QueueUrl": "queue-url"}

        def get_queue_attributes(self, QueueUrl, AttributeNames):
            return {"Attributes": {"VisibilityTimeout": "30"}}

        def receive_message(self, **_kwargs):
            events.append("receive")
            if events.count("receive") == 1:
                return {
                    "Messages": [
                        {
                            "ReceiptHandle": "receipt",
                            "Body": json.dumps(
                                {"type": "pull_request", "pr_number": 130}
                            ),
                            "Attributes": {
                                "ApproximateReceiveCount": str(receive_count)
                            },
                        }
                    ]
                }
            if stop_after_first:
                raise _Done()
            return {"Messages": []}

        def delete_message(self, **_kwargs):
            events.append("delete")

        def change_message_visibility(self, **kwargs):
            events.append(("visibility", kwargs["VisibilityTimeout"]))

    return _SQS()


def _setup_workflow_poll(monkeypatch, sqs):
    monkeypatch.setitem(
        sys.modules,
        "boto3",
        types.SimpleNamespace(client=lambda *_args, **_kwargs: sqs),
    )
    monkeypatch.setattr(
        controller,
        "_resolve_role_and_queue",
        lambda: (controller.ROLE_WORKFLOW, "workflow-orchestrator-base"),
    )
    monkeypatch.setattr(controller, "configure_logging", lambda *_args: _Log())
    monkeypatch.setattr(controller, "_prepare_runner_for_task", lambda *_args: "")
    monkeypatch.setattr(controller, "VisibilityHeartbeat", _NoopVisibilityHeartbeat)
    monkeypatch.setattr(
        controller,
        "handle_workflow",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            controller.InfraOrchestrationError("infra")
        ),
    )


def test_poll_workflow_infra_failure_terminates_for_fresh_retry(monkeypatch):
    # Before the cap: release the message and replace this instance so a fresh
    # orchestrator retries.
    events = []
    sqs = _workflow_sqs(events, receive_count=2, stop_after_first=False)
    _setup_workflow_poll(monkeypatch, sqs)

    def fake_terminate(**kwargs):
        events.append(("terminate", kwargs["reason"]))

    monkeypatch.setattr(
        controller, "terminate_instance_for_replacement", fake_terminate
    )
    # After terminating, poll() stops polling (blocks until the OS kills the
    # box) instead of returning; stand in a sentinel so the test can unwind and
    # to prove a second attempt is never started on this instance.
    monkeypatch.setattr(
        controller,
        "_await_termination",
        lambda *_a, **_k: (_ for _ in ()).throw(_Stopped()),
    )

    with pytest.raises(_Stopped):
        controller.poll()

    assert "delete" not in events
    assert ("visibility", 0) in events
    assert events[-1][0] == "terminate"
    assert "workflow infra failure" in events[-1][1]


def test_poll_workflow_infra_failure_gives_up_at_max_receives(monkeypatch):
    # At the cap: drop the message (the orchestrator already finalized its own
    # check as failed on this attempt) and do NOT churn another instance.
    events = []
    sqs = _workflow_sqs(events, receive_count=3, stop_after_first=True)
    _setup_workflow_poll(monkeypatch, sqs)

    monkeypatch.setattr(
        controller,
        "terminate_instance_for_replacement",
        lambda **kwargs: events.append(("terminate", kwargs.get("reason"))),
    )

    with pytest.raises(_Done):
        controller.poll()

    assert "delete" in events
    assert not any(e[0] == "terminate" for e in events if isinstance(e, tuple))


def test_poll_workflow_terminates_on_finish_when_auto_scaled(monkeypatch):
    # One workflow per orchestrator: after a successful run, an auto-scaled
    # orchestrator terminates immediately (does not poll for more work or wait
    # for an idle scale-in), blocking in _await_termination so the box can't
    # re-receive.
    events = []
    sqs = _workflow_sqs(events, receive_count=1, stop_after_first=True)
    _setup_workflow_poll(monkeypatch, sqs)
    monkeypatch.setattr(
        controller,
        "handle_workflow",
        lambda *_args, **_kwargs: {"status": "OK"},
    )

    def fake_terminate(**_kwargs):
        events.append("terminate")
        return True

    monkeypatch.setattr(controller, "terminate_if_auto_scaled", fake_terminate)
    monkeypatch.setattr(
        controller,
        "_await_termination",
        lambda *_a, **_k: (_ for _ in ()).throw(_Stopped()),
    )

    with pytest.raises(_Stopped):
        controller.poll()

    # Message finalized, then terminated — the second receive never happens.
    assert "delete" in events
    assert events[-1] == "terminate"
    assert events.count("receive") == 1


def test_poll_workflow_keeps_polling_when_not_auto_scaled(monkeypatch):
    # A pinned/dev orchestrator (praktika_scaling != "auto") keeps polling after
    # a run instead of terminating.
    events = []
    sqs = _workflow_sqs(events, receive_count=1, stop_after_first=True)
    _setup_workflow_poll(monkeypatch, sqs)
    monkeypatch.setattr(
        controller,
        "handle_workflow",
        lambda *_args, **_kwargs: {"status": "OK"},
    )
    monkeypatch.setattr(controller, "terminate_if_auto_scaled", lambda **_k: False)

    with pytest.raises(_Done):
        controller.poll()

    # Fell through to a second receive rather than terminating.
    assert events.count("receive") == 2


def test_post_early_check_returns_id(monkeypatch):
    monkeypatch.setattr(
        common, "_github_api", lambda method, url, token, body=None, **_k: {"id": 42}
    )
    assert common.post_early_check("o/r", "deadbeef", "tok", "CI") == 42


def test_post_early_check_includes_output_summary(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        common,
        "_github_api",
        lambda method, url, token, body=None, **_k: captured.update(body=body)
        or {"id": 7},
    )
    common.post_early_check(
        "o/r", "deadbeef", "tok", "CI", title="Preparing", summary="hello\nworld"
    )
    assert captured["body"]["output"] == {"title": "Preparing", "summary": "hello\nworld"}


def test_post_early_check_omits_output_when_no_summary(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        common,
        "_github_api",
        lambda method, url, token, body=None, **_k: captured.update(body=body)
        or {"id": 7},
    )
    common.post_early_check("o/r", "deadbeef", "tok", "CI")
    assert "output" not in captured["body"]


def test_post_early_check_is_best_effort_on_error(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("api down")

    monkeypatch.setattr(common, "_github_api", boom)
    assert common.post_early_check("o/r", "deadbeef", "tok", "CI", log=_Log()) is None


def test_finalize_check_noop_on_missing_id(monkeypatch):
    calls = []
    monkeypatch.setattr(
        common, "_github_api", lambda *a, **_k: calls.append(a) or {}
    )
    common.finalize_check("o/r", None, "tok", "failure", "t", "s")
    assert calls == []


def _setup_handle_workflow(monkeypatch, tmp_path, clone_error=None):
    monkeypatch.setattr(controller, "get_github_token", lambda *_a, **_k: "tok")
    monkeypatch.setattr(controller, "venv_env", lambda *_a, **_k: {})
    monkeypatch.setattr(controller, "praktika_command", lambda *_a, **_k: ["orch"])
    monkeypatch.setattr(
        controller, "_resolve_runtime", lambda *_a, **_k: ("base", "/venv", None)
    )
    runs = []

    def fake_run(cmd, **kwargs):
        runs.append((cmd, kwargs))
        return types.SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(controller.subprocess, "run", fake_run)

    def fake_clone(*_a, **_k):
        if clone_error is not None:
            raise clone_error
        # Echo the requested head_sha (clone_repo(repo, head_sha, ...)) so the
        # stale-head guard sees a matching checkout (normal case).
        requested_sha = _a[1] if len(_a) > 1 else _k.get("head_sha", "")
        return (str(tmp_path), requested_sha or "actualsha")

    monkeypatch.setattr(controller, "clone_repo", fake_clone)
    return runs


def test_handle_workflow_posts_early_check_before_clone_and_threads_id(
    monkeypatch, tmp_path
):
    order = []
    monkeypatch.setattr(
        controller,
        "post_early_check",
        lambda repo, sha, tok, name, **_k: order.append(("early", repo, sha, name))
        or 999,
    )
    finalize_calls = []
    monkeypatch.setattr(
        controller,
        "finalize_check",
        lambda *a, **_k: finalize_calls.append(a),
    )
    runs = _setup_handle_workflow(monkeypatch, tmp_path)
    orig_clone = controller.clone_repo

    def tracking_clone(*a, **k):
        order.append(("clone",))
        return orig_clone(*a, **k)

    monkeypatch.setattr(controller, "clone_repo", tracking_clone)

    event = {
        "type": "pull_request",
        "repo": "o/r",
        "pr_number": 130,
        "head_sha": "deadbeefcafe",
    }
    controller.handle_workflow(event, _Log(), "q", receive_count=1)

    # Early check posted before the clone.
    assert order[0] == ("early", "o/r", "deadbeefcafe", controller.EARLY_CHECK_NAME)
    assert ("clone",) in order and order.index(("early", "o/r", "deadbeefcafe", controller.EARLY_CHECK_NAME)) < order.index(("clone",))
    # Its id is threaded into the orchestrate subprocess env.
    orch = next(r for r in runs if r[0] == ["orch"])
    assert orch[1]["env"]["PRAKTIKA_BOOTSTRAP_CHECK_RUN_ID"] == "999"
    # Not finalized by the controller on success (orchestrator owns it).
    assert finalize_calls == []


def test_handle_workflow_finalizes_early_check_on_clone_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, "post_early_check", lambda *_a, **_k: 555)
    finalize_calls = []
    monkeypatch.setattr(
        controller,
        "finalize_check",
        lambda repo, cid, tok, conclusion, *a, **_k: finalize_calls.append(
            (cid, conclusion)
        ),
    )
    _setup_handle_workflow(monkeypatch, tmp_path, clone_error=RuntimeError("clone boom"))

    with pytest.raises(RuntimeError, match="clone boom"):
        controller.handle_workflow(
            {"type": "pull_request", "repo": "o/r", "pr_number": 1, "head_sha": "sha"},
            _Log(),
            "q",
        )

    assert finalize_calls == [(555, "failure")]


def test_handle_workflow_aborts_when_head_advanced(monkeypatch, tmp_path):
    # clone_repo checks out the live head; if it differs from the requested
    # head_sha (PR advanced), abort without running the orchestrator.
    monkeypatch.setattr(controller, "post_early_check", lambda *_a, **_k: 777)
    finalize_calls = []
    monkeypatch.setattr(
        controller,
        "finalize_check",
        lambda repo, cid, tok, conclusion, *a, **_k: finalize_calls.append((cid, conclusion)),
    )
    runs = _setup_handle_workflow(monkeypatch, tmp_path)
    monkeypatch.setattr(controller, "clone_repo", lambda *a, **k: (str(tmp_path), "newhead999"))

    result = controller.handle_workflow(
        {"type": "pull_request", "repo": "o/r", "pr_number": 5, "head_sha": "oldhead111"},
        _Log(),
        "q",
    )

    assert result["reason"] == "stale head"
    assert finalize_calls == [(777, "cancelled")]
    assert not any(r[0] == ["orch"] for r in runs)  # orchestrator never ran


def test_cancel_watchdog_terminates_process_group(monkeypatch):
    calls = []

    class _S3:
        def head_object(self, **_kwargs):
            return {}

    proc = types.SimpleNamespace(pid=123)
    monkeypatch.setattr(
        common,
        "terminate_process_group",
        lambda proc_arg, *_args, **_kwargs: calls.append(proc_arg),
    )

    watchdog = common.CancelWatchdog(
        _S3(), "bucket", "runs/1/cancel", proc, interval=0, log=_Log()
    )
    watchdog._stop = types.SimpleNamespace(wait=lambda _interval: False)

    watchdog._run()

    assert calls == [proc]


class _StateS3:
    """Minimal S3 stub for _run_is_finalized."""

    def __init__(self, store):
        self._store = store

    def get_object(self, Bucket, Key):  # noqa: N803
        import io
        if (Bucket, Key) not in self._store:
            err = Exception("missing")
            err.response = {"Error": {"Code": "NoSuchKey"}}
            raise err
        return {"Body": io.BytesIO(self._store[(Bucket, Key)])}


class _NullLog:
    def warning(self, *a, **k):
        pass


def test_write_infra_failure_final_ships_real_error_result(monkeypatch):
    """The infra-failure final.json must carry a serialized ERROR Result (not
    just rc + check_output) so the orchestrator renders a red report row from
    the normal ``result`` path and other consumers see a proper Result."""
    captured = {}

    class _S3:
        def put_object(self, Bucket, Key, Body, **_kwargs):  # noqa: N803
            captured["bucket"] = Bucket
            captured["key"] = Key
            captured["body"] = json.loads(Body)

    monkeypatch.setattr(controller, "_s3_client", lambda: _S3())
    monkeypatch.setattr(controller, "INSTANCE_ID", "i-runner")

    task = {
        "final_state_s3_bucket": "b",
        "final_state_s3_key": "runs/1/Style_Check/final.json",
        "job_name": "Style Check",
        "repo": "ClickHouse/praktika",
        "pr_number": 154,
        "head_sha": "abc123",
        "workflow_name": "PR",
    }
    exc = RuntimeError("pip install returned non-zero exit status 1")

    assert controller._write_infra_failure_final(task, exc, _Log()) is True

    body = captured["body"]
    assert body["rc"] == 1
    assert body["infra_error"] is True
    result = body["result"]
    assert result["name"] == "Style Check"
    assert result["status"] == "ERROR"
    assert "pip install" in result["info"]
    assert result["ext"]["labels"] == [{"name": "infra", "hint": "Infrastructure error"}]
    # The result's info and the check summary agree on the reason.
    assert body["check_output"]["summary"] == result["info"]


def test_run_is_finalized_true_false_and_failopen():
    key = ("b", "runs/1/state.json")
    log = _NullLog()
    # finalized run -> True
    s3 = _StateS3({key: json.dumps({"finalized": True}).encode()})
    assert controller._run_is_finalized(s3, "b", "runs/1/state.json", log) is True
    # active run -> False
    s3 = _StateS3({key: json.dumps({"finalized": False}).encode()})
    assert controller._run_is_finalized(s3, "b", "runs/1/state.json", log) is False
    # missing snapshot -> fail open (False) so first-run/legacy jobs still run
    s3 = _StateS3({})
    assert controller._run_is_finalized(s3, "b", "runs/1/state.json", log) is False
    # missing key arg -> False
    assert controller._run_is_finalized(s3, "b", "", log) is False


def test_task_log_capture_records_full_controller_log_to_file():
    import logging

    root = logging.getLogger()
    prev_level = root.level
    root.setLevel(logging.INFO)  # production sets this via configure_logging
    cap = common.TaskLogCapture("i-test").start()
    try:
        # A record on any controller logger (root + children) must be captured,
        # so the full per-job controller log is collected, not just one module's.
        logging.getLogger("praktika_controller.controller").info("clone step %s", 1)
        logging.getLogger("praktika_controller.common").warning("restore step")
    finally:
        cap.stop()
        root.setLevel(prev_level)

    with open(cap.path, encoding="utf-8") as f:
        contents = f.read()
    assert "clone step 1" in contents
    assert "restore step" in contents
    assert "i-test" in contents  # instance id in the formatter

    # A stopped capture no longer receives records.
    logging.getLogger("praktika_controller.controller").info("after stop")
    with open(cap.path, encoding="utf-8") as f:
        assert "after stop" not in f.read()

    cap.cleanup()
    assert not __import__("os").path.exists(cap.path)


def _pin(role, payload, log):
    return controller._controller_version_pin(
        controller._ci_config_for_message(role, payload, log)
    )


def test_ci_config_for_message_workflow_reads_ssm_once(monkeypatch):
    log = _Log()
    reads = []
    monkeypatch.setattr(
        controller,
        "load_ci_config",
        lambda region="", log=None: reads.append(1)
        or {"praktika_controller_version": "praktika-controller==5.0"},
    )
    cfg = controller._ci_config_for_message(
        controller.ROLE_WORKFLOW, {"type": "pull_request"}, log
    )
    assert cfg == {"praktika_controller_version": "praktika-controller==5.0"}
    assert controller._controller_version_pin(cfg) == "praktika-controller==5.0"
    assert len(reads) == 1  # single SSM read; caller reuses the snapshot


def test_ci_config_for_message_rerun_uses_frozen_event_config(monkeypatch):
    log = _Log()
    # A rerun must NOT re-read SSM; it uses the frozen copy on the event.
    monkeypatch.setattr(
        controller,
        "load_ci_config",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("SSM read on rerun")),
    )
    assert (
        _pin(
            controller.ROLE_WORKFLOW,
            {
                "type": "rerun",
                "ci_config": {"praktika_controller_version": "praktika-controller==4.0"},
            },
            log,
        )
        == "praktika-controller==4.0"
    )


def test_ci_config_for_message_runner_reads_task_metadata(monkeypatch):
    log = _Log()
    monkeypatch.setattr(
        controller,
        "load_ci_config",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("runner read SSM")),
    )
    task = {
        "type": "job_task",
        "ci_config": {"praktika_controller_version": "praktika-controller==6.0"},
    }
    assert _pin(controller.ROLE_RUNNER, task, log) == "praktika-controller==6.0"
    # Unset pin -> empty.
    assert _pin(controller.ROLE_RUNNER, {"ci_config": {}}, log) == ""
    # Explicit empty string is treated as unset (no pin), same as absent.
    empty = {"type": "job_task", "ci_config": {"praktika_controller_version": ""}}
    assert _pin(controller.ROLE_RUNNER, empty, log) == ""


def test_strip_jsonc_preserves_urls_and_strips_comments_and_commas():
    raw = """{
        // pin the controller to an exact wheel
        "praktika_controller_version": "https://x.s3.amazonaws.com/praktika_controller-0.1.8.whl",
        /* praktika runtime is left floating for now
        "praktika_version": "praktika==0.1.9", */
        "force_merge_commit": true,
    }"""
    data = json.loads(common._strip_jsonc(raw))
    # The // inside the https URL must survive (only out-of-string comments go).
    assert data["praktika_controller_version"].startswith("https://")
    assert data["praktika_controller_version"].endswith("0.1.8.whl")
    # Block-commented field is gone; trailing comma tolerated.
    assert "praktika_version" not in data
    assert data["force_merge_commit"] is True


def test_strip_jsonc_keeps_slashes_and_commas_inside_strings():
    raw = '{"a": "b//c", "list": ["x,]", "y"],}'
    data = json.loads(common._strip_jsonc(raw))
    assert data == {"a": "b//c", "list": ["x,]", "y"]}


def test_poll_give_up_on_infra_error_acks_without_writing_final(monkeypatch):
    """On give-up for a job that RAN (InfraOrchestrationError), the message is acked
    and NO terminal final is written — the orchestrator's liveness timeout finalizes
    the in-flight job (a job chain fail-stops its tail). No redeliver churn."""
    events = []

    class _SQS:
        def get_queue_url(self, QueueName):
            return {"QueueUrl": "queue-url"}

        def get_queue_attributes(self, QueueUrl, AttributeNames):
            return {"Attributes": {"VisibilityTimeout": "30"}}

        def receive_message(self, **_kwargs):
            events.append("receive")
            if events.count("receive") == 1:
                return {
                    "Messages": [
                        {
                            "ReceiptHandle": "receipt",
                            "Body": json.dumps({"type": "job_task", "job_name": "M"}),
                            "Attributes": {"ApproximateReceiveCount": "3"},
                        }
                    ]
                }
            raise _Done()

        def delete_message(self, **_kwargs):
            events.append("delete")

        def change_message_visibility(self, **_kwargs):
            events.append("release")

    sqs = _SQS()
    monkeypatch.setitem(
        sys.modules, "boto3", types.SimpleNamespace(client=lambda *_a, **_k: sqs)
    )
    monkeypatch.setattr(
        controller, "_resolve_role_and_queue", lambda: (controller.ROLE_RUNNER, "queue")
    )
    monkeypatch.setattr(controller, "configure_logging", lambda *_a: _Log())
    monkeypatch.setattr(controller, "_prepare_runner_for_task", lambda *_a: "")
    monkeypatch.setattr(controller, "VisibilityHeartbeat", _NoopVisibilityHeartbeat)

    def _wrote_final(*_a, **_k):
        events.append("wrote_final")
        return True

    monkeypatch.setattr(controller, "_write_infra_failure_final", _wrote_final)
    monkeypatch.setattr(
        controller,
        "handle_task",
        lambda *_a, **_k: (_ for _ in ()).throw(
            controller.InfraOrchestrationError("infra")
        ),
    )

    with pytest.raises(_Done):
        controller.poll()

    assert "delete" in events  # acked
    assert "wrote_final" not in events  # a job that ran is not finalized here
    assert "release" not in events  # no redeliver churn on give-up
