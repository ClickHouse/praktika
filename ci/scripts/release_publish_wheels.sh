#!/bin/bash
# Build the praktika + praktika_controller wheels at the release version and
# publish them to the RELEASE channel: the versioned S3 keys plus the fixed
# packages/<major.minor>/ minor-series alias. Called by ci/scripts/release.py
# after the version bump has landed on the working tree.
#
# This is the release counterpart of publish_wheel.sh / publish_controller_wheel.sh,
# which publish the floating packages/head/ alias on every merge. See
# docs/proposals/releases.md.
set -euo pipefail

S3_BUCKET="s3://praktika-artifacts-eu-north-1"

# The working tree already carries the release version (release.py edited
# pyproject.toml); cross-check it against NEW_VERSION when provided so a stale
# tree can't publish the wrong version.
VERSION="$(python3 -c 'from praktika.version import current_praktika_version; print(current_praktika_version())')"
if [ -n "${NEW_VERSION:-}" ] && [ "${NEW_VERSION}" != "${VERSION}" ]; then
  echo "ERROR: working-tree version ${VERSION} != requested ${NEW_VERSION}" >&2
  exit 1
fi
COMPAT_VERSION="$(VERSION="${VERSION}" python3 -c 'import os; from praktika.version import compat_version; print(compat_version(os.environ["VERSION"]))')"
echo "Releasing praktika ${VERSION} (compat ${COMPAT_VERSION})"

# --- praktika wheel ---------------------------------------------------------
python3 -m build --wheel --outdir dist/
PRAKTIKA_WHL="dist/praktika-${VERSION}-py3-none-any.whl"
test -f "${PRAKTIKA_WHL}"
aws s3 cp "${PRAKTIKA_WHL}" "${S3_BUCKET}/packages/praktika-${VERSION}-py3-none-any.whl"

# --- praktika_controller wheel (version kept in lockstep) -------------------
python3 -m build --wheel --outdir bootstrap/dist/ ./bootstrap
CONTROLLER_WHL="bootstrap/dist/praktika_controller-${VERSION}-py3-none-any.whl"
test -f "${CONTROLLER_WHL}"
aws s3 cp "${CONTROLLER_WHL}" "${S3_BUCKET}/packages/praktika_controller-${VERSION}-py3-none-any.whl"

# Fixed, version-less minor-series alias ("latest X.Y release"; pip reads the
# real version from wheel metadata, the 0.0.0 in the key is a placeholder).
# release.py sets UPDATE_COMPAT=0 when resuming an older release, so a rerun of a
# superseded version never rolls the alias back. Versioned keys above always run.
if [ "${UPDATE_COMPAT:-1}" = "1" ]; then
  aws s3 cp "${PRAKTIKA_WHL}" "${S3_BUCKET}/packages/${COMPAT_VERSION}/praktika-0.0.0-py3-none-any.whl"
  aws s3 cp "${CONTROLLER_WHL}" "${S3_BUCKET}/packages/${COMPAT_VERSION}/praktika_controller-0.0.0-py3-none-any.whl"
else
  echo "UPDATE_COMPAT=0: keeping packages/${COMPAT_VERSION}/ at a newer release (resumed older release ${VERSION})"
fi
