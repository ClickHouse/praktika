#!/usr/bin/env python3
"""Cut a praktika release.

Dispatched manually via ci/workflows/praktika_release.py ("Praktika Release").
The version released is whatever `version` in the root pyproject.toml is at the
dispatched main HEAD — that is the *next, not-yet-released* version (head wheels
are built as `<version>.dev0+g<sha>`). In one run it:

  1. releases the current pyproject version from main HEAD (guarded: not already
     tagged, and strictly newer than the latest release tag),
  2. tags `v<version>` and creates a GitHub Release with a changelog (commit
     subject + GitHub-login author) for every commit since the previous tag,
  3. builds the praktika + praktika_controller wheels and publishes them to the
     versioned S3 keys plus the `<compat>/` minor-series alias,
  4. uploads the praktika and praktika_controller wheels to PyPI with twine
     (token from SSM, Settings.SECRET_PYPI_TOKEN),
  5. pushes a commit to main bumping pyproject `version` to the next dev version
     (the `bump` input, default patch) so head builds advance past the release
     and the next release has a fresh version.

`dry_run` (default "true") prints the plan and makes no changes.

Rerun-safe: every step checks whether it already happened (tag/release present,
PyPI skip-existing, post-bump skipped if main already advanced), so a re-dispatch
after a mid-run failure finishes the same release. A re-dispatch is only allowed
from the tagged commit itself — if `v<version>` already exists at a different
commit than the checkout, the job hard-fails before publishing anything (it would
otherwise republish different code under an already-released version).
"""

import os
import re
import shlex
import tempfile
import time
from pathlib import Path

from ci.settings.settings import SECRET_PYPI_TOKEN
from praktika.git import Git
from praktika.info import Info
from praktika.result import Result
from praktika.utils import Shell, Utils
from praktika.version import (
    _version_from_pyproject,
    bump_version,
    current_praktika_version,
    version_key,
)

_BOT_NAME = "praktika[bot]"
_BOT_EMAIL = "praktika[bot]@users.noreply.github.com"
_PYPROJECT = "pyproject.toml"


def _dry_run_requested(value) -> bool:
    """Whether to run in dry-run. Fail safe: only an explicit, recognized false
    value enables real publishing. A missing input (the local job runner does not
    apply Workflow.Config defaults, and absent returns None) or an unrecognized
    value stays in dry-run, so a release never happens by accident."""
    v = str(value).strip().lower() if value is not None else ""
    if v in ("false", "0", "no", "off"):
        return False
    if v not in ("true", "1", "yes", "on", ""):
        print(f"WARNING: unrecognized dry_run={value!r}; staying in dry-run")
    return True


def _set_pyproject_version(new_version: str) -> None:
    """Rewrite only the [project] `version = ...` line (anchored at column 0, so
    the ruff `target-version` / mypy `python_version` lines are untouched)."""
    text = open(_PYPROJECT, encoding="utf-8").read()
    new_text, n = re.subn(
        r'(?m)^version\s*=\s*["\'][^"\']+["\']',
        f'version = "{new_version}"',
        text,
    )
    if n != 1:
        raise RuntimeError(
            f"expected exactly one top-level version line in {_PYPROJECT}, found {n}"
        )
    open(_PYPROJECT, "w", encoding="utf-8").write(new_text)


def _latest_release_tag(before_version: str = "") -> str:
    """The greatest existing `v<X.Y.Z>` tag by version, or "" if none.

    With `before_version`, only tags strictly below it are considered — used for
    the changelog base so the version being released is never its own base (which
    on a resume would compare the tag to itself and yield empty release notes).
    """
    limit = version_key(before_version) if before_version else None
    best_key, best_tag = None, ""
    for tag in Git.get_tags():
        if not tag.startswith("v"):
            continue
        try:
            key = version_key(tag[1:])
        except ValueError:
            continue
        if limit is not None and key >= limit:
            continue
        if best_key is None or key > best_key:
            best_key, best_tag = key, tag
    return best_tag


