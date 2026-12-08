"""release_plan: release-please outputs / a dispatch -> per-kind build matrices."""

from __future__ import annotations

import fnmatch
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
    # A kind with no builder must say so, so the workflow fails instead of going
    # green having built nothing. (`container` images are pushed after finalize,
    # from the component's `images`, never as a build kind.)
    p = plan.from_release_please(rp_outputs(**{"packages/x/two": "1.0.0"}), REG)
    assert p["unbuilt"] == ["two-kind:container"]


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
    p = plan.from_release_please(
        rp_outputs(
            **{
                "packages/rust/extensions/native": "0.2.4",
                "packages/typescript/goldenflow": "0.21.0",
                "packages/python/goldencheck": "3.7.0",
            }
        ),
        REG,
    )
    assert p["native"][0]["mac_x86_64"] is True and p["native"][0]["linux_openssl"] is False
    assert p["js"][0]["build_deps"] is True and p["js"][0]["build_wasm"] is True
    assert p["python"][0]["web_frontend"] is False


def test_registry_build_flag_overrides_default():
    reg = dict(REG)
    reg["goldenmatch-native"] = {
        **REG["goldenmatch-native"],
        "build": {"manifest": "m/Cargo.toml", "mac_x86_64": False},
    }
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


# ---- wave 2: what publish, finalize and post-release consume ----

REG_W2 = {
    **REG,
    "goldenmatch": {**REG["goldenmatch"], "mcp": True, "floor_dependents": ["golden-suite"]},
    "golden-suite": {
        "path": "packages/python/golden-suite",
        "tag_prefix": "golden-suite-v",
        "kinds": ["python"],
    },
}
LIVE = {"goldenmatch", "golden-suite", "goldenmatch-native"}


def test_components_output_carries_what_publish_needs():
    p = plan.from_release_please(
        rp_outputs(
            **{"packages/python/goldenmatch": "3.24.0", "packages/rust/extensions/native": "0.2.4"}
        ),
        REG_W2,
        live=LIVE,
    )
    by = {c["component"]: c for c in p["components"]}
    gm, nat = by["goldenmatch"], by["goldenmatch-native"]
    assert gm == {
        "component": "goldenmatch",
        "path": "packages/python/goldenmatch",
        "version": "3.24.0",
        "tag": "v3.24.0",
        "registry": "pypi",
        "artifact_pattern": "dist-goldenmatch",
        "mcp": True,
        "floor_dependents": ["golden-suite"],
        "latest": True,
        "images": [],
        "expected_assets": 0,
    }
    assert nat["artifact_pattern"] == "dist-goldenmatch-native-{linux,windows,macos,sdist}*"
    assert nat["latest"] is False and nat["mcp"] is False
    assert "has_components=true" in plan.github_output(p)


def test_release_of_a_component_not_cut_over_is_refused():
    out = rp_outputs(**{"packages/python/goldencheck": "3.7.0"})
    with pytest.raises(plan.PlanError, match="goldencheck.*old workflow"):
        plan.from_release_please(out, REG, live=LIVE)


def test_republish_of_a_component_not_cut_over_is_refused():
    with pytest.raises(plan.PlanError, match="goldencheck.*old workflow"):
        plan.from_tag("goldencheck-v3.6.0", "republish", REG, live=LIVE)
    p = plan.from_tag("v3.23.0", "republish", REG_W2, live=LIVE)
    assert p["mode"] == "republish" and p["components"][0]["tag"] == "v3.23.0"


def test_dry_run_is_allowed_for_any_component(tmp_path):
    d = tmp_path / "packages/python/goldencheck"
    d.mkdir(parents=True)
    (d / "pyproject.toml").write_text('[project]\nname="goldencheck"\nversion="3.6.0"\n')
    assert plan.from_dispatch("goldencheck", "dry-run", REG, tmp_path, live=LIVE)["python"]


def test_release_of_a_kind_with_no_publisher_is_refused():
    out = rp_outputs(**{"packages/x/two": "1.0.0"})
    with pytest.raises(plan.PlanError, match="no publisher"):
        plan.from_release_please(out, REG, live=LIVE | {"two-kind"})


def test_mcp_sync_plan(tmp_path):
    d = tmp_path / "packages/python/goldenmatch"
    d.mkdir(parents=True)
    (d / "pyproject.toml").write_text('[project]\nname="goldenmatch"\nversion="3.23.0"\n')
    p = plan.mcp_sync("all", REG_W2, tmp_path, live=LIVE)
    assert p["mode"] == "mcp-sync"
    assert [(c["component"], c["version"], c["mcp"]) for c in p["components"]] == [
        ("goldenmatch", "3.23.0", True)
    ]
    with pytest.raises(plan.PlanError, match="goldencheck"):
        plan.mcp_sync("goldencheck", REG_W2, tmp_path, live=LIVE)


