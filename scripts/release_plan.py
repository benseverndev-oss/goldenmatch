#!/usr/bin/env python3
"""Turn a release (release-please outputs) or a manual dispatch into build matrices.

release.yml calls this in its `plan` job. A reusable workflow's `uses:` must be
static, so there's one build job per kind, and this emits one matrix per kind
(`python`, `native`, `js`, `crate`, ...) plus `has_<kind>` flags.

    # after release-please ran (outputs JSON in RP_OUTPUTS):
    python scripts/release_plan.py --release-please-outputs "$RP_OUTPUTS"
    # manual dispatch:
    python scripts/release_plan.py --component goldenmatch-native --mode dry-run
    python scripts/release_plan.py --tag goldenmatch-native-v0.2.3 --mode republish
    # re-sync MCP Registry + Smithery listings at their current versions:
    python scripts/release_plan.py --mcp-sync all

Besides the build matrices it emits `components`: one entry per component with
what publish, finalize and post-release need (tag, registry, the exact artifact
pattern to download, mcp, floor_dependents, latest).

A release or republish is refused for a component that isn't cut over yet (not
in the live release-please-config.json): its old workflow still publishes it,
and two publishers for one component is the thing the waves exist to prevent.

A kind with no builder yet lands in `unbuilt`, and the script exits 1, so a
release can't go green having built nothing.

Spec: docs/superpowers/specs/2026-12-07-release-pipeline-rebuild-design.md
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))

from check_release_registry import REGISTRY, live_components, version_of  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
ALL_KINDS = (
    "python",
    "native",
    "js",
    "crate",
    "container",
    "pg",
    "spark-jar",
    "duckdb-ext",
    "gguf",
)
# Kinds with a reusable builder in .github/workflows/_build-<kind>.yml today.
BUILT_KINDS = ("python", "native", "js", "crate", "pg", "spark-jar", "duckdb-ext")
# `cut` tags and releases a dispatch-only component (goldenmatch-pg, whose version
# is chosen by the PR that writes its SQL, so release-please can't propose it).
MODES = ("release", "dry-run", "republish", "mcp-sync", "cut")
# Registry each first kind publishes to from release.yml. `github` means the
# GitHub Release is the only destination: finalize attests and attaches the assets.
PUBLISHERS = {
    "python": "pypi",
    "native": "pypi",
    "crate": "crates",
    "js": "npm",
    "pg": "github",
    "spark-jar": "github",
    "duckdb-ext": "github",
}
# _build-native.yml uploads dist-<c>-linux-<target>, -windows-x64, -macos-<target>, -sdist.
NATIVE_ARTIFACT_SUFFIXES = ("linux", "windows", "macos", "sdist")
# Every build flag a builder takes, with its default, so each matrix entry carries
# an explicit value. GitHub expressions coerce null and false alike, so leaving a
# key out and writing `matrix.flag != false` in YAML would read absent as false.
BUILD_DEFAULTS = {
    "python": {"web_frontend": False},
    "native": {"mac_x86_64": True, "linux_openssl": False},
    "js": {"build_deps": False, "build_wasm": False},
}
_SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")


class PlanError(Exception):
    pass


def _entries(name: str, comp: dict, version: str, tag: str) -> list[tuple[str, dict]]:
    out = []
    for kind in comp["kinds"]:
        e = {
            "component": name,
            "kind": kind,
            "path": comp.get("path", ""),
            "version": version,
            "tag": tag,
        }
        e.update(BUILD_DEFAULTS.get(kind, {}))
        e.update(comp.get("build", {}))
        out.append((kind, e))
    return out


def artifact_pattern(name: str, comp: dict) -> str:
    """The download-artifact pattern for exactly this component's dists.

    A prefix glob would cross components: `dist-goldenmatch*` also matches
    `dist-goldenmatch-native-linux-x86_64`, and `dist-goldenfuzz-*` matches the
    crate's `dist-goldenfuzz-core`. Python builders upload one artifact named
    `dist-<c>`; native builders upload `dist-<c>-<platform>`, so the native
    pattern names the platforms. download-artifact matches with minimatch,
    which expands the brace set.
    """
    if "native" in comp.get("kinds", []):
        return f"dist-{name}-{{{','.join(NATIVE_ARTIFACT_SUFFIXES)}}}*"
    return f"dist-{name}"


def _component(name: str, comp: dict, version: str, tag: str) -> dict:
    return {
        "component": name,
        "path": comp.get("path", ""),
        "version": version,
        "tag": tag,
        "registry": PUBLISHERS.get(comp["kinds"][0], ""),
        "artifact_pattern": artifact_pattern(name, comp),
        "mcp": bool(comp.get("mcp")),
        "floor_dependents": list(comp.get("floor_dependents", [])),
        "latest": comp.get("tag_prefix") == "v",
        "images": list(comp.get("images", [])),
        "expected_assets": int(comp.get("build", {}).get("expected_assets", 0)),
    }


def _guard_publishable(name: str, comp: dict, live: set[str] | None) -> None:
    if live is None:
        return
    # A dispatch-only component with a path (goldenmatch-pg) is never in the
    # release-please config: `cut` is how it releases.
    if name not in live and not (comp.get("dispatch_only") and comp.get("path")):
        raise PlanError(
            f"{name} is not cut over to release.yml (not in release-please-config.json); "
            f"its old workflow still publishes it"
        )
    missing = [k for k in comp["kinds"] if k not in PUBLISHERS]
    if missing:
        raise PlanError(f"{name}: release.yml has no publisher yet for kind(s) {missing}")


def _empty(mode: str) -> dict:
    p: dict = {k: [] for k in ALL_KINDS}
    p["mode"] = mode
    p["unbuilt"] = []
    p["components"] = []
    return p


def _add(p: dict, name: str, comp: dict, version: str, tag: str) -> None:
    for kind, e in _entries(name, comp, version, tag):
        p[kind].append(e)
        if kind not in BUILT_KINDS:
            p["unbuilt"].append(f"{name}:{kind}")
    p["components"].append(_component(name, comp, version, tag))


def _finish(p: dict, registry: dict) -> dict:
    p.update(job_lists(p, registry))
    return p


def from_release_please(outputs: dict, registry: dict, live: set[str] | None = None) -> dict:
    p = _empty("release")
    by_path = {c["path"]: n for n, c in registry.items() if c.get("path")}
    for path in json.loads(outputs.get("paths_released") or "[]"):
        name = by_path.get(path)
        if name is None:
            raise PlanError(
                f"release-please released {path}, which no component in {REGISTRY} owns"
            )
        version = outputs.get(f"{path}--version", "")
        tag = outputs.get(f"{path}--tag_name", "")
        comp = registry[name]
        if tag != comp["tag_prefix"] + version or not _SEMVER.match(version):
            raise PlanError(
                f"{name}: release-please tagged {tag!r} for version {version!r}, but the "
                f"registry expects {comp['tag_prefix']}{version}"
            )
        _guard_publishable(name, comp, live)
        _add(p, name, comp, version, tag)
    return _finish(p, registry)


def resolve_tag(tag: str, registry: dict) -> tuple[str, str]:
    """(component, version) for a tag, by the longest registered prefix it starts with."""
    owners = [
        (c["tag_prefix"], n)
        for n, c in registry.items()
        if c.get("tag_prefix") and tag.startswith(c["tag_prefix"])
    ]
    if not owners:
        raise PlanError(f"no component owns tag {tag!r}")
    prefix, name = max(owners, key=lambda o: len(o[0]))
    version = tag[len(prefix) :]
    if not _SEMVER.match(version):
        raise PlanError(f"tag {tag!r} -> {name} but {version!r} is not a semver version")
    return name, version


def from_dispatch(
    component: str, mode: str, registry: dict, root: pathlib.Path, live: set[str] | None = None
) -> dict:
    if component not in registry:
        raise PlanError(f"unknown component {component!r}; see {REGISTRY}")
    comp = registry[component]
    if mode == "cut" and not (comp.get("dispatch_only") and comp.get("path")):
        raise PlanError(
            f"{component}: cut is only for components released by dispatch; "
            f"this one releases by merging its release-please PR"
        )
    if comp.get("dispatch_only") and not comp.get("path"):
        version, tag = "", ""
    else:
        version = version_of(root / comp["path"], comp["kinds"][0]) or ""
        if not version:
            raise PlanError(f"{component}: no version file under {comp['path']}")
        tag = comp["tag_prefix"] + version
    if mode != "dry-run":
        _guard_publishable(component, comp, live)
    p = _empty(mode)
    _add(p, component, comp, version, tag)
    return _finish(p, registry)


def from_tag(tag: str, mode: str, registry: dict, live: set[str] | None = None) -> dict:
    name, version = resolve_tag(tag, registry)
    if mode != "dry-run":
        _guard_publishable(name, registry[name], live)
    p = _empty(mode)
    _add(p, name, registry[name], version, tag)
    return _finish(p, registry)


def mcp_sync(target: str, registry: dict, root: pathlib.Path, live: set[str] | None = None) -> dict:
    """Re-sync MCP listings at each component's current version. No builds."""
    eligible = sorted(
        n for n, c in registry.items() if c.get("mcp") and (live is None or n in live)
    )
    if target == "all":
        names = eligible
    elif target in eligible:
        names = [target]
    else:
        raise PlanError(
            f"{target}: not an MCP component cut over to release.yml "
            f"; choose from {eligible} or 'all'"
        )
    p = _empty("mcp-sync")
    for name in names:
        comp = registry[name]
        version = version_of(root / comp["path"], comp["kinds"][0]) or ""
        if not version:
            raise PlanError(f"{name}: no version file under {comp['path']}")
        p["components"].append(_component(name, comp, version, comp["tag_prefix"] + version))
    return _finish(p, registry)


