#!/bin/bash
# Build the praktika_controller wheel and publish it to the floating "head" S3
# alias that consumers tracking main install from. Driven by the "Publish
# controller wheel" job in ci/workflows/praktika_push.py on push to main.
#
# This is the EDGE channel: every merge to main overwrites packages/head/. The
# versioned keys and the packages/<compat>/ minor-series alias are owned by the
# release workflow, NOT by merges. See docs/releases.md.
#
# The controller version is kept in lockstep with praktika (single source of
# truth: `version` in the root pyproject.toml), and bootstrap/setup.py reads
# that same root version at build time — so stamping the root pyproject below
# flows into the controller wheel too.
set -euo pipefail

S3_BUCKET="s3://praktika-artifacts-eu-north-1"

# Publish only from main. main-test-* pushes run this job too (to exercise push
# CI off-main) but must never overwrite the published head controller wheel.
BRANCH="$(python3 -c 'from praktika.info import Info; print(Info().git_branch or "")')"
if [ "${BRANCH}" != "main" ]; then
  echo "Skip publish: branch '${BRANCH}' is not main."
  exit 0
fi

# Stamp the same dev/local head version as publish_wheel.sh (see that script).
HEAD_VERSION="$(python3 - <<'PY'
from praktika.info import Info
from praktika.version import current_praktika_version

sha = (Info().sha or "")[:12]
ver = current_praktika_version()
print(f"{ver}.dev0+g{sha}" if sha else f"{ver}.dev0")
PY
)"
echo "Head controller wheel version: ${HEAD_VERSION}"

sed -i.bak "s/^version = .*/version = \"${HEAD_VERSION}\"/" pyproject.toml
rm -f pyproject.toml.bak

python3 -m build --wheel --outdir bootstrap/dist/ ./bootstrap

WHEEL="$(ls bootstrap/dist/praktika_controller-*-py3-none-any.whl)"
WHEEL_NAME="$(basename "${WHEEL}")"
echo "Built wheel: ${WHEEL}"

# Immutable, as-built copy under its real dev-version filename, so a specific
# head build stays pinnable (e.g. packages/praktika_controller-0.1.35.dev0+g<sha>-...whl).
aws s3 cp "${WHEEL}" "${S3_BUCKET}/packages/${WHEEL_NAME}"

# Floating head alias. pip reads the real version from the wheel's dist-info
# metadata; the 0.0.0 in the key is a fixed, version-less placeholder.
aws s3 cp "${WHEEL}" \
  "${S3_BUCKET}/packages/head/praktika_controller-0.0.0-py3-none-any.whl"
