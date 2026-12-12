import re
from pathlib import Path

import pytest

from praktika.version import (
    bump_version,
    compat_version,
    current_praktika_version,
    release_version,
    version_key,
)


def test_current_praktika_version_reads_project_version():
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    match = re.search(
        r'(?m)^\[project\](?:\n(?!\[).*)*\nversion\s*=\s*["\']([^"\']+)["\']',
        pyproject.read_text(encoding="utf-8"),
    )

    assert match
    assert current_praktika_version() == match.group(1)


def test_version_key_compares_numeric_components():
    assert version_key("0.1.10") > version_key("0.1.2")


def test_version_key_ignores_dev_and_local_suffix():
    # A floating head wheel is stamped "<next>.dev0+g<sha>"; it must order by its
    # numeric release segment, not raise.
    assert version_key("0.1.34.dev0+gabc123") == version_key("0.1.34")
    assert version_key("0.1.34.dev0+gabc123") > version_key("0.1.33")


def test_version_key_rejects_non_numeric_release():
    with pytest.raises(ValueError, match="unsupported version format"):
        version_key("0.1.x")


def test_compat_version_handles_dev_build():
    assert compat_version("0.1.34.dev0+gabc123") == "0.1"


def test_bump_version_increments_each_part():
    assert bump_version("0.1.33", "patch") == "0.1.34"
    assert bump_version("0.1.33", "minor") == "0.2.0"
    assert bump_version("0.1.33", "major") == "1.0.0"


def test_bump_version_drops_dev_suffix():
    assert bump_version("0.1.34.dev0+gabc123", "patch") == "0.1.35"


def test_bump_version_rejects_unknown_part():
    with pytest.raises(ValueError, match="unknown bump part"):
        bump_version("0.1.33", "build")


def test_release_version_strips_dev_suffix():
    assert release_version("0.1.34.dev0+gabc123") == "0.1.34"
    assert release_version("0.1.33") == "0.1.33"


def test_compat_version_uses_major_minor_branch():
    assert compat_version("0.1.10") == "0.1"


def test_compat_version_rejects_too_short_versions():
    with pytest.raises(ValueError, match="unsupported compat version format"):
        compat_version("1")