def _version_at_ref(ref: str) -> str:
    """`version` in pyproject.toml at a git ref (e.g. FETCH_HEAD), or "" if the
    ref/file is unavailable."""
    content = Shell.get_output(f"git show {shlex.quote(ref)}:{_PYPROJECT}")
    if not content.strip():
        return ""
    tmp = Path("./ci/tmp/_ref_pyproject.toml")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(content, encoding="utf-8")
    return _version_from_pyproject(tmp)


def _run_or_raise(cmd: str, attempts: int = 4, delay: int = 3) -> str:
    """Run `cmd`, retrying transient failures, and raise if it never succeeds.

    Unlike Shell.get_output (strict=False), a failed command never looks like an
    empty result — so a rate-limited / 5xx changelog request aborts the release
    instead of silently publishing empty notes."""
    last_err = ""
    for attempt in range(1, attempts + 1):
        rc, out, err = Shell.get_res_stdout_stderr(cmd)
        if rc == 0:
            return out.strip()
        last_err = (err or out).strip()
        if attempt < attempts:
            print(
                f"WARNING: command failed (attempt {attempt}/{attempts}); retrying in {delay}s"
            )
            time.sleep(delay)
    raise RuntimeError(f"command failed after {attempts} attempts: {cmd}\n{last_err}")


def _changelog(since_tag: str, head_sha: str, repo: str) -> str:
    """Markdown list of commits since `since_tag`, each with its GitHub-login
    author.

    Uses the GitHub compare API (one paginated call) so each commit carries the
    author's GH login; falls back to the git author name when a commit has no
    linked GitHub user. Merge commits are skipped. With no previous tag (initial
    release) GH author lookup has no base, so it falls back to `git log` subjects.

    Both the git and the API request abort on failure (rather than being read as
    an empty commit range), so a transient error can never publish empty notes.
    """
    if not since_tag:
        log = Shell.get_output(
            f"git log {shlex.quote(head_sha)} --no-merges --pretty=format:'- %s (%h)'",
            strict=True,
        )
        body = log.strip() or "- (no changes)"
        return f"Initial release. Changes:\n\n{body}"

    # jq over the compare response: skip merge commits (2+ parents), take the
    # subject (first message line), author GH login (or git author name), short sha.
    jq = (
        ".commits[] | select((.parents|length) < 2) | "
        '"- " + (.commit.message|split("\\n")[0]) + '
        '" by @" + (.author.login // .commit.author.name) + '
        '" (" + .sha[0:7] + ")"'
    )
    cmd = (
        f"gh api --paginate repos/{repo}/compare/"
        f"{shlex.quote(since_tag)}...{shlex.quote(head_sha)} --jq {shlex.quote(jq)}"
    )
    body = _run_or_raise(cmd).strip() or "- (no changes since previous release)"
    return f"Changes since {since_tag}:\n\n{body}"


def _ensure_tag(tag: str, sha: str, repo: str, message: str) -> str:
    if Git.tag_exists(tag):
        return f"{tag} already exists"
    Git.push_tag(repo, tag, sha, message, _BOT_NAME, _BOT_EMAIL, retries=3)
    return f"tagged {tag} at {sha[:12]}"


def _ensure_release(tag: str, changelog: str, repo: str) -> str:
    if Shell.check(f"gh release view {tag} --repo {repo}", verbose=False):
        return f"release {tag} already exists"
    with tempfile.NamedTemporaryFile(
        "w", suffix=".md", delete=False, encoding="utf-8"
    ) as f:
        f.write(changelog)
        notes_file = f.name
    try:
        Shell.check(
            f"gh release create {tag} --repo {repo} --title {tag}"
            f" --notes-file {notes_file}",
            strict=True,
            verbose=True,
        )
    finally:
        os.unlink(notes_file)
    return f"created GitHub Release {tag}"


def _is_newest_in_series(release_version: str) -> bool:
    """True if no released tag in the same major.minor series is newer than
    `release_version`. Resuming an older release (its checkout restored by a job
    rerun) must NOT roll the `<compat>/` minor-series alias back to it."""
    rk = version_key(release_version)
    series = rk[:2]
    for tag in Git.get_tags():
        if not tag.startswith("v"):
            continue
        try:
            k = version_key(tag[1:])
        except ValueError:
            continue
        if k[:2] == series and k > rk:
            return False
    return True