def _artifact_names(name: str, comp: dict) -> list[str]:
    """Names the builders upload for a component (see _build-*.yml)."""
    out = []
    for kind in comp.get("kinds", []):
        if kind == "native":
            out += [
                f"dist-{name}-{s}"
                for s in ("linux-x86_64", "windows-x64", "macos-aarch64", "sdist")
            ]
        else:
            out.append(f"dist-{name}")
    return out


def _matches(name: str, pattern: str) -> bool:
    """fnmatch plus the one minimatch brace set artifact_pattern uses."""
    if "{" not in pattern:
        return fnmatch.fnmatchcase(name, pattern)
    head, rest = pattern.split("{", 1)
    alts, tail = rest.split("}", 1)
    return any(fnmatch.fnmatchcase(name, head + a + tail) for a in alts.split(","))


def test_real_registry_artifact_patterns_never_cross_components():
    """`dist-goldenmatch*` would also pull goldenmatch-native's wheels."""
    reg = json.loads((plan.ROOT / ".github/release/artifacts.json").read_text(encoding="utf-8"))
    comps = {n: c for n, c in reg["components"].items() if not c.get("dispatch_only")}
    for a, ca in comps.items():
        pat = plan.artifact_pattern(a, ca)
        assert all(_matches(n, pat) for n in _artifact_names(a, ca)), a
        for b, cb in comps.items():
            if b != a:
                hits = [n for n in _artifact_names(b, cb) if _matches(n, pat)]
                assert not hits, f"{a}'s pattern {pat} matches {b}'s artifacts {hits}"


def test_per_job_lists():
    reg = {
        **REG_W2,
        "golden-suite": {**REG_W2["golden-suite"]},
        "goldenmatch-native": {
            **REG["goldenmatch-native"],
            "floor_dependents": ["goldenmatch", "golden-suite"],
        },
    }
    p = plan.from_release_please(
        rp_outputs(
            **{"packages/python/goldenmatch": "3.24.0", "packages/rust/extensions/native": "0.2.4"}
        ),
        reg,
        live=LIVE,
    )
    assert [c["component"] for c in p["pypi"]] == ["goldenmatch", "goldenmatch-native"]
    assert [c["component"] for c in p["mcp"]] == ["goldenmatch"]
    assert p["floors"] == [
        {
            "member": "goldenmatch",
            "version": "3.24.0",
            "dependent": "golden-suite",
            "dependent_path": "packages/python/golden-suite",
        },
        {
            "member": "goldenmatch-native",
            "version": "0.2.4",
            "dependent": "goldenmatch",
            "dependent_path": "packages/python/goldenmatch",
        },
        {
            "member": "goldenmatch-native",
            "version": "0.2.4",
            "dependent": "golden-suite",
            "dependent_path": "packages/python/golden-suite",
        },
    ]
    lines = plan.github_output(p)
    assert "has_pypi=true" in lines and "has_mcp=true" in lines and "has_floors=true" in lines


# ---- wave 2: the publish side of release.yml ----


def test_every_job_has_a_timeout_and_none_is_disabled():
    for name, job in _release_jobs().items():
        assert job.get("if") is not False, f"{name} is still `if: false`"
        if "uses" not in job:  # reusable-workflow callers can't set one
            assert "timeout-minutes" in job, name


def test_jobs_holding_a_registry_identity_never_run_on_a_dry_run():
    jobs = _release_jobs()
    for name in ("publish-pypi", "publish-crates", "publish-npm"):
        cond = str(jobs[name]["if"])
        assert "mode == 'release'" in cond and "mode == 'republish'" in cond, name
        assert "dry-run" not in cond, name
    # finalize publishes releases: never on a dry run, and never past a failed
    # build or publish (all of which it needs).
    fin = str(jobs["finalize"]["if"])
    assert "dry-run" not in fin and "mode == 'release'" in fin and "mode == 'cut'" in fin
    assert "!contains(needs.*.result, 'failure')" in fin
    assert {"publish-pypi", "publish-crates", "publish-npm"} <= set(jobs["finalize"]["needs"])
    for name in ("cut", "gguf"):
        cond = str(jobs[name]["if"])
        assert "mode == 'cut'" in cond or "mode == 'gguf'" in cond, name
    assert "needs.finalize.result == 'success'" in str(jobs["floor-bump"]["if"])
    floor = str(jobs["floor-bump"]["if"])
    # A republish finishes a release whose finalize failed, so it bumps floors too.
    assert "mode == 'release'" in floor and "mode == 'republish'" in floor
    assert "dry-run" not in floor


