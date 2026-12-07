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

from check_release_registry import REGISTRY, version_of  # noqa: E402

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
BUILT_KINDS = ("python", "native", "js", "crate")
MODES = ("release", "dry-run", "republish")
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


def _empty(mode: str) -> dict:
    p: dict = {k: [] for k in ALL_KINDS}
    p["mode"] = mode
    p["unbuilt"] = []
    return p


def _add(p: dict, name: str, comp: dict, version: str, tag: str) -> None:
    for kind, e in _entries(name, comp, version, tag):
        p[kind].append(e)
        if kind not in BUILT_KINDS:
            p["unbuilt"].append(f"{name}:{kind}")


def from_release_please(outputs: dict, registry: dict) -> dict:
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
        _add(p, name, comp, version, tag)
    return p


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


def from_dispatch(component: str, mode: str, registry: dict, root: pathlib.Path) -> dict:
    if component not in registry:
        raise PlanError(f"unknown component {component!r}; see {REGISTRY}")
    comp = registry[component]
    if comp.get("dispatch_only"):
        version, tag = "", ""
    else:
        version = version_of(root / comp["path"], comp["kinds"][0]) or ""
        if not version:
            raise PlanError(f"{component}: no version file under {comp['path']}")
        tag = comp["tag_prefix"] + version
    p = _empty(mode)
    _add(p, component, comp, version, tag)
    return p


def from_tag(tag: str, mode: str, registry: dict) -> dict:
    name, version = resolve_tag(tag, registry)
    p = _empty(mode)
    _add(p, name, registry[name], version, tag)
    return p


def github_output(p: dict) -> list[str]:
    lines = [f"mode={p['mode']}", f"unbuilt={json.dumps(p['unbuilt'])}"]
    for k in ALL_KINDS:
        lines.append(f"{k}={json.dumps(p[k], separators=(',', ':'))}")
        lines.append(f"has_{k}={'true' if p[k] else 'false'}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--release-please-outputs", help="toJSON(steps.<rp>.outputs)")
    src.add_argument("--component")
    src.add_argument("--tag")
    ap.add_argument("--mode", choices=MODES, default="dry-run")
    args = ap.parse_args(argv)

    registry = json.loads((ROOT / REGISTRY).read_text(encoding="utf-8"))["components"]
    try:
        if args.release_please_outputs is not None:
            p = from_release_please(json.loads(args.release_please_outputs or "{}"), registry)
        elif args.component:
            p = from_dispatch(args.component, args.mode, registry, ROOT)
        else:
            p = from_tag(args.tag, args.mode, registry)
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
            f"::error::no builder yet for {', '.join(p['unbuilt'])} (lands in wave 5); refusing a "
            f"plan that would go green having built nothing",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