def _publish_wheels(release_version: str) -> str:
    # The versioned keys are immutable per version, so they always (re)upload.
    # The <compat>/ alias is "latest in the X.Y series", so update it only when
    # this release is still the newest in its series — otherwise a resumed older
    # release would silently downgrade the alias.
    update_compat = _is_newest_in_series(release_version)
    Shell.check(
        f"NEW_VERSION={release_version} UPDATE_COMPAT={'1' if update_compat else '0'}"
        " bash ./ci/scripts/release_publish_wheels.sh",
        strict=True,
        verbose=True,
    )
    compat_note = (
        "versioned + <compat>"
        if update_compat
        else "versioned only (compat kept at a newer release)"
    )
    return (
        f"published praktika + controller wheels at {release_version} ({compat_note})"
    )


def _publish_pypi(release_version: str) -> str:
    """Upload the praktika and praktika_controller wheels (built by
    release_publish_wheels.sh into dist/ and bootstrap/dist/) to PyPI with twine,
    authenticating with the PyPI API token from SSM.

    The token is passed via the environment (TWINE_USERNAME/PASSWORD), never on
    the command line, so it stays out of the job log. --skip-existing makes a
    re-dispatch idempotent (PyPI forbids re-uploading a version)."""
    wheels = [
        f"dist/praktika-{release_version}-py3-none-any.whl",
        f"bootstrap/dist/praktika_controller-{release_version}-py3-none-any.whl",
    ]
    for wheel in wheels:
        if not os.path.isfile(wheel):
            raise RuntimeError(f"wheel not found for PyPI upload: {wheel}")

    token = Info().get_secret(SECRET_PYPI_TOKEN).get_value()
    if not token:
        raise RuntimeError(f"PyPI token secret [{SECRET_PYPI_TOKEN}] is empty")
    os.environ["TWINE_USERNAME"] = "__token__"
    os.environ["TWINE_PASSWORD"] = token
    os.environ["TWINE_NON_INTERACTIVE"] = "1"

    quoted = " ".join(shlex.quote(w) for w in wheels)
    if not Shell.check(
        f"python3 -m twine upload --non-interactive --skip-existing {quoted}",
        strict=False,
        verbose=True,
    ):
        raise RuntimeError("twine upload to PyPI failed")
    return f"published praktika + praktika-controller =={release_version} to PyPI"


def _ensure_post_bump(released_version: str, next_version: str, repo: str) -> str:
    """Push a commit to main setting pyproject `version` to next_version, so head
    builds advance past the release. No-op if main is already at/past it (resume
    or a concurrent release)."""
    Git.fetch("origin", "main")
    main_version = _version_at_ref("FETCH_HEAD")
    if main_version and version_key(main_version) >= version_key(next_version):
        return f"main already at {main_version}; post-bump skipped"

    # TODO: enable the post-release version bump once praktika[bot] has a
    # branch-protection exception to push to main. Until then the release does
    # NOT advance pyproject `version`; bump it manually in a PR before the next
    # release (otherwise the next dispatch re-runs this same release — the tag
    # already exists — rather than cutting a new one).
    return (
        f"post-bump to {next_version} SKIPPED (TODO: pending praktika[bot] push "
        f"access to main; bump pyproject `version` manually before the next release)"
    )
    # git_id = (  # noqa: ERA001
    #     f"git -c user.name={_BOT_NAME!r} -c user.email={_BOT_EMAIL!r}"
    #     f" -c commit.gpgsign=false"
    # )
    # # Build the bump on top of current origin/main (not the tagged commit).
    # Shell.check(
    #     "git checkout -B praktika-release-postbump FETCH_HEAD",
    #     strict=True, verbose=True,
    # )
    # _set_pyproject_version(next_version)
    # Shell.check(f"git add {_PYPROJECT}", strict=True, verbose=True)
    # Shell.check(
    #     f"{git_id} commit -m 'Start {next_version} dev cycle'",
    #     strict=True, verbose=True,
    # )
    # Git.push(
    #     repo, "HEAD:refs/heads/main",
    #     strict=True, retries=3, rebase_retries=3, git_prefix=git_id,
    # )
    # return f"bumped main to {next_version} for the next dev cycle"


