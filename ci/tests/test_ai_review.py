import json
from types import SimpleNamespace

import pytest

from praktika import ai_review
from praktika.gh import GH
from praktika.orchestrator.ai.provider import Turn, Usage


def _thread(node_id, first_author, resolved=False, db_id=11, mine=None):
    # Ownership is decided by GitHub's viewerDidAuthor, not the login. Default it
    # from first_author for convenience ("review-bot" == ours) unless overridden.
    if mine is None:
        mine = first_author == "review-bot"
    return {
        "id": node_id,
        "isResolved": resolved,
        "resolvedBy": None,
        "path": "a.py",
        "line": 10,
        "comments": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                {
                    "databaseId": db_id,
                    "createdAt": "2026-05-21T00:00:00Z",
                    "author": {"login": first_author},
                    "viewerDidAuthor": mine,
                    "body": "first",
                }
            ],
        },
    }


# --------------------------------------------------------------- parse helpers


def test_parse_review_tolerates_fences_and_prose():
    payload = {"summary_md": "hi", "inline_findings": [], "thread_actions": []}
    fenced = "here you go:\n```json\n" + json.dumps(payload) + "\n```\n"
    assert ai_review._parse_review(fenced) == payload
    assert ai_review._parse_review("not json at all") == {}


# ------------------------------------------------------- thread-action safety


def test_thread_actions_only_touch_viewer_authored_threads(monkeypatch):
    threads = [
        _thread("t-bot", "review-bot", mine=True),
        # A human thread — even one that spoofs the bot's login — is not ours
        # because viewerDidAuthor (server-evaluated) is False.
        _thread("t-human", "review-bot", mine=False),
    ]
    resolved = []
    monkeypatch.setattr(
        GH, "resolve_pr_review_thread",
        classmethod(lambda cls, tid, verbose=False: resolved.append(tid) or True),
    )
    actions = [
        {"thread_id": "t-bot", "action": "resolve"},
        {"thread_id": "t-human", "action": "resolve"},
        {"thread_id": "t-missing", "action": "resolve"},
    ]
    ai_review._apply_thread_actions(actions, threads, dry_run=False)
    # only the thread the viewer authored is resolved; the rest are refused
    assert resolved == ["t-bot"]


def test_thread_reply_uses_first_comment_db_id(monkeypatch):
    threads = [_thread("t-bot", "review-bot", db_id=4242, mine=True)]
    replies = []

    def _fake_line_comment(cls, body_file, in_reply_to=None, **kw):
        with open(body_file, encoding="utf-8") as f:
            replies.append((in_reply_to, f.read()))
        return True

    monkeypatch.setattr(GH, "post_pr_line_comment", classmethod(_fake_line_comment))
    ai_review._apply_thread_actions(
        [{"thread_id": "t-bot", "action": "reply", "body": "answer"}],
        threads, dry_run=False,
    )
    assert replies == [(4242, "answer")]


def test_dry_run_makes_no_gh_calls(monkeypatch):
    threads = [_thread("t-bot", "review-bot", mine=True)]

    def _boom(*a, **k):
        raise AssertionError("no GH write expected in dry-run")

    monkeypatch.setattr(GH, "resolve_pr_review_thread", classmethod(lambda cls, *a, **k: _boom()))
    ai_review._apply_thread_actions(
        [{"thread_id": "t-bot", "action": "resolve"}], threads, dry_run=True
    )


# ------------------------------------------------------------ inline findings