def job_lists(p: dict, registry: dict) -> dict:
    """What each downstream job iterates over: publish, MCP sync, floor bumps."""
    comps = p["components"]
    return {
        "pypi": [c for c in comps if c["registry"] == "pypi"],
        "crates": [c for c in comps if c["registry"] == "crates"],
        "npm": [c for c in comps if c["registry"] == "npm"],
        # finalize attaches assets and publishes the draft for every published component.
        "published": [c for c in comps if c["registry"] in ("pypi", "crates", "npm", "github")],
        "containers": [
            {"component": c["component"], "image": img, "version": c["version"], "tag": c["tag"]}
            for c in comps
            for img in c["images"]
        ],
        "mcp": [c for c in comps if c["mcp"]],
        "floors": [
            {
                "member": c["component"],
                "version": c["version"],
                "dependent": dep,
                "dependent_path": registry[dep]["path"],
            }
            for c in comps
            for dep in c["floor_dependents"]
        ],
    }


def github_output(p: dict) -> list[str]:
    lines = [f"mode={p['mode']}", f"unbuilt={json.dumps(p['unbuilt'])}"]
    for k in ALL_KINDS:
        lines.append(f"{k}={json.dumps(p[k], separators=(',', ':'))}")
        lines.append(f"has_{k}={'true' if p[k] else 'false'}")
    for key in ("components", "pypi", "crates", "npm", "published", "containers", "mcp", "floors"):
        lines.append(f"{key}={json.dumps(p[key], separators=(',', ':'))}")
        lines.append(f"has_{key}={'true' if p[key] else 'false'}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--release-please-outputs", help="toJSON(steps.<rp>.outputs)")
    src.add_argument("--component")
    src.add_argument("--tag")
    src.add_argument("--mcp-sync", metavar="COMPONENT_OR_ALL")
    ap.add_argument("--mode", choices=MODES, default="dry-run")
    args = ap.parse_args(argv)

    registry = json.loads((ROOT / REGISTRY).read_text(encoding="utf-8"))["components"]
    live = live_components(ROOT)
    try:
        if args.release_please_outputs is not None:
            p = from_release_please(
                json.loads(args.release_please_outputs or "{}"), registry, live=live
            )
        elif args.mcp_sync:
            p = mcp_sync(args.mcp_sync, registry, ROOT, live=live)
        elif args.component:
            p = from_dispatch(args.component, args.mode, registry, ROOT, live=live)
        else:
            p = from_tag(args.tag, args.mode, registry, live=live)
    except PlanError as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1

    lines = github_output(p)
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    print(json.dumps(p, indent=2))
    if p["unbuilt"]:
        print(
            f"::error::no builder for {', '.join(p['unbuilt'])}; refusing a "
            f"plan that would go green having built nothing",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
