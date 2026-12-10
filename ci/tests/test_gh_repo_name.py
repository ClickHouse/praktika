import shutil
import tempfile

from praktika.gh import GH
from praktika.gh_auth import GHAuth
from praktika.utils import Shell


def test_repo_name_from_git_remote_url():
    assert (
        GH._repo_name_from_git_remote_url("git@github.com:ClickHouse/praktika.git")
        == "ClickHouse/praktika"
    )
    assert (
        GH._repo_name_from_git_remote_url(
            "https://github.com/ClickHouse/praktika.git"
        )
        == "ClickHouse/praktika"
    )
    assert (
        GH._repo_name_from_git_remote_url(
            "ssh://git@github.com/ClickHouse/praktika.git"
        )
        == "ClickHouse/praktika"
    )


def test_changed_file_statuses_include_rename_source_and_added_like_files():
    output = (
        '[{"filename":"src/a.cpp","status":"modified"},'
        '{"filename":"src/new.cpp","status":"added"}]'
        '[{"filename":"src/copied.cpp","status":"copied"},'
        '{"filename":"src/renamed.cpp","status":"renamed",'
        '"previous_filename":"src/old.cpp"}]'
    )

    statuses = GH._parse_changed_file_statuses(output, is_pull_request=True)

    assert statuses == {
        "src/a.cpp": GH.FileStatus.MODIFIED,
        "src/new.cpp": GH.FileStatus.ADDED,
        "src/copied.cpp": GH.FileStatus.COPIED,
        "src/renamed.cpp": GH.FileStatus.RENAMED,
        "src/old.cpp": GH.FileStatus.RENAMED_FROM,
    }
    assert GH.changed_files_from_statuses(statuses) == [
        "src/a.cpp",
        "src/new.cpp",
        "src/copied.cpp",
        "src/renamed.cpp",
        "src/old.cpp",
    ]
    assert GH.added_files_from_statuses(statuses) == [
        "src/new.cpp",
        "src/copied.cpp",
        "src/renamed.cpp",
    ]


def test_changed_and_added_files_share_cached_github_response(monkeypatch):
    info = type(
        "Info",
        (),
        {
            "is_local_run": False,
            "repo_name": "ClickHouse/praktika",
            "sha": "abc123",
            "pr_number": 42,
            "is_merge_queue_event": False,
            "is_push_event": False,
            "linked_pr_number": 0,
        },
    )()
    calls = []

    def fake_info():
        return info

    def fake_get_res_stdout_stderr(command):
        calls.append(command)
        return 0, '[{"filename":"new.py","status":"added"}]', ""

    import praktika.gh as gh_module

    monkeypatch.setattr(gh_module, "Info", fake_info)
    monkeypatch.setattr(GH, "_changed_file_statuses_cache", {})
    monkeypatch.setattr(
        Shell, "get_res_stdout_stderr", staticmethod(fake_get_res_stdout_stderr)
    )

    assert GH.get_changed_files() == ["new.py"]
    assert GH.get_added_files() == ["new.py"]
    assert calls == ["gh api repos/ClickHouse/praktika/pulls/42/files --paginate"]


def test_gh_pages_url_normalizes_destination():
    assert (
        GH.gh_pages_url(repo="ClickHouse/praktika", destination_dir="/coverage/pr-1/")
        == "https://clickhouse.github.io/praktika/coverage/pr-1/"
    )


def test_gh_pages_destination_rejects_parent_traversal():
    try:
        GH.gh_pages_url(repo="ClickHouse/praktika", destination_dir="../bad")
    except ValueError as ex:
        assert "Invalid GitHub Pages destination" in str(ex)
    else:
        assert False, "Expected invalid destination to raise"


