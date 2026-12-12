# Releasing Praktika

Praktika has two independent publish channels:

- **head** — every merge to `main` publishes a floating "edge" wheel. Consumers
  that track main (the controller runtime, the S3/debug proxy) install from here.
- **release** — a cut release is an explicit, manually dispatched action. It
  releases the version currently in `pyproject.toml` (tags it, writes a changelog,
  creates a GitHub Release, publishes versioned wheels to S3 plus a `<compat>/`
  minor-series alias, uploads `praktika` + `praktika-controller` to PyPI), then pushes a commit bumping
  `version` to the next dev version.

Merging does **not** cut a release, and PRs do **not** need a version bump. The
`version` in the root `pyproject.toml` is the **next, not-yet-released version**
(the one head builds are working toward). It is advanced only by the release
workflow (to the next dev version, after each release) — though a PR may bump it
to start a bigger version (e.g. a minor) early.

```
merge to main ──> publish head wheel ─────────────> packages/head/        (every merge)
dispatch Release ─> tag+changelog+GH Release ──────> packages/<ver>/ + <compat>/
                 │                              └───> PyPI (praktika + controller)  (on demand)
                 └─ then push "version → next dev" commit to main
```

## Versions

- The single source of truth is `version` in the root `pyproject.toml`. The
  `praktika-controller` version is kept in lockstep (its `bootstrap/setup.py`
  reads the same root version at build time).
- There is **no per-PR version-bump gate.** Source changes merge without touching
  `version`.
- `praktika/version.py` parses and compares versions:
  - `version_key` / `compat_version` accept a PEP 440 dev/local suffix (e.g.
    `0.1.35.dev0+gabc123`) and order by the numeric release segment, so head
    wheels and release wheels compare cleanly.
  - `bump_version(value, part)` computes the next `patch` / `minor` / `major`.

## The head channel (every merge)

On push to `main`, the **Praktika MainCI** workflow (`ci/workflows/praktika_push.py`)
runs two publish jobs:

- `ci/scripts/publish_wheel.sh` → `praktika`
- `ci/scripts/publish_controller_wheel.sh` → `praktika-controller`

Each one:

1. Stamps a dev/local version `<pyproject-version>.dev0+g<sha>` into the ephemeral
   checkout's `pyproject.toml` (never committed). The pyproject version is the
   next, not-yet-released version, so this sorts just below the eventual release
   of that version; the `+g<sha>` makes each head build uniquely identifiable.
2. Builds the wheel.
3. Uploads it twice:
   - under its **real dev-version filename**, kept immutable, so a specific head
     build stays pinnable — `packages/praktika-<pyproject-version>.dev0+g<sha>-py3-none-any.whl`
     (and the controller equivalent);
   - to the fixed, version-less floating alias
     `packages/head/praktika-0.0.0-py3-none-any.whl` (and the controller
     equivalent) that consumers tracking main install from. The `0.0.0` is a
     placeholder — pip reads the real version from the wheel metadata.

`main-test-*` branches run these jobs too (to exercise push CI off-main) but
self-gate and never overwrite the published head wheel.

### Who installs head

| Consumer | Points at | Defined in |
|---|---|---|
| Controller runtime | `packages/head/praktika_controller-0.0.0…` | `ci/infrastructure/projects.py` (`_PRAKTIKA_CONTROLLER_WHL`) |
| S3 / debug proxy | `packages/head/praktika-0.0.0…` | `projects.py` (`_PRAKTIKA_HEAD_WHL`) + `S3Proxy.Config.praktika_wheel` default |
| Baked AMI base venv | `packages/praktika-<pinned>…` (versioned, **not** head) | `projects.py` (`_PRAKTIKA_BASE_WHL`, `_PRAKTIKA_BASE_VERSION`) |

The baked AMI deliberately pins an exact released version and only moves on an AMI
rebake (see [installing-praktika.md](installing-praktika.md)).

## Cutting a release

The **Praktika Release** workflow (`ci/workflows/praktika_release.py`) is a manual
dispatch. It uses the `GH_IGNITION` engine: a thin "Run workflow" button in the
GitHub Actions UI signs the inputs and POSTs them to the gh-trigger lambda; the
real `Release` job runs on a native praktika runner (which has the AWS
instance-role credentials the S3 publish and SSM token read need).

### Inputs