def test_publish_refuses_after_any_failed_build():
    for name in ("publish-pypi", "publish-crates", "publish-npm", "finalize"):
        cond = str(_release_jobs()[name]["if"])
        assert "!contains(needs.*.result, 'failure')" in cond, name
        assert "!contains(needs.*.result, 'cancelled')" in cond, name


def test_crates_publish_uses_the_crates_environment_and_oidc_by_default():
    job = _release_jobs()["publish-crates"]
    assert job["environment"] == "crates"
    assert job["permissions"]["id-token"] == "write"
    auth = next(s for s in job["steps"] if "crates-io-auth-action" in s.get("uses", ""))
    # OIDC unless the crate is listed in the fallback variable.
    assert "RELEASE_TOKEN_FALLBACK" in auth["if"]
    pub = next(s for s in job["steps"] if s.get("name") == "cargo publish")
    assert pub["env"]["CARGO_REGISTRY_TOKEN"].startswith("${{ steps.auth.outputs.token ||")


def test_npm_publish_uses_the_npm_environment_and_oidc_by_default():
    job = _release_jobs()["publish-npm"]
    assert job["environment"] == "npm"
    assert job["permissions"]["id-token"] == "write"
    install = next(s for s in job["steps"] if "npm install -g npm@" in s.get("run", ""))
    major, minor, _ = install["run"].split("npm@")[1].split(".")
    assert (int(major), int(minor)) >= (11, 5), "trusted publishing needs npm >= 11.5.1"
    pub = next(s for s in job["steps"] if s.get("name") == "npm publish")
    token = pub["env"]["NODE_AUTH_TOKEN"]
    assert "RELEASE_TOKEN_FALLBACK" in token and token.rstrip().endswith("|| '' }}"), token


def test_npm_publish_passes_the_tarball_as_a_local_path():
    # npm reads a bare "dist/x.tgz" as a GitHub user/repo shorthand and tries to
    # clone it over SSH; every wave-4 npm publish failed that way.
    job = _release_jobs()["publish-npm"]
    tgz = next(s for s in job["steps"] if s.get("id") == "tgz")
    assert 'echo "file=./${files[0]}"' in tgz["run"]


def test_a_js_release_publishes_to_npm():
    out = rp_outputs(**{"packages/typescript/goldenflow": "0.21.0"})
    p = plan.from_release_please(out, REG, live={"goldenflow-js"})
    assert [c["component"] for c in p["npm"]] == ["goldenflow-js"]
    assert [c["component"] for c in p["published"]] == ["goldenflow-js"]
    assert p["js"][0]["build_wasm"] is True
    assert "has_npm=true" in plan.github_output(p)


def test_finalize_covers_every_published_component():
    job = _release_jobs()["finalize"]
    assert "needs.plan.outputs.published" in str(job["strategy"]["matrix"]["include"])
    assert {"publish-pypi", "publish-crates", "publish-npm"} <= set(job["needs"])


def test_a_crate_release_publishes_to_crates_io():
    reg = {
        **REG,
        "goldenfuzz-core": {
            "path": "packages/rust/extensions/goldenfuzz-core",
            "tag_prefix": "goldenfuzz-core-v",
            "kinds": ["crate"],
        },
    }
    out = {
        "releases_created": "true",
        "paths_released": json.dumps(
            ["packages/python/goldenmatch", "packages/rust/extensions/goldenfuzz-core"]
        ),
        "packages/python/goldenmatch--version": "3.24.0",
        "packages/python/goldenmatch--tag_name": "v3.24.0",
        "packages/rust/extensions/goldenfuzz-core--version": "0.1.2",
        "packages/rust/extensions/goldenfuzz-core--tag_name": "goldenfuzz-core-v0.1.2",
    }
    p = plan.from_release_please(out, reg, live={"goldenmatch", "goldenfuzz-core"})
    assert [c["component"] for c in p["crates"]] == ["goldenfuzz-core"]
    assert [c["component"] for c in p["pypi"]] == ["goldenmatch"]
    assert [c["component"] for c in p["published"]] == ["goldenmatch", "goldenfuzz-core"]
    assert p["crate"][0]["path"] == "packages/rust/extensions/goldenfuzz-core"
    assert "has_crates=true" in plan.github_output(p)


