# Praktika Releases — proposal

**Codename:** Praktika Release Channels — decouple *continuous* main builds from
*tagged* releases. Main keeps publishing a floating "head" build to S3 on every
merge; a cut release is an explicit, manually dispatched action that bumps the
version, tags, writes a changelog, cuts a GitHub Release, and publishes to PyPI.

> TL;DR: stop bumping `version` in every PR. Merge freely. When we actually want
> to ship, run one dispatch workflow that does the versioning + publishing in one
> place.

---

## 1. Why — the problem with the current scheme

Today releasing is coupled to *every merge*:

- **`check_version_bump.py`** (a required job in `praktika_pr_advanced`) *fails
  any PR* that touches `praktika/` or `bootstrap/src/` without bumping `version`
  in the root `pyproject.toml`. Every feature PR carries a version bump.
- **`praktika_push.py` → `publish_wheel.sh` / `publish_controller_wheel.sh`**
  run on push to `main` and publish the wheels to S3 under both a versioned key
  and the floating `packages/latest/` + `packages/<compat>/` aliases. So *every
  merge is effectively a release* to the pools.

Pain points:

1. **Version-bump churn and conflicts.** Two PRs both bump `0.1.33 → 0.1.34`;
   whichever merges second must rebase and re-bump. The bump is noise in review
   and a frequent merge-conflict source.
2. **No meaning to a version number.** `0.1.34` is "whatever happened to merge",
   not a deliberate release. There is no changelog, no GitHub Release, no tag —
   nothing a downstream consumer can pin to or read.
3. **No PyPI presence.** Praktika is installed only from private S3 keys. There
   is no `pip install praktika` for external consumers or for pinning a known
   version in an unrelated repo.
4. **Every merge ships to prod.** The floating `latest` alias moves on every
   merge, so a half-finished change on `main` is immediately what every
   newly-launched runner/orchestrator installs. There is no "stable" vs "edge".

---

## 2. Proposed scheme

Two distinct channels, each with its own trigger and its own S3/PyPI targets:

```mermaid
flowchart TD
    subgraph HEAD["Continuous — every merge to main"]
      M[Merge PR to main] --> P[Praktika MainCI]
      P --> H[Build wheels, stamp dev version]
      H --> S3H["S3 packages/head/*.whl<br/>(floating 'edge' alias)"]
    end
    subgraph REL["Release — manual dispatch, on demand"]
      D[workflow_dispatch:<br/>bump = patch/minor/major] --> V[Compute + write new version]
      V --> C[Generate changelog]
      C --> T[Tag + push]
      T --> G[Create GitHub Release]
      T --> B[Build wheels at tagged version]
      B --> PY[Publish to PyPI]
      B --> S3V["S3 packages/<version>/*.whl<br/>+ move 'latest'/'compat' aliases"]
    end
```

### 2.1 Change A — drop the mandatory per-PR version bump

Remove `check_version_bump.py` from the required PR jobs (or convert it to an
*advisory, non-blocking* check). PRs merge without touching `version`. The
`version` in `pyproject.toml` now means **"the last released version"**, and only
the release workflow edits it.

### 2.2 Change B — main publishes a floating *head* build (keep, but rename the channel)

`praktika_push.py` keeps building and uploading on every merge, but to a channel
that is explicitly *edge*, not *the release*:

- Upload to `s3://…/packages/head/praktika-0.0.0-py3-none-any.whl` (floating).
- **Stop** moving `packages/latest/` and `packages/<compat>/` on merge — those
  aliases now belong to the release workflow and track the last *cut* release.

This gives us a clean split: pools/images that want bleeding edge point at
`head/`; everything that wants a known-good release points at `latest/` (unchanged
between releases).

### 2.3 Change C — a release is one dispatched workflow

A new `workflow_dispatch` workflow (`praktika_release`) is the *only* thing that
produces a version number, a tag, a changelog, a GitHub Release, and a PyPI
upload. See §4.

---

## 3. The one hard design question: version identity of head builds

If we stop bumping on every merge, then **every head build between releases
carries the same `version`** (e.g. `0.1.33`). Two genuinely different wheels both
claim `0.1.33`. For a floating S3 alias installed by URL with
`--force-reinstall` that mostly works, but it is a real correctness hazard:

- `pip show praktika` on a running host no longer tells you *which* build it is.
- Runtime version logging (`runner.py` prints `current_praktika_version()`) and
  any compat gate (`compat_version`) can't distinguish head builds.

**Recommendation: stamp head builds with a PEP 440 dev/local version** derived
from the last released version + commit, e.g.:

```
0.1.34.dev0+g<short-sha>     # next patch, dev build, this commit
```

- `0.1.34` = last released `0.1.33` with patch+1 (the *next* release-to-be).
- `.dev0` sorts **below** the real `0.1.34` release, so a host on head never
  looks "newer" than the release it precedes.
- `+g<sha>` local segment makes every head build uniquely identifiable.

This is a build-time computation in `publish_wheel.sh` (read base version from
`pyproject.toml`, append `.dev0+g$(git rev-parse --short HEAD)`); the committed
`version` string stays untouched. `version.py` already parses a plain `version =`
line, so `version_key` / `compat_version` need to tolerate the `.devN+local`
suffix — a small, well-scoped change (strip at the first non-numeric segment).

> Alternative considered: leave head builds at the bare last-released version.
> Simpler, zero code change, but gives up build identity and lets a head host
> report the same version as a real release. Recommended only if we decide head
> builds are strictly ephemeral and never diagnosed by version.