| Input | Default | Meaning |
|---|---|---|
| `bump` | `patch` | How to advance `version` **after** the release — `patch` / `minor` / `major` |
| `dry_run` | unchecked (`false`) | Checkbox; tick it to print the plan and make no changes |

`dry_run` is a checkbox, **unchecked by default**, so a plain dispatch cuts the
release. Tick it to resolve the version and print the changelog/plan without
mutating anything. (A missing or malformed value — e.g. a non-UI run — fails safe
to dry-run.) The version released is **not** chosen by an input — it is whatever
`pyproject.toml` holds at main HEAD.

### What the job does (`ci/scripts/release.py`)

1. **Resolve + guard.** The release version is the current `pyproject` version at
   main HEAD. If `v<version>` is already tagged (a resume), the checkout **must**
   be that tagged commit — a mismatch hard-fails before anything is published, so
   a resumed release can't republish different code under an already-released
   version. Otherwise (not yet tagged) the version must be strictly newer than the
   latest release tag — else the job fails asking you to bump `version` first.
2. **Tag.** Create and push the annotated tag `v<version>` at main HEAD.
3. **GitHub Release.** `gh release create v<version>` with a changelog built from
   the GitHub compare API for `<previous-tag>…HEAD` — each entry is the commit
   subject **and the author's GitHub login** (falling back to the git author name
   when a commit has no linked GitHub user). The first release (no previous tag)
   falls back to `git log` subjects.
4. **Publish wheels** (`ci/scripts/release_publish_wheels.sh`). Build `praktika` +
   `praktika-controller` at the release version and upload to:
   - the versioned keys `packages/praktika-<ver>…` / `packages/praktika_controller-<ver>…` (always),
   - the minor-series `packages/<major.minor>/…-0.0.0…` aliases — **only when this
     release is the newest in its `X.Y` series**, so resuming a superseded older
     release can't roll the alias back.
5. **Publish to PyPI.** `twine upload` the `praktika` and `praktika-controller`
   wheels. Auth is a PyPI API token read from SSM (see below); the token is
   passed to twine via the environment, never the command line. `--skip-existing`
   keeps reruns idempotent.
6. **Bump next dev version.** Push a commit to `main` setting `version` to
   `bump_version(<released>, bump)` (default next patch) as `praktika[bot]`, so
   head builds advance past the release. No-op if `main` is already at/past it.

You can let `main` accumulate commits and cut a release whenever; the released
version is main's current `pyproject` version, always newer than the last release.
(The dispatch runs on the chosen branch's HEAD, so releasing an arbitrary older
commit isn't supported — release from `main`.)

### Rerun-safety

Every step checks whether it already happened: the tag and GitHub Release are
created only if absent, the PyPI upload is `--skip-existing`, and the post-release
bump is skipped if `main` has already advanced. So a re-dispatch after a mid-run
failure finishes the same release rather than double-releasing. PyPI forbids
re-uploading a version, so a re-tag keeps the originally uploaded wheel.

## Prerequisites

Before the first real (`dry_run=false`) release:

1. **SSM parameter** `praktika-pypi-token` (`Settings.SECRET_PYPI_TOKEN`, region
   `eu-north-1`) holding the PyPI API token. twine authenticates as `__token__`.
2. **Push permission** for `praktika[bot]` to push the release tag and the
   post-release version-bump commit to `main` (bypassing branch protection).
3. **Deploy** the IAM change granting SSM read on the token to **trusted runners
   only** — `_TRUSTED_RUNNER_ALLOWED_SSM_PARAMETERS` in
   `ci/infrastructure/projects.py`. Untrusted `pr-*` pools (which run fork PR
   code) are not granted it; the release runs on a trusted pool.

## packages/ S3 layout

| Key | Written by | Consumed by |
|---|---|---|
| `packages/head/praktika-0.0.0…` | every merge | controller runtime, proxy |
| `packages/head/praktika_controller-0.0.0…` | every merge | controller runtime |
| `packages/praktika-<ver>.dev0+g<sha>…` | every merge | pinning an exact head build (immutable) |
| `packages/praktika_controller-<ver>.dev0+g<sha>…` | every merge | pinning an exact head build (immutable) |
| `packages/praktika-<ver>…` | release | baked AMI pin, reproducible installs |
| `packages/praktika_controller-<ver>…` | release | images / user-data bootstrap |
| `packages/<major.minor>/…-0.0.0…` | release | minor-series floating alias |

`packages/` is kept forever (no lifecycle expiry). See [s3-layout.md](s3-layout.md).