def test_plan_exposes_every_list_a_job_iterates():
    jobs = _release_jobs()
    outputs = jobs["plan"]["outputs"]
    for name, job in jobs.items():
        matrix = str(job.get("strategy", {}).get("matrix", {}).get("include", ""))
        if "needs.plan.outputs." in matrix:
            key = matrix.split("needs.plan.outputs.")[1].split(")")[0]
            assert key in outputs, f"{name} iterates plan output {key!r}, which plan doesn't expose"


def test_pypi_publish_uses_the_pypi_environment_and_no_static_password():
    job = _release_jobs()["publish-pypi"]
    assert job["environment"] == "pypi"
    step = next(s for s in job["steps"] if "gh-action-pypi-publish" in s.get("uses", ""))
    pw = step["with"]["password"]
    assert "RELEASE_TOKEN_FALLBACK" in pw and pw.rstrip().endswith("|| '' }}"), pw


# ---- wave 5: GitHub-Release-only streams, cut, containers ----

PG = {
    "goldenmatch-pg": {
        "path": "packages/rust/extensions/postgres",
        "tag_prefix": "goldenmatch-pg-v",
        "kinds": ["pg"],
        "dispatch_only": True,
        "images": ["goldenmatch-extensions"],
        "build": {"expected_assets": 3},
    }
}


def _pg_repo(tmp_path, version="0.21.0"):
    d = tmp_path / "packages/rust/extensions/postgres"
    d.mkdir(parents=True)
    (d / "Cargo.toml").write_text(
        "\n".join(["[package]", 'name="goldenmatch_pg"', f'version="{version}"', ""])
    )
    return tmp_path


def test_cut_releases_a_dispatch_only_component_at_its_declared_version(tmp_path):
    p = plan.from_dispatch("goldenmatch-pg", "cut", {**REG, **PG}, _pg_repo(tmp_path), live=LIVE)
    assert p["mode"] == "cut"
    (c,) = p["published"]
    assert (c["component"], c["registry"], c["tag"]) == (
        "goldenmatch-pg",
        "github",
        "goldenmatch-pg-v0.21.0",
    )
    assert c["expected_assets"] == 3
    assert p["pg"][0]["version"] == "0.21.0" and not p["unbuilt"]
    assert p["containers"] == [
        {
            "component": "goldenmatch-pg",
            "image": "goldenmatch-extensions",
            "version": "0.21.0",
            "tag": "goldenmatch-pg-v0.21.0",
        }
    ]


def test_cut_is_refused_for_a_release_please_component(tmp_path):
    d = tmp_path / "packages/python/goldenmatch"
    d.mkdir(parents=True)
    (d / "pyproject.toml").write_text(
        "\n".join(["[project]", 'name="goldenmatch"', 'version="3.24.0"', ""])
    )
    with pytest.raises(plan.PlanError, match="cut is only for"):
        plan.from_dispatch("goldenmatch", "cut", REG, tmp_path, live=LIVE)


def test_a_dispatch_only_component_can_be_republished():
    p = plan.from_tag("goldenmatch-pg-v0.21.0", "republish", {**REG, **PG}, live=LIVE)
    assert [c["component"] for c in p["published"]] == ["goldenmatch-pg"]


def test_github_assets_streams_publish_to_the_release_only():
    reg = {
        **REG,
        "goldenmatch-spark": {
            "path": "packages/jvm/goldenmatch-spark",
            "tag_prefix": "goldenmatch-spark-v",
            "kinds": ["spark-jar"],
        },
    }
    out = {
        "releases_created": "true",
        "paths_released": json.dumps(["packages/jvm/goldenmatch-spark"]),
        "packages/jvm/goldenmatch-spark--version": "0.3.0",
        "packages/jvm/goldenmatch-spark--tag_name": "goldenmatch-spark-v0.3.0",
    }
    p = plan.from_release_please(out, reg, live={"goldenmatch-spark"})
    assert [c["registry"] for c in p["published"]] == ["github"]
    assert not p["pypi"] and not p["npm"] and not p["crates"]
    assert "has_spark-jar=true" in plan.github_output(p)


def test_finalize_waits_for_every_builder_and_cut():
    needs = set(_release_jobs()["finalize"]["needs"])
    assert {"build-pg", "build-spark-jar", "build-duckdb-ext", "cut"} <= needs


def test_no_job_deletes_or_hand_creates_a_published_release():
    text = (plan.ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "--cleanup-tag" not in text and "gh release delete" not in text