def test_inline_findings_build_comments_with_body_files(monkeypatch):
    captured = {}

    def _fake_review(cls, commit_id, comments, body="", **kw):
        # read each body_file while it still exists (before finally unlinks)
        captured["commit_id"] = commit_id
        captured["comments"] = [
            {**c, "body": open(c["body_file"], encoding="utf-8").read()}
            for c in comments
        ]
        return True

    monkeypatch.setattr(GH, "post_pr_review", classmethod(_fake_review))
    findings = [
        {"path": "a.py", "line": 5, "body": "bug here"},
        {"path": "b.py", "line": 8, "start_line": 6, "side": "LEFT", "body": "range"},
    ]
    ai_review._post_inline_findings(findings, "sha123", dry_run=False)

    assert captured["commit_id"] == "sha123"
    c0, c1 = captured["comments"]
    assert c0["path"] == "a.py" and c0["line"] == 5 and c0["side"] == "RIGHT"
    assert c0["body"] == "bug here"
    assert c1["start_line"] == 6 and c1["side"] == "LEFT" and c1["body"] == "range"


def test_inline_findings_empty_is_noop(monkeypatch):
    monkeypatch.setattr(
        GH, "post_pr_review",
        classmethod(lambda cls, *a, **k: (_ for _ in ()).throw(AssertionError("no post"))),
    )
    ai_review._post_inline_findings([], "sha", dry_run=False)


def _thread_at(node_id, path, line, mine):
    t = _thread(node_id, "review-bot", mine=mine)
    t["path"] = path
    t["line"] = line
    return t


def test_inline_findings_skip_locations_with_existing_bot_thread(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        GH, "post_pr_review",
        classmethod(lambda cls, commit_id, comments, **k: captured.update(paths=[c["path"] for c in comments]) or True),
    )
    threads = [_thread_at("t1", "a.py", 10, mine=True)]  # bot already commented a.py:10
    findings = [
        {"path": "a.py", "line": 10, "body": "dup"},   # should be skipped
        {"path": "b.py", "line": 5, "body": "new"},    # should be posted
    ]
    ai_review._post_inline_findings(findings, "sha", dry_run=False, threads=threads)
    assert captured["paths"] == ["b.py"]


def test_inline_findings_no_dedup_against_non_viewer_thread(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        GH, "post_pr_review",
        classmethod(lambda cls, commit_id, comments, **k: captured.update(n=len(comments)) or True),
    )
    # A thread the viewer did NOT author must not suppress a finding there.
    threads = [_thread_at("t1", "a.py", 10, mine=False)]
    findings = [{"path": "a.py", "line": 10, "body": "x"}]
    ai_review._post_inline_findings(findings, "sha", dry_run=False, threads=threads)
    assert captured["n"] == 1


# ------------------------------------------------------------- gh payload


def test_post_pr_review_skips_when_empty(monkeypatch):
    called = []
    monkeypatch.setattr(
        GH, "do_command_with_retries",
        classmethod(lambda cls, cmd, verbose=False: called.append(cmd) or True),
    )
    assert GH.post_pr_review(commit_id="s", comments=[], body="", pr=1, repo="o/r") is True
    assert called == []


# -------------------------------------------------------------- end to end


def _stub_info(pr_number=42, pr_is_draft=False, rerun_count=0):
    return SimpleNamespace(
        pr_number=pr_number, pr_title="t", pr_body="b",
        pr_url="http://x", sha="deadbeef", pr_is_draft=pr_is_draft,
        rerun_count=rerun_count, base_branch="main", repo_name="acme/repo",
    )


def _wire_common(monkeypatch, review_json, threads, usage=None):
    monkeypatch.setattr(ai_review, "Info", lambda: _stub_info())
    monkeypatch.setattr(GH, "get_pr_diff", classmethod(lambda cls, *a, **k: "DIFF"))
    monkeypatch.setattr(
        GH, "list_pr_review_threads", classmethod(lambda cls, *a, **k: threads)
    )
    turn_usage = usage or Usage(provider="stub")

    class _Stub:
        name = "stub"

        def resolved_model(self):
            return "stub-model"

        def complete(self, system, user_content, tools=None, tool_executor=None,
                     max_tokens=4000, response_schema=None):
            return Turn(reasoning=json.dumps(review_json), usage=turn_usage)

    monkeypatch.setattr(ai_review, "resolve_provider", lambda spec, model="": _Stub())


