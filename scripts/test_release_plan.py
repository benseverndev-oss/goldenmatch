"""release_plan: release-please outputs / a dispatch -> per-kind build matrices."""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import release_plan as plan  # noqa: E402

REG = {
    "goldenmatch": {"path": "packages/python/goldenmatch", "tag_prefix": "v", "kinds": ["python"]},
    "goldencheck": {
        "path": "packages/python/goldencheck",
        "tag_prefix": "goldencheck-v",
        "kinds": ["python"],
    },
    "goldencheck-types": {
        "path": "packages/python/goldencheck-types",
        "tag_prefix": "goldencheck-types-v",
        "kinds": ["python"],
    },
    "goldenmatch-native": {
        "path": "packages/rust/extensions/native",
        "tag_prefix": "goldenmatch-native-v",
        "kinds": ["native"],
        "build": {"manifest": "packages/rust/extensions/native/Cargo.toml"},
    },
    "goldenflow-js": {
        "path": "packages/typescript/goldenflow",
        "tag_prefix": "goldenflow-js-v",
        "kinds": ["js"],
        "build": {"build_deps": True, "build_wasm": True},
    },
    "two-kind": {
        "path": "packages/x/two",
        "tag_prefix": "two-kind-v",
        "kinds": ["python", "container"],
    },
    "goldenmatch-pg": {
        "path": "packages/rust/extensions/postgres",
        "tag_prefix": "goldenmatch-pg-v",
        "kinds": ["pg"],
    },
    "er-matcher": {"kinds": ["gguf"], "dispatch_only": True},
}


def rp_outputs(**released: str) -> dict:
    """Fake release-please-action outputs for path -> version."""
    out = {"releases_created": "true", "paths_released": json.dumps(list(released))}
    for path, version in released.items():
        comp = next(n for n, c in REG.items() if c.get("path") == path)
        out[f"{path}--version"] = version
        out[f"{path}--tag_name"] = REG[comp]["tag_prefix"] + version
    return out


def test_two_released_components_give_two_entries_in_their_kinds():
    p = plan.from_release_please(
        rp_outputs(
            **{
                "packages/python/goldencheck": "3.7.0",
                "packages/rust/extensions/native": "0.2.4",
            }
        ),
        REG,
    )
    assert [e["component"] for e in p["python"]] == ["goldencheck"]
    assert [e["component"] for e in p["native"]] == ["goldenmatch-native"]
    nat = p["native"][0]
    assert nat["tag"] == "goldenmatch-native-v0.2.4" and nat["version"] == "0.2.4"
    assert nat["manifest"] == "packages/rust/extensions/native/Cargo.toml"


def test_two_kind_component_gives_an_entry_per_kind():
    p = plan.from_release_please(rp_outputs(**{"packages/x/two": "1.0.0"}), REG)
    assert [e["component"] for e in p["python"]] == ["two-kind"]
    assert [e["component"] for e in p["container"]] == ["two-kind"]


def test_unknown_released_path_is_a_hard_failure():
    out = {
        "releases_created": "true",
        "paths_released": '["packages/nope"]',
        "packages/nope--version": "1.0.0",
        "packages/nope--tag_name": "nope-v1.0.0",
    }
    with pytest.raises(plan.PlanError, match="packages/nope"):
        plan.from_release_please(out, REG)


def test_tag_disagreeing_with_registry_prefix_is_a_hard_failure():
    out = rp_outputs(**{"packages/python/goldencheck": "3.7.0"})
    out["packages/python/goldencheck--tag_name"] = "goldencheck-3.7.0"
    with pytest.raises(plan.PlanError, match="goldencheck"):
        plan.from_release_please(out, REG)


def test_nothing_released_is_an_empty_plan():
    p = plan.from_release_please({"releases_created": "false", "paths_released": "[]"}, REG)
    assert all(v == [] for k, v in p.items() if k in plan.ALL_KINDS)


@pytest.mark.parametrize(
    ("tag", "component", "version"),
    [
        ("goldencheck-types-v0.3.0", "goldencheck-types", "0.3.0"),
        ("goldencheck-v3.6.0", "goldencheck", "3.6.0"),
        ("v3.23.0", "goldenmatch", "3.23.0"),
        ("goldenmatch-native-v0.2.3", "goldenmatch-native", "0.2.3"),
    ],
)
def test_resolve_tag_uses_longest_prefix(tag, component, version):
    assert plan.resolve_tag(tag, REG) == (component, version)


@pytest.mark.parametrize("tag", ["nope-v1.0.0", "v1", "goldencheck-vnext"])
def test_resolve_tag_rejects_unknown_or_non_semver(tag):
    with pytest.raises(plan.PlanError):
        plan.resolve_tag(tag, REG)


