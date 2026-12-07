"""release_audit: per-component version file vs newest tag (and, opt-in, registry)."""

from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import release_audit as audit  # noqa: E402


def test_newest_tag_picks_highest_semver_not_lexical():
    tags = ["goldenflow-v2.10.0", "goldenflow-v2.9.0", "goldenflow-v2.2.0"]
    assert audit.newest_tag("goldenflow-v", tags, ["goldenflow-v"]) == "2.10.0"


def test_newest_tag_ignores_tags_owned_by_a_longer_prefix():
    # goldencheck-types-v0.3.0 is not a goldencheck release.
    tags = ["goldencheck-v3.6.0", "goldencheck-types-v9.9.9"]
    prefixes = ["goldencheck-v", "goldencheck-types-v"]
    assert audit.newest_tag("goldencheck-v", tags, prefixes) == "3.6.0"


def test_bare_v_prefix_ignores_every_component_tag():
    tags = ["v3.23.0", "v1", "goldenmatch-native-v0.2.3", "golden-suite-v0.5.11"]
    prefixes = ["v", "goldenmatch-native-v", "golden-suite-v"]
    # `v1` is not semver (a floating major tag), so it never wins.
    assert audit.newest_tag("v", tags, prefixes) == "3.23.0"


def test_no_matching_tag_is_none():
    assert (
        audit.newest_tag("goldenprofile-native-v", ["v1.0.0"], ["v", "goldenprofile-native-v"])
        is None
    )


def test_rows_on_real_registry_cover_every_versioned_component():
    rows = audit.rows(audit.ROOT, tags=[])
    names = {r["component"] for r in rows}
    assert "goldenmatch" in names and "goldenflow-js" in names
    assert "er-matcher" not in names  # dispatch-only: no version file
    assert all(r["version"] for r in rows), [r for r in rows if not r["version"]]


def test_registry_lookup_targets():
    reg = {
        "goldenmatch": {"kinds": ["python"]},
        "goldenmatch-native": {"kinds": ["native"]},
        "goldenflow-js": {"kinds": ["js"], "path": "packages/typescript/goldenflow"},
        "goldenfuzz-core": {"kinds": ["crate"]},
        "goldenmatch-pg": {"kinds": ["pg"]},
    }
    assert audit.registry_target("goldenmatch", reg["goldenmatch"], npm_name=None) == (
        "pypi",
        "goldenmatch",
    )
    assert audit.registry_target("goldenmatch-native", reg["goldenmatch-native"], None) == (
        "pypi",
        "goldenmatch-native",
    )
    assert audit.registry_target("goldenflow-js", reg["goldenflow-js"], "goldenflow") == (
        "npm",
        "goldenflow",
    )
    assert audit.registry_target("goldenfuzz-core", reg["goldenfuzz-core"], None) == (
        "crates",
        "goldenfuzz-core",
    )
    assert audit.registry_target("goldenmatch-pg", reg["goldenmatch-pg"], None) is None