def test_review_end_to_end_applies_all_actions(monkeypatch):
    threads = [_thread("t-bot", "review-bot")]
    review_json = {
        "change_summary": "Adds a widget.",
        "verdict": "P1",
        "summary_md": "#### Findings\nlooks ok",
        "inline_findings": [{"path": "a.py", "line": 3, "body": "nit"}],
        "thread_actions": [{"thread_id": "t-bot", "action": "resolve"}],
    }
    _wire_common(monkeypatch, review_json, threads)

    posted = {}
    monkeypatch.setattr(
        GH, "post_updateable_comment",
        classmethod(lambda cls, comment_tags_and_bodies, **k: posted.update(comment_tags_and_bodies) or True),
    )
    monkeypatch.setattr(GH, "post_pr_review", classmethod(lambda cls, commit_id, comments, **k: posted.update({"inline": len(comments)}) or True))
    monkeypatch.setattr(GH, "resolve_pr_review_thread", classmethod(lambda cls, tid, **k: posted.update({"resolved": tid}) or True))

    args = SimpleNamespace(provider="stub", model="", prompt="", dry_run=False)
    result = ai_review.review(args)

    body = posted["review"]
    assert body.startswith("---\n\n### Code Review\n\n")
    assert "**Result:** 🔴 P1 — high" in body
    assert "**What changed:** Adds a widget." in body
    assert "#### Findings\nlooks ok" in body
    assert posted["inline"] == 1
    assert posted["resolved"] == "t-bot"
    assert result.is_ok()


def test_review_posts_result_and_change_summary_when_no_findings(monkeypatch):
    threads = []
    review_json = {
        "change_summary": "Refactors the parser.",
        "verdict": "no_issues",
        "summary_md": "",
        "inline_findings": [],
        "thread_actions": [],
    }
    _wire_common(monkeypatch, review_json, threads)
    posted = {}
    monkeypatch.setattr(
        GH, "post_updateable_comment",
        classmethod(lambda cls, comment_tags_and_bodies, **k: posted.update(comment_tags_and_bodies) or True),
    )
    args = SimpleNamespace(provider="stub", model="", prompt="", dry_run=False)
    result = ai_review.review(args)

    # Even with no findings, the comment carries the overall result + change summary.
    assert "**Result:** ✅ No issues found" in posted["review"]
    assert "**What changed:** Refactors the parser." in posted["review"]
    assert result.is_ok()


def test_review_comment_shows_investigation_budget(monkeypatch):
    review_json = {
        "change_summary": "Adds a widget.",
        "verdict": "no_issues",
        "summary_md": "",
        "inline_findings": [],
        "thread_actions": [],
    }
    usage = Usage(provider="stub", tool_rounds=5, max_tool_rounds=13, tool_calls=9)
    _wire_common(monkeypatch, review_json, [], usage=usage)
    posted = {}
    monkeypatch.setattr(
        GH, "post_updateable_comment",
        classmethod(lambda cls, comment_tags_and_bodies, **k: posted.update(comment_tags_and_bodies) or True),
    )
    args = SimpleNamespace(provider="stub", model="", prompt="", dry_run=False)
    result = ai_review.review(args)

    assert "_Investigation: 5/13 rounds, 9 tool calls._" in posted["review"]
    assert result.is_ok()


def test_review_comment_warns_when_budget_exhausted(monkeypatch):
    review_json = {
        "change_summary": "Adds a widget.",
        "verdict": "no_issues",
        "summary_md": "",
        "inline_findings": [],
        "thread_actions": [],
    }
    usage = Usage(
        provider="stub", tool_rounds=13, max_tool_rounds=13, tool_calls=33,
        exhausted=True,
    )
    _wire_common(monkeypatch, review_json, [], usage=usage)
    posted = {}
    monkeypatch.setattr(
        GH, "post_updateable_comment",
        classmethod(lambda cls, comment_tags_and_bodies, **k: posted.update(comment_tags_and_bodies) or True),
    )
    args = SimpleNamespace(provider="stub", model="", prompt="", dry_run=False)
    result = ai_review.review(args)

    assert "[!WARNING]" in posted["review"]
    assert "full investigation budget" in posted["review"]
    assert result.is_ok()


