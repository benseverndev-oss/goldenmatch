"""The release registry gate must actually catch each drift it exists for.

Each case builds a tiny repo in a temp dir (registry, release-please config,
manifest, version files) and asserts the gate names the problem. The last case
runs the gate against the real repo files.
"""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import check_release_registry as gate  # noqa: E402

REAL_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _write(root: pathlib.Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _pyproject(name: str, version: str, deps: list[str] | None = None) -> str:
    dep_lines = "".join(f'  "{d}",\n' for d in deps or [])
    return f'[project]\nname = "{name}"\nversion = "{version}"\ndependencies = [\n{dep_lines}]\n'


def make_repo(tmp_path: pathlib.Path, *, n_filler: int = 30, mutate=None) -> pathlib.Path:
    """A consistent repo: goldenmatch (bare v tags), its native wheel, golden-suite,
    a JS package, a crate, a dispatch-only stream, plus filler components so the
    scan clears the minimum-size floor."""
    components = {
        "goldenmatch": {
            "path": "packages/python/goldenmatch",
            "tag_prefix": "v",
            "kinds": ["python"],
            "floor_dependents": ["golden-suite"],
        },
        "goldenmatch-native": {
            "path": "packages/rust/extensions/native",
            "tag_prefix": "goldenmatch-native-v",
            "kinds": ["native"],
            "floor_dependents": ["goldenmatch", "golden-suite"],
        },
        "golden-suite": {
            "path": "packages/python/golden-suite",
            "tag_prefix": "golden-suite-v",
            "kinds": ["python"],
        },
        "goldenflow-js": {
            "path": "packages/typescript/goldenflow",
            "tag_prefix": "goldenflow-js-v",
            "kinds": ["js"],
        },
        "goldenfuzz-core": {
            "path": "packages/rust/extensions/goldenfuzz-core",
            "tag_prefix": "goldenfuzz-core-v",
            "kinds": ["crate"],
        },
        "er-matcher": {"kinds": ["gguf"], "dispatch_only": True},
    }
    for i in range(n_filler):
        components[f"filler{i}"] = {
            "path": f"packages/python/filler{i}",
            "tag_prefix": f"filler{i}-v",
            "kinds": ["python"],
        }

    files = {
        "packages/python/goldenmatch/pyproject.toml": _pyproject(
            "goldenmatch", "3.23.0", ["goldenmatch-native>=0.2.3"]
        ),
        "packages/rust/extensions/native/pyproject.toml": _pyproject("goldenmatch-native", "0.2.3"),
        "packages/python/golden-suite/pyproject.toml": _pyproject(
            "golden-suite", "0.5.11", ["goldenmatch>=3.23.0", "goldenmatch-native>=0.2.3"]
        ),
        "packages/typescript/goldenflow/package.json": json.dumps(
            {"name": "goldenflow", "version": "0.20.0"}
        ),
        "packages/rust/extensions/goldenfuzz-core/Cargo.toml": '[package]\nname = "goldenfuzz-core"\nversion = "0.1.1"\n',
    }
    for i in range(n_filler):
        files[f"packages/python/filler{i}/pyproject.toml"] = _pyproject(f"filler{i}", "1.0.0")

    rtype = {"python": "python", "native": "python", "js": "node", "crate": "rust"}
    packages, manifest = {}, {}
    for name, c in components.items():
        if c.get("dispatch_only"):
            continue
        entry = {"component": name, "release-type": rtype[c["kinds"][0]]}
        if name == "goldenmatch":
            entry["include-component-in-tag"] = False
        packages[c["path"]] = entry
    versions = {
        "goldenmatch": "3.23.0",
        "goldenmatch-native": "0.2.3",
        "golden-suite": "0.5.11",
        "goldenflow-js": "0.20.0",
        "goldenfuzz-core": "0.1.1",
    }
    for name, c in components.items():
        if not c.get("dispatch_only"):
            manifest[c["path"]] = versions.get(name, "1.0.0")

    state = {
        "components": components,
        "packages": packages,
        "pending": None,
        "manifest": manifest,
        "files": files,
    }
    if mutate:
        mutate(state)

    for rel, text in state["files"].items():
        _write(tmp_path, rel, text)
    _write(
        tmp_path, ".github/release/artifacts.json", json.dumps({"components": state["components"]})
    )
    _write(
        tmp_path,
        "release-please-config.json",
        json.dumps({"include-component-in-tag": True, "packages": state["packages"]}),
    )
    if state["pending"] is not None:
        _write(tmp_path, "release-please-config.pending.json", json.dumps(state["pending"]))
    _write(tmp_path, ".release-please-manifest.json", json.dumps(state["manifest"]))
    return tmp_path


def _move_to_pending(s, *paths):
    """Move release-please packages from the live config to the pending file."""
    s["pending"] = s["pending"] or {"packages": {}}
    for path in paths:
        s["pending"]["packages"][path] = s["packages"].pop(path)


def problems_for(tmp_path, mutate=None, **kw) -> list[str]:
    problems, _ = gate.check(make_repo(tmp_path, mutate=mutate, **kw))
    return problems


def test_consistent_fixture_passes(tmp_path):
    assert problems_for(tmp_path) == []


def test_component_missing_from_release_please_config(tmp_path):
    def m(s):
        del s["packages"]["packages/typescript/goldenflow"]
        del s["manifest"]["packages/typescript/goldenflow"]

    out = problems_for(tmp_path, m)
    assert any("goldenflow-js" in p and "release-please-config" in p for p in out)


def test_config_package_missing_from_registry(tmp_path):
    def m(s):
        del s["components"]["goldenfuzz-core"]

    out = problems_for(tmp_path, m)
    assert any("goldenfuzz-core" in p and "artifacts.json" in p for p in out)


def test_dispatch_only_component_in_config(tmp_path):
    def m(s):
        s["components"]["er-matcher"]["path"] = "models/er-matcher"
        s["packages"]["models/er-matcher"] = {"component": "er-matcher", "release-type": "simple"}

    out = problems_for(tmp_path, m)
    assert any("er-matcher" in p and "dispatch_only" in p for p in out)


def test_tag_prefix_disagrees_with_release_please_tag(tmp_path):
    # release-please would tag `goldenflow-js-v0.21.0`; a registry saying
    # `goldenflow-v` would route that tag nowhere (or to the Python package).
    def m(s):
        s["components"]["goldenflow-js"]["tag_prefix"] = "goldenflow-v"

    out = problems_for(tmp_path, m)
    assert any("goldenflow-js" in p and "goldenflow-js-v" in p for p in out)


def test_bare_v_component_must_disable_component_in_tag(tmp_path):
    def m(s):
        del s["packages"]["packages/python/goldenmatch"]["include-component-in-tag"]

    out = problems_for(tmp_path, m)
    assert any("goldenmatch" in p and "include-component-in-tag" in p for p in out)


def test_ambiguous_tag_prefixes(tmp_path):
    def m(s):
        s["components"]["filler0"]["tag_prefix"] = "filler1-v"

    out = problems_for(tmp_path, m)
    assert any("filler1-v" in p for p in out)


def test_manifest_version_differs_from_version_file(tmp_path):
    def m(s):
        s["manifest"]["packages/rust/extensions/native"] = "0.2.2"

    out = problems_for(tmp_path, m)
    assert any("goldenmatch-native" in p and "0.2.2" in p and "0.2.3" in p for p in out)


def test_unknown_floor_dependent(tmp_path):
    def m(s):
        s["components"]["goldenmatch"]["floor_dependents"] = ["golden-sweet"]

    out = problems_for(tmp_path, m)
    assert any("golden-sweet" in p for p in out)


def test_native_pin_without_floor_dependent(tmp_path):
    # goldenmatch pins goldenmatch-native>=, so the native's release must open a
    # floor-bump PR on goldenmatch. Dropping that link is exactly the drift.
    def m(s):
        s["components"]["goldenmatch-native"]["floor_dependents"] = ["golden-suite"]

    out = problems_for(tmp_path, m)
    assert any(
        "goldenmatch-native" in p and "goldenmatch" in p and "floor_dependents" in p for p in out
    )


def test_missing_component_path(tmp_path):
    def m(s):
        s["components"]["goldenfuzz-core"]["path"] = "packages/rust/extensions/nope"
        s["packages"]["packages/rust/extensions/nope"] = s["packages"].pop(
            "packages/rust/extensions/goldenfuzz-core"
        )
        s["manifest"]["packages/rust/extensions/nope"] = s["manifest"].pop(
            "packages/rust/extensions/goldenfuzz-core"
        )

    out = problems_for(tmp_path, m)
    assert any("nope" in p and "does not exist" in p for p in out)


def test_scan_floor_exits_2(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, n_filler=0)
    monkeypatch.setattr(gate, "ROOT", repo)
    assert gate.main([]) == 2


def test_real_repo_passes():
    problems, n = gate.check(REAL_ROOT)
    assert n >= gate.MIN_COMPONENTS
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize("code_path", ["main"])
def test_main_exit_codes_on_real_repo(code_path, monkeypatch):
    monkeypatch.setattr(gate, "ROOT", REAL_ROOT)
    assert gate.main([]) == 0


def test_python_package_with_tooling_package_json(tmp_path):
    # infermap's Python dir carries a package.json saying 0.0.0. The Python
    # version lives in pyproject; reading package.json first was a real bug.
    def m(s):
        s["files"]["packages/python/goldenmatch/package.json"] = json.dumps(
            {"name": "tooling", "version": "0.0.0"}
        )

    assert problems_for(tmp_path, m) == []


# ---- wave 2: live vs pending release-please config ----


def test_split_between_live_and_pending_passes(tmp_path):
    def m(s):
        _move_to_pending(s, "packages/typescript/goldenflow", "packages/python/filler0")

    assert problems_for(tmp_path, m) == []


def test_package_in_both_live_and_pending(tmp_path):
    def m(s):
        s["pending"] = {
            "packages": {
                "packages/typescript/goldenflow": s["packages"]["packages/typescript/goldenflow"]
            }
        }

    out = problems_for(tmp_path, m)
    assert any("goldenflow" in p and "both" in p for p in out)


def test_pending_file_with_top_level_options(tmp_path):
    def m(s):
        _move_to_pending(s, "packages/typescript/goldenflow")
        s["pending"]["draft"] = False

    out = problems_for(tmp_path, m)
    assert any("pending" in p and "draft" in p for p in out)


def test_pending_package_still_checked_against_registry(tmp_path):
    def m(s):
        _move_to_pending(s, "packages/typescript/goldenflow")
        s["pending"]["packages"]["packages/typescript/goldenflow"]["component"] = "goldenflow-ts"

    out = problems_for(tmp_path, m)
    assert any("goldenflow-js" in p for p in out)
    assert any("goldenflow-ts" in p for p in out)


def test_live_components(tmp_path):
    root = make_repo(
        tmp_path, mutate=lambda s: _move_to_pending(s, "packages/typescript/goldenflow")
    )
    live = gate.live_components(root)
    assert "goldenmatch" in live and "goldenflow-js" not in live


def test_real_repo_live_set():
    """Wave 5: every component release-please versions is live. Only the
    dispatch-only ones (goldenmatch-pg's cut, er-matcher's gguf) stay out."""
    live = gate.live_components(REAL_ROOT)
    reg = json.loads((REAL_ROOT / ".github/release/artifacts.json").read_text(encoding="utf-8"))
    want = {n for n, c in reg["components"].items() if not c.get("dispatch_only")}
    assert live == want
    assert {"goldenmatch-spark", "goldenflow-duckdb"} <= live
    assert {"goldenmatch-pg", "er-matcher"}.isdisjoint(live)


UV_LOCK = """version = 1

[[package]]
name = "goldenmatch"
version = "3.23.0"
source = { editable = "packages/python/goldenmatch" }

[[package]]
name = "goldenmatch-native"
version = "0.2.3"
source = { directory = "packages/rust/extensions/native" }
"""
UV_LOCK_EXTRA = {
    "type": "toml",
    "path": "/uv.lock",
    "jsonpath": "$.package[?(@.name.value=='goldenmatch')].version",
}


def test_live_uv_workspace_member_must_update_uv_lock(tmp_path):
    """A release PR bumps the version; uv.lock records it, so `uv lock --check` reds the PR."""

    def m(s):
        s["files"]["uv.lock"] = UV_LOCK

    out = problems_for(tmp_path, m)
    assert any("goldenmatch" in p and "uv.lock" in p for p in out)

    def fixed(s):
        m(s)
        s["packages"]["packages/python/goldenmatch"]["extra-files"] = [UV_LOCK_EXTRA]

    assert problems_for(tmp_path / "fixed", fixed) == []


def test_pending_uv_workspace_member_is_not_required_yet(tmp_path):
    def m(s):
        s["files"]["uv.lock"] = UV_LOCK
        _move_to_pending(s, "packages/python/goldenmatch")

    assert not any("uv.lock" in p for p in problems_for(tmp_path, m))


def test_toml_filter_must_compare_the_tagged_value(tmp_path):
    """release-please wraps toml scalars, so @.name=='x' matches nothing and the file is skipped."""
    bare = {**UV_LOCK_EXTRA, "jsonpath": "$.package[?(@.name=='goldenmatch')].version"}

    def m(s):
        s["files"]["uv.lock"] = UV_LOCK
        s["packages"]["packages/python/goldenmatch"]["extra-files"] = [bare]

    out = problems_for(tmp_path, m)
    assert any("@.name.value" in p for p in out)

    def pending(s):
        m(s)
        _move_to_pending(s, "packages/python/goldenmatch")

    assert any("@.name.value" in p for p in problems_for(tmp_path / "pending", pending))


def test_js_workspace_dep_requires_build_deps(tmp_path):
    def m(s):
        s["files"]["packages/typescript/goldenflow/package.json"] = json.dumps(
            {"name": "goldenflow", "version": "0.20.0",
             "devDependencies": {"goldenmatch-wasm-runtime": "workspace:^"}}
        )
    probs = problems_for(tmp_path, m)
    assert any("goldenflow-js" in p and "build_deps" in p and "goldenmatch-wasm-runtime" in p
               for p in probs), probs


def test_js_workspace_dep_with_build_deps_passes(tmp_path):
    def m(s):
        s["files"]["packages/typescript/goldenflow/package.json"] = json.dumps(
            {"name": "goldenflow", "version": "0.20.0",
             "dependencies": {"goldencheck-types": "workspace:^"}}
        )
        s["components"]["goldenflow-js"]["build"] = {"build_deps": True}
    assert problems_for(tmp_path, m) == []
