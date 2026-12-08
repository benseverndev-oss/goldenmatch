"""release_floor_bump: raise a member's `>=` floor in a dependent's pyproject."""

from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import release_floor_bump as fb  # noqa: E402

GOLDENMATCH = """[project]
name = "goldenmatch"
version = "3.23.0"
dependencies = [
    "goldenmatch-native>=0.2.3; sys_platform == 'darwin' or (sys_platform == 'linux')",
]

[project.optional-dependencies]
native = [
    "goldenmatch-native>=0.2.3",
]
"""

SUITE = """[project]
name = "golden-suite"
dependencies = [
    "goldenmatch[polars,datafusion]>=3.23.0",  # >=3.23: DataFusion pair view
    "goldenmatch-native>=0.2.3",       # >=0.2.3 scores surnames
    "goldencheck>=3.5.0,<4",
]
"""


def test_bumps_every_pin_keeping_markers():
    out, n = fb.bump(GOLDENMATCH, "goldenmatch-native", "0.2.4")
    assert n == 2
    assert "\"goldenmatch-native>=0.2.4; sys_platform == 'darwin'" in out
    assert '"goldenmatch-native>=0.2.4",' in out
    assert 'version = "3.23.0"' in out


def test_keeps_extras_and_comments():
    out, n = fb.bump(SUITE, "goldenmatch", "3.24.0")
    assert n == 1
    assert '"goldenmatch[polars,datafusion]>=3.24.0",  # >=3.23: DataFusion pair view' in out


def test_member_name_never_matches_a_longer_name():
    out, n = fb.bump(SUITE, "goldenmatch", "3.24.0")
    assert '"goldenmatch-native>=0.2.3"' in out


def test_upper_bound_is_kept():
    out, n = fb.bump(SUITE, "goldencheck", "3.6.0")
    assert n == 1 and '"goldencheck>=3.6.0,<4"' in out


def test_floor_at_or_above_the_version_is_left_alone():
    assert fb.bump(SUITE, "goldenmatch", "3.23.0") == (SUITE, 0)
    assert fb.bump(SUITE, "goldenmatch", "3.22.9") == (SUITE, 0)


def test_version_compare_is_numeric():
    assert fb.newer("3.10.0", "3.9.0")
    assert not fb.newer("3.9.0", "3.10.0")


def test_cli_writes_file_and_keeps_crlf(tmp_path):
    f = tmp_path / "pyproject.toml"
    f.write_bytes(SUITE.replace("\n", "\r\n").encode())
    assert fb.main(["--member", "goldenmatch", "--version", "3.24.0", "--pyproject", str(f)]) == 0
    raw = f.read_bytes().decode()
    assert "goldenmatch[polars,datafusion]>=3.24.0" in raw and "\r\n" in raw
    assert "\n" not in raw.replace("\r\n", "")