def test_review_comment_no_warning_when_budget_used_but_not_exhausted(monkeypatch):
    # The model used every round but finished with a clean write-up on the last
    # one (exhausted=False). The comment must not falsely warn of incompleteness.
    review_json = {
        "change_summary": "Adds a widget.",
        "verdict": "no_issues",
        "summary_md": "",
        "inline_findings": [],
        "thread_actions": [],
    }
    usage = Usage(
        provider="stub", tool_rounds=13, max_tool_rounds=13, tool_calls=20,
        exhausted=False,
    )
    _wire_common(monkeypatch, review_json, [], usage=usage)
    posted = {}
    monkeypatch.setattr(
        GH, "post_updateable_comment",
        classmethod(lambda cls, comment_tags_and_bodies, **k: posted.update(comment_tags_and_bodies) or True),
    )
    args = SimpleNamespace(provider="stub", model="", prompt="", dry_run=False)
    result = ai_review.review(args)

    assert "[!WARNING]" not in posted["review"]
    assert "_Investigation: 13/13 rounds, 20 tool calls._" in posted["review"]
    assert result.is_ok()


def test_review_fails_when_a_write_fails(monkeypatch):
    threads = [_thread("t-bot", "review-bot")]
    review_json = {
        "summary_md": "looks ok",
        "inline_findings": [],
        "thread_actions": [],
    }
    _wire_common(monkeypatch, review_json, threads)

    # post_updateable_comment reports failure (False) — the job must FAIL, not
    # falsely report a successfully applied review.
    monkeypatch.setattr(
        GH, "post_updateable_comment",
        classmethod(lambda cls, comment_tags_and_bodies, **k: False),
    )

    args = SimpleNamespace(provider="stub", model="", prompt="", bot_login="", dry_run=False)
    result = ai_review.review(args)

    assert result.status == result.Status.FAIL
    assert "failed to post review summary comment" in result.info


@pytest.mark.parametrize("pr_number", [0, -1])
def test_review_skips_when_not_a_pr(monkeypatch, pr_number):
    monkeypatch.setattr(ai_review, "Info", lambda: _stub_info(pr_number=pr_number))
    args = SimpleNamespace(provider="mock", model="", prompt="", bot_login="", dry_run=False)
    result = ai_review.review(args)
    assert result.status == result.Status.SKIPPED


# -------------------------------------------------- blocking verdict / ext


def _blocking_review_json():
    return {
        "change_summary": "Adds a widget.",
        "verdict": "blocking",
        "summary_md": "#### Findings\nnull deref",
        "inline_findings": [
            {"path": "a.py", "line": 3, "body": "this can deref None"}
        ],
        "thread_actions": [],
    }


def _wire_posts_ok(monkeypatch):
    monkeypatch.setattr(
        GH, "post_updateable_comment",
        classmethod(lambda cls, comment_tags_and_bodies, **k: True),
    )
    monkeypatch.setattr(
        GH, "post_pr_review",
        classmethod(lambda cls, commit_id, comments, **k: True),
    )


def test_review_ext_carries_structured_outcome(monkeypatch):
    _wire_common(monkeypatch, _blocking_review_json(), [])
    _wire_posts_ok(monkeypatch)
    args = SimpleNamespace(provider="stub", model="", prompt="", dry_run=False)
    result = ai_review.review(args)

    ext = result.ext["ai_review"]
    assert ext["verdict"] == "blocking"
    assert ext["change_summary"] == "Adds a widget."
    assert ext["findings"] == [
        {"path": "a.py", "line": 3, "body": "this can deref None"}
    ]