def test_dispatch_dry_run_uses_the_version_file(tmp_path):
    d = tmp_path / "packages/python/goldencheck"
    d.mkdir(parents=True)
    (d / "pyproject.toml").write_text('[project]\nname="goldencheck"\nversion="3.6.0"\n')
    p = plan.from_dispatch("goldencheck", "dry-run", REG, tmp_path)
    assert p["python"][0]["version"] == "3.6.0"
    assert p["python"][0]["tag"] == "goldencheck-v3.6.0"
    assert p["mode"] == "dry-run"


def test_dispatch_rejects_unknown_component(tmp_path):
    with pytest.raises(plan.PlanError, match="nope"):
        plan.from_dispatch("nope", "dry-run", REG, tmp_path)


def test_unbuilt_kinds_are_reported_not_dropped():
    # pg has no builder until wave 5: a plan containing it must say so, so the
    # workflow fails instead of going green having built nothing.
    p = plan.from_release_please(rp_outputs(**{"packages/rust/extensions/postgres": "0.6.0"}), REG)
    assert p["unbuilt"] == ["goldenmatch-pg:pg"]


def test_github_output_lines():
    p = plan.from_release_please(rp_outputs(**{"packages/python/goldencheck": "3.7.0"}), REG)
    lines = plan.github_output(p)
    assert "has_python=true" in lines and "has_native=false" in lines
    py = next(l for l in lines if l.startswith("python="))
    assert json.loads(py.split("=", 1)[1])[0]["component"] == "goldencheck"


def test_real_registry_every_built_kind_is_known():
    reg = json.loads((plan.ROOT / ".github/release/artifacts.json").read_text(encoding="utf-8"))
    for name, c in reg["components"].items():
        for k in c["kinds"]:
            assert k in plan.ALL_KINDS, f"{name}: unknown kind {k}"


def test_every_entry_carries_explicit_build_flags():
    # GitHub expressions coerce null and false alike: an absent mac_x86_64 must
    # arrive as True, not be left for YAML to default (it would read as false).
    p = plan.from_release_please(rp_outputs(**{
        "packages/rust/extensions/native": "0.2.4",
        "packages/typescript/goldenflow": "0.21.0",
        "packages/python/goldencheck": "3.7.0",
    }), REG)
    assert p["native"][0]["mac_x86_64"] is True and p["native"][0]["linux_openssl"] is False
    assert p["js"][0]["build_deps"] is True and p["js"][0]["build_wasm"] is True
    assert p["python"][0]["web_frontend"] is False


def test_registry_build_flag_overrides_default():
    reg = dict(REG)
    reg["goldenmatch-native"] = {**REG["goldenmatch-native"],
                                 "build": {"manifest": "m/Cargo.toml", "mac_x86_64": False}}
    p = plan.from_release_please(rp_outputs(**{"packages/rust/extensions/native": "0.2.4"}), reg)
    assert p["native"][0]["mac_x86_64"] is False


# ---- release.yml wiring -----------------------------------------------------

_STATUS_FNS = ("always()", "!cancelled()", "success()", "failure()", "cancelled()")


def _release_jobs() -> dict:
    import yaml

    wf = pathlib.Path(__file__).resolve().parent.parent / ".github/workflows/release.yml"
    return yaml.safe_load(wf.read_text(encoding="utf-8"))["jobs"]


def _needs(job: dict) -> list[str]:
    n = job.get("needs", [])
    return [n] if isinstance(n, str) else list(n)


def test_jobs_below_a_skippable_job_state_their_own_status_check():
    # A job `if:` with no status function gets an implicit success(), which is
    # false when ANY ancestor was skipped. release-please is skipped on every
    # dispatch, so build jobs gated only on plan outputs were silently skipped
    # and dry runs went green having built nothing (2026-12-07).
    jobs = _release_jobs()

    def ancestors(name: str) -> set[str]:
        out: set[str] = set()
        for n in _needs(jobs[name]):
            out |= {n} | ancestors(n)
        return out

    bad = []
    for name, job in jobs.items():
        if job.get("if") is False or str(job.get("if", "")).strip() == "${{ false }}":
            continue  # disabled until its wave
        cond = str(job.get("if", ""))
        skippable_above = [a for a in ancestors(name) if "if" in jobs[a]]
        if skippable_above and not any(f in cond for f in _STATUS_FNS):
            bad.append(f"{name} (skippable above it: {', '.join(sorted(skippable_above))})")
    assert not bad, "add `!cancelled() && needs.<job>.result == 'success'` to: " + "; ".join(bad)


def test_build_jobs_require_a_successful_plan():
    for name, job in _release_jobs().items():
        if name.startswith("build-"):
            assert "needs.plan.result == 'success'" in str(job["if"]), name