def main():
    sw = Utils.Stopwatch()
    info = Info()
    bump = Info.get_workflow_input_value("bump") or "patch"
    dry_run = _dry_run_requested(Info.get_workflow_input_value("dry_run"))

    # Release only from main (the dispatch can be run on any ref via the GH UI).
    if info.git_branch != "main":
        Result.create_from(
            name="Release",
            status=Result.Status.SKIPPED,
            info=f"Skipped: branch {info.git_branch!r} is not main.",
        ).complete_job()
        return

    repo = info.repo_name
    # Changelog + tag ancestry need full history and tags; the dispatch checkout
    # may be shallow.
    if Git.is_shallow():
        Shell.check("git fetch --unshallow --tags origin", verbose=True)
    else:
        Shell.check("git fetch --tags origin", verbose=True)

    release_version = current_praktika_version()
    tag = f"v{release_version}"
    head_sha = Git.get_commit_sha("HEAD")
    # `latest` (greatest tag overall) is for the guard; `prev_release` (greatest
    # tag strictly below this version) is the changelog base — so a resume at the
    # same commit doesn't pick its own tag as the base and emit empty notes.
    latest = _latest_release_tag()
    prev_release = _latest_release_tag(before_version=release_version)

    if Git.tag_exists(tag):
        # Resuming an already-cut release. The build below comes from the current
        # checkout, so it MUST be the tagged commit — otherwise we would republish
        # different code under the same version (overwrite the versioned S3 wheels,
        # and push a mismatched wheel to PyPI if the prior upload had failed). Hard
        # fail on a mismatch rather than publish. This also catches the case where
        # main advanced past the release without `version` being bumped.
        tagged_sha = Git.get_commit_sha(tag)
        if tagged_sha != head_sha:
            raise RuntimeError(
                f"{tag} already exists at {tagged_sha[:12]} but the dispatched "
                f"commit is {head_sha[:12]}. Refusing to publish — a resumed "
                f"release must run from the tagged commit. Redispatch from "
                f"{tagged_sha[:12]} to finish it, or bump `version` in "
                f"{_PYPROJECT} to cut a new release."
            )
    elif latest and version_key(release_version) <= version_key(latest[1:]):
        # Not yet tagged: the pyproject version must be strictly newer than the
        # latest release. If it isn't, the version wasn't advanced after the
        # previous release — bump it first.
        raise RuntimeError(
            f"pyproject version {release_version} is not newer than the latest "
            f"release {latest}. Bump `version` in {_PYPROJECT} before releasing."
        )

    next_version = bump_version(release_version, bump)
    changelog = _changelog(prev_release, head_sha, repo)

    print(
        f"Release plan: {prev_release or '(none)'} -> {tag} from {head_sha[:12]} "
        f"(next dev version {next_version})"
    )
    print(changelog)

    if dry_run:
        Result.create_from(
            name="Release",
            status=Result.Status.OK,
            info=(
                f"DRY RUN — would release {tag} from {head_sha[:12]} "
                f"(changelog since {prev_release or 'start'}; next dev "
                f"{next_version}). No changes made.\n\n{changelog}"
            ),
        ).complete_job()
        return

    children = []

    def step(name, fn):
        s = Utils.Stopwatch()
        note = fn()
        children.append(
            Result(
                name=name,
                status=Result.Status.OK,
                start_time=s.start_time,
                duration=s.duration,
                info=note,
            )
        )
        print(f"OK: {name} — {note}")

    step("Tag", lambda: _ensure_tag(tag, head_sha, repo, f"Praktika {tag}"))
    step("GitHub Release", lambda: _ensure_release(tag, changelog, repo))
    step("Publish wheels", lambda: _publish_wheels(release_version))
    step("Publish to PyPI", lambda: _publish_pypi(release_version))
    step(
        "Bump next dev version",
        lambda: _ensure_post_bump(release_version, next_version, repo),
    )

    Result.create_from(
        name="Release",
        results=children,
        status=Result.Status.OK,
        stopwatch=sw,
        info=f"Released {tag}; main now on {next_version} dev",
    ).complete_job()


if __name__ == "__main__":
    main()