def test_blocking_verdict_stays_ok_without_flag(monkeypatch):
    _wire_common(monkeypatch, _blocking_review_json(), [])
    _wire_posts_ok(monkeypatch)
    # No fail_on attribute at all — must default to advisory (OK).
    args = SimpleNamespace(provider="stub", model="", prompt="", dry_run=False)
    result = ai_review.review(args)
    assert result.is_ok()
    assert result.ext["ai_review"]["verdict"] == "blocking"


def test_verdict_fails_when_it_meets_fail_on_threshold(monkeypatch):
    _wire_common(monkeypatch, _blocking_review_json(), [])
    _wire_posts_ok(monkeypatch)
    args = SimpleNamespace(
        provider="stub", model="", prompt="", dry_run=False, fail_on="blocking"
    )
    result = ai_review.review(args)
    assert result.status == result.Status.FAIL
    assert result.ext["ai_review"]["verdict"] == "blocking"


def test_verdict_below_fail_on_threshold_stays_ok(monkeypatch):
    # A P1 verdict with --fail-on blocking is below the bar, so the job stays OK.
    review_json = dict(_blocking_review_json(), verdict="P1")
    _wire_common(monkeypatch, review_json, [])
    _wire_posts_ok(monkeypatch)
    args = SimpleNamespace(
        provider="stub", model="", prompt="", dry_run=False, fail_on="blocking"
    )
    result = ai_review.review(args)
    assert result.is_ok()


def test_lower_fail_on_threshold_fails_on_a_lesser_verdict(monkeypatch):
    # The same P1 verdict fails once the threshold is lowered to P2 (P1 ⊒ P2).
    review_json = dict(_blocking_review_json(), verdict="P1")
    _wire_common(monkeypatch, review_json, [])
    _wire_posts_ok(monkeypatch)
    args = SimpleNamespace(
        provider="stub", model="", prompt="", dry_run=False, fail_on="P2"
    )
    result = ai_review.review(args)
    assert result.status == result.Status.FAIL


def test_request_changes_fires_when_verdict_meets_threshold(monkeypatch):
    _wire_common(monkeypatch, _blocking_review_json(), [])
    _wire_posts_ok(monkeypatch)
    calls = {}
    monkeypatch.setattr(
        GH, "request_changes_pr",
        classmethod(lambda cls, body, commit_id=None, **k: calls.update({"rc": body}) or True),
    )
    monkeypatch.setattr(
        GH, "approve_pr",
        classmethod(lambda cls, **k: calls.update({"approve": True}) or True),
    )
    args = SimpleNamespace(
        provider="stub", model="", prompt="", dry_run=False,
        request_changes_on="blocking", approve_up_to="nits",
    )
    result = ai_review.review(args)
    # Blocking verdict meets the threshold → REQUEST_CHANGES, never APPROVE.
    assert "rc" in calls and "approve" not in calls
    assert result.is_ok()


def test_clean_verdict_approves_and_dismisses(monkeypatch):
    review_json = dict(_blocking_review_json(), verdict="no_issues", inline_findings=[])
    _wire_common(monkeypatch, review_json, [])
    _wire_posts_ok(monkeypatch)
    calls = {}
    monkeypatch.setattr(
        GH, "request_changes_pr",
        classmethod(lambda cls, body, commit_id=None, **k: calls.update({"rc": True}) or True),
    )
    monkeypatch.setattr(
        GH, "approve_pr",
        classmethod(lambda cls, commit_id=None, **k: calls.update({"approve": True}) or True),
    )
    args = SimpleNamespace(
        provider="stub", model="", prompt="", dry_run=False,
        request_changes_on="blocking", approve_up_to="nits",
    )
    result = ai_review.review(args)
    # Clean verdict, below the request-changes bar → APPROVE (dismisses a prior
    # REQUEST_CHANGES), not REQUEST_CHANGES.
    assert "approve" in calls and "rc" not in calls
    assert result.is_ok()


