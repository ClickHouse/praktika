#!/bin/bash
# Build the praktika wheel and publish it to the floating "head" S3 alias that
# consumers tracking main (controller runtime, S3/debug proxy) install from.
# Driven by the "Publish wheel" job in ci/workflows/praktika_push.py on push to
# main.
#
# This is the EDGE channel: every merge to main overwrites packages/head/. The
# versioned keys and the packages/<compat>/ minor-series alias are owned by the
# release workflow (ci/workflows/praktika_release.py), NOT by merges — a merge no
# longer cuts a release. See docs/releases.md.
set -euo pipefail

S3_BUCKET="s3://praktika-artifacts-eu-north-1"

# Publish only from main. main-test-* pushes run this job too (to exercise push
# CI off-main) but must never overwrite the published head wheel.
BRANCH="$(python3 -c 'from praktika.info import Info; print(Info().git_branch or "")')"
if [ "${BRANCH}" != "main" ]; then
  echo "Skip publish: branch '${BRANCH}' is not main."
  exit 0
fi

# Stamp a PEP 440 dev/local version on the head wheel so two different head
# builds never share a bare release version: "<toml-version>.dev0+g<sha>". The
# toml version is the next, not-yet-released version, so this sorts just below
# the eventual release of that version and uniquely identifies the build. The CI
# checkout is an ephemeral snapshot, so mutating pyproject.toml in place is safe
# and is NOT committed.
HEAD_VERSION="$(python3 - <<'PY'
from praktika.info import Info
from praktika.version import current_praktika_version

sha = (Info().sha or "")[:12]
ver = current_praktika_version()
print(f"{ver}.dev0+g{sha}" if sha else f"{ver}.dev0")
PY
)"
echo "Head wheel version: ${HEAD_VERSION}"

# Rewrite only the [project] version line (column-0 `version = `; the ruff
# `target-version` / mypy `python_version` lines are not anchored like this).
sed -i.bak "s/^version = .*/version = \"${HEAD_VERSION}\"/" pyproject.toml
rm -f pyproject.toml.bak

python3 -m build --wheel --outdir dist/

# The wheel filename carries the stamped dev version, so glob rather than predict
# it. Exactly one praktika wheel is produced into the fresh dist/.
WHEEL="$(ls dist/praktika-*-py3-none-any.whl)"
WHEEL_NAME="$(basename "${WHEEL}")"
echo "Built wheel: ${WHEEL}"

# Immutable, as-built copy under its real dev-version filename, so a specific
# head build stays pinnable (e.g. packages/praktika-0.1.35.dev0+g<sha>-...whl).
aws s3 cp "${WHEEL}" "${S3_BUCKET}/packages/${WHEEL_NAME}"

# Floating head alias every consumer tracking main installs from. pip reads the
# real version from the wheel's dist-info metadata; the 0.0.0 in the key is a
# fixed, version-less placeholder.
aws s3 cp "${WHEEL}" \
  "${S3_BUCKET}/packages/head/praktika-0.0.0-py3-none-any.whl"