---

## 4. The release dispatch workflow

`ci/workflows/praktika_release.py`, `event=Workflow.Event.DISPATCH`, with one
input:

```python
inputs=[
    Workflow.Config.InputConfig(
        name="bump",
        is_required=False,
        default_value="patch",      # patch | minor | major | explicit X.Y.Z
        description="Release bump type or explicit version",
    ),
]
```

Jobs (each a small script under `ci/scripts/`, reusing existing `praktika.gh` /
`praktika.git` helpers that are already present — `Git.push_tag`,
`GH.get_pr_url_by_branch`, release-PR reuse are already in the tree):

| Job | Does | Reuses |
|---|---|---|
| **Compute version** | read current `version`, apply `bump`, assert strictly greater, assert tag not already present | `version_key`, `Git.tag_exists` |
| **Open version-bump PR** | write new `version` to `pyproject.toml`, open/reuse `bump_version_<v>` PR, merge via queue | `GH.get_pr_url_by_branch`, `Git.enqueue_pull_request` |
| **Changelog** | generate changelog from merged PRs since last tag; attach to the release | `Git.get_commit_sha`, `merge_pr_number` |
| **Tag + GitHub Release** | annotated tag at the merged bump commit; `gh release create` with changelog body | `Git.push_tag` |
| **Publish to PyPI** | `python -m build`; `twine upload` (or `gh`-less OIDC Trusted Publishing) | new |
| **Publish to S3 (release)** | upload versioned wheels; **move** `latest/` + `<compat>/` aliases to this version | existing `publish_wheel.sh` logic, minus the per-merge trigger |

Idempotency / rerun-safety is already a solved problem in this repo: the
`get_pr_url_by_branch` / `get_pr_state_by_branch` helpers and their docstrings
describe exactly the "never recreate a release PR / tag once present" invariant
for `bump_version_<version>` branches. The release workflow should lean on those
rather than reinvent them.

### 4.1 PyPI authentication (the one new security surface)

Two options:

1. **PyPI Trusted Publishing (OIDC)** — preferred. No long-lived secret; PyPI
   mints a short-lived token from the GitHub Actions OIDC claim, scoped to this
   repo + this workflow. Requires the publish job to run on **GitHub-hosted
   Actions** (the OIDC token comes from the GHA runtime), which the dispatch
   workflow already is.
2. **API token in a secret** — a `PYPI_API_TOKEN` project secret consumed by
   `twine`. Simpler to stand up, but a long-lived credential to rotate.

Per repo convention (visible allow-list over hidden deny; reuse existing
settings), wire the publish target name through `ci/infrastructure/projects.py`
rather than hardcoding, and prefer OIDC so there is no secret to scope.

---

## 5. What changes in the repo

- `ci/workflows/praktika_pr_advanced.py` — remove the `check_version_bump` job
  (or mark advisory). `ci/scripts/check_version_bump.py` deleted or kept as a
  manual helper.
- `ci/workflows/praktika_push.py` — `Publish wheel` / `Publish controller wheel`
  target the `head/` channel only; stop moving `latest/`+`<compat>/`.
- `ci/scripts/publish_wheel.sh` / `publish_controller_wheel.sh` — stamp the
  dev/local version (§3); drop the `latest`/`compat` alias copies (move those to
  the release script).
- `praktika/version.py` — `version_key` / `compat_version` tolerate a
  `.devN+local` suffix.
- **New:** `ci/workflows/praktika_release.py` + `ci/scripts/release_*.py` (§4).
- Consumers that install from `packages/latest/` keep working unchanged — the
  alias now moves on release instead of on merge, which is the desired behavior.

---

## 6. Risks & open questions

1. **`latest` semantics change for existing pools.** Today `latest` = head of
   main; after this it = last cut release. Any pool/AMI that *relied* on
   per-merge `latest` to pick up fixes immediately must be repointed at `head/`.
   This is the one behavioral change that touches live infra — needs an audit of
   who reads `packages/latest/` before flipping.
2. **Release cadence discipline.** Fixes merged to main no longer reach `latest`
   until someone cuts a release. That's the point, but it means a fix is not
   "shipped" until a release — we need a norm for how often we cut (e.g. on
   demand + a weekly floor), or a one-click "release patch" habit.
3. **Controller/praktika lockstep.** The controller version is kept in lockstep
   with praktika (single root `version`). The release workflow must publish both
   wheels at the same tagged version in one run — already how the two publish
   scripts behave, just moved under the release trigger.
4. **First PyPI publish is irreversible per version.** PyPI does not allow
   re-uploading a version. The compute-version job must assert the tag/version
   does not already exist *before* building, and the publish job must be the last
   step so a failure earlier doesn't burn a version number.

---

## 7. Recommendation

The scheme is sound and is the conventional "edge channel + tagged releases"
split. Two things make or break it:

- **Version identity for head builds (§3)** — stamp `.devN+gsha`; don't let two
  different builds share a bare version.
- **The `latest` alias audit (§6.1)** — know who installs from `latest/` before
  changing what it points at.

Everything else (changelog, tag, GH Release, PyPI) is additive and reuses release
plumbing already sitting in `gh.py` / `git.py`. Recommend proceeding, landing it
in two steps: first split the channels (head vs latest) and drop the bump gate;
then add the release dispatch workflow + PyPI once the channel split is verified
on live pools.