def test_approve_up_to_ceiling_is_configurable(monkeypatch):
    # A P3 verdict is above a `nits` ceiling (no approve) but at/below a `P3`
    # ceiling (approve). No request-changes configured, so neither fires below.
    review_json = dict(_blocking_review_json(), verdict="P3", inline_findings=[])
    for ceiling, expect_approve in (("nits", False), ("P3", True)):
        _wire_common(monkeypatch, review_json, [])
        _wire_posts_ok(monkeypatch)
        calls = {}
        monkeypatch.setattr(
            GH, "approve_pr",
            classmethod(lambda cls, commit_id=None, **k: calls.update({"approve": True}) or True),
        )
        args = SimpleNamespace(
            provider="stub", model="", prompt="", dry_run=False,
            approve_up_to=ceiling,
        )
        ai_review.review(args)
        assert ("approve" in calls) is expect_approve, ceiling


def test_contradictory_gate_levels_are_rejected(monkeypatch):
    # approve ceiling must be strictly below the request-changes / fail floors.
    _wire_common(monkeypatch, dict(_blocking_review_json(), verdict="no_issues",
                                   inline_findings=[]), [])
    _wire_posts_ok(monkeypatch)
    for rc_on, fail_on in (("P2", ""), ("", "P2"), ("P1", "P2")):
        args = SimpleNamespace(
            provider="stub", model="", prompt="", dry_run=False,
            approve_up_to="P2", request_changes_on=rc_on, fail_on=fail_on,
        )
        with pytest.raises(ValueError, match="strictly less severe"):
            ai_review.review(args)
    # A strictly-lower ceiling is accepted.
    monkeypatch.setattr(GH, "approve_pr", classmethod(lambda cls, **k: True))
    args = SimpleNamespace(
        provider="stub", model="", prompt="", dry_run=False,
        approve_up_to="nits", request_changes_on="P3", fail_on="P3",
    )
    assert ai_review.review(args).is_ok()


def test_prompt_from_base_reads_base_branch(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        ai_review.Shell, "get_output_or_raise",
        classmethod(lambda cls, cmd, verbose=False: captured.update({"cmd": cmd}) or "BASE GUIDANCE"),
    )
    captured_content = {}
    orig_build = ai_review._build_user_content
    monkeypatch.setattr(
        ai_review, "_build_user_content",
        lambda info, diff, threads, project_prompt: captured_content.update(
            {"prompt": project_prompt}
        ) or orig_build(info, diff, threads, project_prompt),
    )
    _wire_common(monkeypatch, dict(_blocking_review_json(), verdict="no_issues",
                                   inline_findings=[]), [])
    _wire_posts_ok(monkeypatch)
    args = SimpleNamespace(
        provider="stub", model="", prompt="ci/prompts/code_review.md",
        prompt_from_base=True, dry_run=False,
    )
    ai_review.review(args)
    # The prompt came from the base-branch fetch, not the local checkout.
    assert "contents/ci/prompts/code_review.md?ref=" in captured["cmd"]
    assert captured_content["prompt"] == "BASE GUIDANCE"


def test_review_ext_caps_findings(monkeypatch):
    many = [{"path": f"f{i}.py", "line": i, "body": "x"} for i in range(40)]
    review_json = dict(_blocking_review_json(), inline_findings=many)
    _wire_common(monkeypatch, review_json, [])
    _wire_posts_ok(monkeypatch)
    args = SimpleNamespace(provider="stub", model="", prompt="", dry_run=False)
    result = ai_review.review(args)
    ext = result.ext["ai_review"]
    assert len(ext["findings"]) == ai_review._EXT_MAX_FINDINGS
    assert ext["findings_overflow"] == 40 - ai_review._EXT_MAX_FINDINGS