def test_write_gh_pages_index_lists_top_level_entries(tmp_path):
    (tmp_path / "coverage").mkdir()
    (tmp_path / "coverage" / "index.html").write_text("coverage", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "asset.txt").write_text("asset", encoding="utf-8")
    (tmp_path / ".nojekyll").touch()
    (tmp_path / ".hidden").mkdir()

    GH._write_gh_pages_index(tmp_path)

    index = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert '<a href="asset.txt">asset.txt</a>' in index
    assert '<a href="coverage/">coverage/</a>' in index
    assert '<a href="docs/">docs/</a>' in index
    assert ".nojekyll" not in index
    assert ".hidden" not in index


def test_publish_gh_pages_copies_source_and_pushes(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.html").write_text("coverage", encoding="utf-8")

    temp_root = tmp_path / "publish"
    temp_root.mkdir()
    commands = []
    run_commands = []

    def _fake_mkdtemp(prefix):
        assert prefix == "praktika-gh-pages-"
        return str(temp_root)

    def _fake_check(
        cls,
        command,
        log_file=None,
        strict=False,
        verbose=False,
        dry_run=False,
        stdin_str=None,
        timeout=None,
        retries=1,
        **kwargs,
    ):
        commands.append(command)
        if command.startswith("git worktree add"):
            (temp_root / "worktree").mkdir(exist_ok=True)
        return True

    def _fake_run(
        cls,
        command,
        log_file=None,
        strict=False,
        verbose=True,
        dry_run=False,
        stdin_str=None,
        timeout=None,
        retries=1,
        retry_errors="",
        **kwargs,
    ):
        run_commands.append(command)
        if "ls-remote" in command:
            return 0
        if command.endswith("diff --cached --quiet"):
            return 1
        return 0

    real_rmtree = shutil.rmtree

    def _fake_rmtree(path, *args, **kwargs):
        if str(path) == str(temp_root):
            return
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", _fake_mkdtemp)
    monkeypatch.setattr(shutil, "rmtree", _fake_rmtree)
    monkeypatch.setattr(Shell, "check", classmethod(_fake_check))
    monkeypatch.setattr(Shell, "run", classmethod(_fake_run))

    url = GH.publish_gh_pages(
        str(source),
        repo="ClickHouse/praktika",
        destination_dir="/coverage/pr-1/",
        commit_message="publish coverage",
        github_token="ghs_test_token",
        verbose=False,
    )

    assert url == "https://clickhouse.github.io/praktika/coverage/pr-1/"
    assert (temp_root / "worktree" / "coverage" / "pr-1" / "index.html").read_text(
        encoding="utf-8"
    ) == "coverage"
    root_index = (temp_root / "worktree" / "index.html").read_text(encoding="utf-8")
    assert '<a href="coverage/">coverage/</a>' in root_index
    assert ".nojekyll" not in root_index
    assert any(
        command.startswith("git remote add praktika-gh-pages-")
        and command.endswith(" https://github.com/ClickHouse/praktika.git")
        for command in commands
    )
    assert any(
        command.startswith("git fetch --depth=1 praktika-gh-pages-")
        and "+refs/heads/gh-pages:" in command
        for command in commands
    )
    assert (
        f"git -C {temp_root / 'worktree'} config user.name 'praktika[bot]'"
        in commands
    )
    assert (
        f"git -C {temp_root / 'worktree'} config user.email 'praktika[bot]@users.noreply.github.com'"
        in commands
    )
    assert any(
        command.startswith(f"git -C {temp_root / 'worktree'} push praktika-gh-pages-")
        and command.endswith(" HEAD:gh-pages")
        for command in commands
    )
    assert f"git -C {temp_root / 'worktree'} add -f -A -- coverage/pr-1" in commands
    assert any(
        command.startswith("git worktree remove --force") for command in run_commands
    )
    assert any(
        command.startswith("git remote remove praktika-gh-pages-")
        for command in run_commands
    )
    assert all("ghs_test_token" not in command for command in commands + run_commands)


def test_publish_gh_pages_initializes_missing_branch_with_force_rm(
    tmp_path, monkeypatch
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.html").write_text("coverage", encoding="utf-8")

    temp_root = tmp_path / "publish"
    temp_root.mkdir()
    commands = []
    run_commands = []

    def _fake_mkdtemp(prefix):
        assert prefix == "praktika-gh-pages-"
        return str(temp_root)

    def _fake_check(
        cls,
        command,
        log_file=None,
        strict=False,
        verbose=False,
        dry_run=False,
        stdin_str=None,
        timeout=None,
        retries=1,
        **kwargs,
    ):
        commands.append(command)
        if command.startswith("git worktree add"):
            (temp_root / "worktree").mkdir(exist_ok=True)
        return True

    def _fake_run(
        cls,
        command,
        log_file=None,
        strict=False,
        verbose=True,
        dry_run=False,
        stdin_str=None,
        timeout=None,
        retries=1,
        retry_errors="",
        **kwargs,
    ):
        run_commands.append(command)
        if "ls-remote" in command:
            return 2
        if command.endswith("diff --cached --quiet"):
            return 1
        return 0

    real_rmtree = shutil.rmtree

    def _fake_rmtree(path, *args, **kwargs):
        if str(path) == str(temp_root):
            return
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", _fake_mkdtemp)
    monkeypatch.setattr(shutil, "rmtree", _fake_rmtree)
    monkeypatch.setattr(Shell, "check", classmethod(_fake_check))
    monkeypatch.setattr(Shell, "run", classmethod(_fake_run))

    url = GH.publish_gh_pages(
        str(source),
        repo="ClickHouse/praktika",
        destination_dir="/coverage/pr-1/",
        commit_message="publish coverage",
        github_token="ghs_test_token",
        verbose=False,
    )

    assert url == "https://clickhouse.github.io/praktika/coverage/pr-1/"
    assert any(command.endswith(" checkout --orphan gh-pages") for command in commands)
    assert any(
        command.endswith(" rm -rf --ignore-unmatch .") for command in commands
    )
    assert not any(command.startswith("git fetch ") for command in commands)


def test_publish_gh_pages_requests_contents_write_token(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.html").write_text("coverage", encoding="utf-8")

    temp_root = tmp_path / "publish"
    temp_root.mkdir()
    requested_permissions = []

    def _fake_get_installation_token(cls, required_permissions=None):
        requested_permissions.append(required_permissions)
        return "ghs_test_token"

    def _fake_mkdtemp(prefix):
        assert prefix == "praktika-gh-pages-"
        return str(temp_root)

    def _fake_check(
        cls,
        command,
        log_file=None,
        strict=False,
        verbose=False,
        dry_run=False,
        stdin_str=None,
        timeout=None,
        retries=1,
        **kwargs,
    ):
        if command.startswith("git worktree add"):
            (temp_root / "worktree").mkdir(exist_ok=True)
        return True

    def _fake_run(
        cls,
        command,
        log_file=None,
        strict=False,
        verbose=True,
        dry_run=False,
        stdin_str=None,
        timeout=None,
        retries=1,
        retry_errors="",
        **kwargs,
    ):
        if "ls-remote" in command:
            return 0
        if command.endswith("diff --cached --quiet"):
            return 1
        return 0

    real_rmtree = shutil.rmtree

    def _fake_rmtree(path, *args, **kwargs):
        if str(path) == str(temp_root):
            return
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(
        GHAuth,
        "get_installation_token",
        classmethod(_fake_get_installation_token),
    )
    monkeypatch.setattr(tempfile, "mkdtemp", _fake_mkdtemp)
    monkeypatch.setattr(shutil, "rmtree", _fake_rmtree)
    monkeypatch.setattr(Shell, "check", classmethod(_fake_check))
    monkeypatch.setattr(Shell, "run", classmethod(_fake_run))

    GH.publish_gh_pages(
        str(source),
        repo="ClickHouse/praktika",
        destination_dir="/coverage/pr-1/",
        commit_message="publish coverage",
        verbose=False,
    )

    assert requested_permissions == [{"contents": "write"}]


def test_publish_gh_pages_refuses_empty_source(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()

    temp_root = tmp_path / "publish"
    temp_root.mkdir()

    def _fake_mkdtemp(prefix):
        assert prefix == "praktika-gh-pages-"
        return str(temp_root)

    def _fake_check(
        cls,
        command,
        log_file=None,
        strict=False,
        verbose=False,
        dry_run=False,
        stdin_str=None,
        timeout=None,
        retries=1,
        **kwargs,
    ):
        if command.startswith("git worktree add"):
            (temp_root / "worktree").mkdir(exist_ok=True)
        return True

    def _fake_run(
        cls,
        command,
        log_file=None,
        strict=False,
        verbose=True,
        dry_run=False,
        stdin_str=None,
        timeout=None,
        retries=1,
        retry_errors="",
        **kwargs,
    ):
        if "ls-remote" in command:
            return 0
        return 0

    real_rmtree = shutil.rmtree

    def _fake_rmtree(path, *args, **kwargs):
        if str(path) == str(temp_root):
            return
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", _fake_mkdtemp)
    monkeypatch.setattr(shutil, "rmtree", _fake_rmtree)
    monkeypatch.setattr(Shell, "check", classmethod(_fake_check))
    monkeypatch.setattr(Shell, "run", classmethod(_fake_run))

    try:
        GH.publish_gh_pages(
            str(source),
            repo="ClickHouse/praktika",
            destination_dir="/coverage/pr-1/",
            commit_message="publish coverage",
            github_token="ghs_test_token",
            verbose=False,
        )
        assert False, "expected empty source failure"
    except RuntimeError as e:
        assert "No GitHub Pages files copied" in str(e)


def test_publish_gh_pages_can_merge_without_cleaning_destination(
    tmp_path, monkeypatch
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.html").write_text("latest", encoding="utf-8")

    temp_root = tmp_path / "publish"
    temp_root.mkdir()
    commands = []

    def _fake_mkdtemp(prefix):
        assert prefix == "praktika-gh-pages-"
        return str(temp_root)

    def _fake_check(
        cls,
        command,
        log_file=None,
        strict=False,
        verbose=False,
        dry_run=False,
        stdin_str=None,
        timeout=None,
        retries=1,
        **kwargs,
    ):
        commands.append(command)
        if command.startswith("git worktree add"):
            old_report = temp_root / "worktree" / "coverage" / "pr-old"
            old_report.mkdir(parents=True, exist_ok=True)
            (old_report / "index.html").write_text("old", encoding="utf-8")
        return True

    def _fake_run(
        cls,
        command,
        log_file=None,
        strict=False,
        verbose=True,
        dry_run=False,
        stdin_str=None,
        timeout=None,
        retries=1,
        retry_errors="",
        **kwargs,
    ):
        if "ls-remote" in command:
            return 0
        if command.endswith("diff --cached --quiet"):
            return 1
        return 0

    real_rmtree = shutil.rmtree

    def _fake_rmtree(path, *args, **kwargs):
        if str(path) == str(temp_root):
            return
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", _fake_mkdtemp)
    monkeypatch.setattr(shutil, "rmtree", _fake_rmtree)
    monkeypatch.setattr(Shell, "check", classmethod(_fake_check))
    monkeypatch.setattr(Shell, "run", classmethod(_fake_run))

    GH.publish_gh_pages(
        str(source),
        repo="ClickHouse/praktika",
        destination_dir="coverage",
        commit_message="publish latest coverage index",
        github_token="ghs_test_token",
        verbose=False,
        clean_destination=False,
    )

    worktree = temp_root / "worktree"
    assert (worktree / "coverage" / "index.html").read_text(
        encoding="utf-8"
    ) == "latest"
    assert (worktree / "coverage" / "pr-old" / "index.html").read_text(
        encoding="utf-8"
    ) == "old"
    assert f"git -C {worktree} add -f -A -- coverage" in commands
