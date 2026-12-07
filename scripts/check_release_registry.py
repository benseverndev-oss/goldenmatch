#!/usr/bin/env python3
"""The release registry and release-please's config must describe the same world.

WHY THIS EXISTS
---------------
Releases are driven by two files that know different things:
`.github/release/artifacts.json` says what each component builds and where it
publishes; `release-please-config.json` + `.release-please-manifest.json` say how
it is versioned and tagged. `release.yml` routes a tag back to a component by
the registry's `tag_prefix`, so if the registry and the tag release-please
actually creates disagree, a release builds the wrong thing or nothing at all.

The old machinery's version of this bug was 36 hand-maintained copies of tag
prefixes across nine near-identical native workflows. This gate makes the
equivalent drift a red check instead.

WHAT IT ASSERTS
---------------
1. Every non-dispatch registry component is a release-please package at the same
   path with the same component name, and vice versa. `dispatch_only`
   components (versions not derived from commits) must NOT be in the config.
2. Each registry `tag_prefix` equals the tag release-please will create
   (`<component>-v`, or bare `v` when `include-component-in-tag` is false), and
   no prefix is a prefix of another (the router could mis-resolve a tag).
3. Each component's path exists, and its manifest version equals its version
   file (pyproject, package.json, Cargo.toml or version.txt).
4. Every `floor_dependents` entry names a known component, and every Python
   package that pins `<x>-native>=` is listed in `<x>-native`'s
   `floor_dependents`, so a native release always bumps its host's floor.

It does NOT compare against git tags: a 2026-12-07 audit found 23 published
versions with no tag (manual-dispatch releases never tagged).

Exit 0 clean, 1 on any problem, 2 if the scan itself looks broken.
Run from the repo root:  python scripts/check_release_registry.py
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent
REGISTRY = ".github/release/artifacts.json"
CONFIG = "release-please-config.json"
MANIFEST = ".release-please-manifest.json"

# The scan must find at least this many components, or it is broken, not clean.
MIN_COMPONENTS = 30

_PIN = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*(?:\[[^\]]*\])?\s*>=")


def _load_json(root: pathlib.Path, rel: str) -> dict:
    return json.loads((root / rel).read_text(encoding="utf-8"))


# Which file holds the version, per release kind. Python packages can carry a
# tooling package.json (infermap's says 0.0.0), so "first file found" is wrong.
VERSION_FILES = {
    "python": ("pyproject.toml",),
    "native": ("pyproject.toml", "Cargo.toml"),  # pyproject may be dynamic -> Cargo
    "js": ("package.json",),
    "crate": ("Cargo.toml",),
    "pg": ("Cargo.toml",),
    "duckdb-ext": ("Cargo.toml",),
    "spark-jar": ("version.txt",),
}


def _read_version(file: pathlib.Path) -> str | None:
    text = file.read_text(encoding="utf-8")
    if file.name == "version.txt":
        return text.strip() or None
    if file.name == "package.json":
        v = json.loads(text).get("version")
    elif file.name == "pyproject.toml":
        v = tomllib.loads(text).get("project", {}).get("version")
    else:
        v = tomllib.loads(text).get("package", {}).get("version")
    return v if isinstance(v, str) else None


def version_of(path: pathlib.Path, kind: str) -> str | None:
    """The version a component's own version file declares, or None."""
    for name in VERSION_FILES.get(kind, ()):
        if (path / name).exists():
            v = _read_version(path / name)
            if v:
                return v
    return None


def python_pins(path: pathlib.Path) -> set[str]:
    """Distribution names a pyproject pins with `>=`, in base deps or any extra."""
    pp = path / "pyproject.toml"
    if not pp.exists():
        return set()
    project = tomllib.loads(pp.read_text(encoding="utf-8")).get("project", {})
    reqs = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        reqs.extend(extra)
    pins = set()
    for r in reqs:
        m = _PIN.match(r)
        if m:
            pins.add(m.group(1).lower().replace("_", "-"))
    return pins


def expected_tag_prefix(name: str, pkg: dict, config: dict) -> str:
    include = pkg.get("include-component-in-tag", config.get("include-component-in-tag", False))
    return f"{name}-v" if include else "v"


def check(root: pathlib.Path) -> tuple[list[str], int]:
    """Return (problems, components_scanned)."""
    registry = _load_json(root, REGISTRY)["components"]
    config = _load_json(root, CONFIG)
    manifest = _load_json(root, MANIFEST)
    packages: dict[str, dict] = config.get("packages", {})
    by_component = {p.get("component"): (path, p) for path, p in packages.items()}

    problems: list[str] = []

    for name, comp in registry.items():
        if comp.get("dispatch_only"):
            if name in by_component:
                problems.append(
                    f"{name}: is dispatch_only in {REGISTRY} but appears in {CONFIG}; "
                    f"its version is not derived from commits"
                )
            continue
        path = comp.get("path")
        if name not in by_component:
            problems.append(f"{name}: in {REGISTRY} but not a package in {CONFIG}")
            continue
        cfg_path, pkg = by_component[name]
        if cfg_path != path:
            problems.append(f"{name}: path is {path} in {REGISTRY} but {cfg_path} in {CONFIG}")

        want = expected_tag_prefix(name, pkg, config)
        if comp.get("tag_prefix") != want:
            hint = (
                " (a bare `v` tag needs include-component-in-tag: false)"
                if comp.get("tag_prefix") == "v"
                else ""
            )
            problems.append(
                f"{name}: tag_prefix is {comp.get('tag_prefix')!r} but release-please "
                f"will tag {want!r}{hint}"
            )

        comp_dir = root / path
        if not comp_dir.is_dir():
            problems.append(f"{name}: path {path} does not exist")
            continue
        declared = version_of(comp_dir, comp["kinds"][0])
        if path not in manifest:
            problems.append(f"{name}: {path} missing from {MANIFEST}")
        elif declared is None:
            problems.append(f"{name}: no version file found under {path}")
        elif manifest[path] != declared:
            problems.append(
                f"{name}: {MANIFEST} says {manifest[path]} but {path} declares {declared}"
            )

    for name, (_, pkg) in by_component.items():
        if name not in registry:
            problems.append(f"{name}: a package in {CONFIG} but missing from {REGISTRY}")
        elif name == "goldenmatch" or registry[name].get("tag_prefix") == "v":
            if pkg.get("include-component-in-tag", config.get("include-component-in-tag", False)):
                problems.append(
                    f"{name}: uses bare `v` tags, so it needs "
                    f"include-component-in-tag: false in {CONFIG}"
                )

    prefixes = {n: c["tag_prefix"] for n, c in registry.items() if c.get("tag_prefix")}
    seen: dict[str, str] = {}
    for n, p in prefixes.items():
        if p in seen:
            problems.append(f"tag_prefix {p!r} is used by both {seen[p]} and {n}")
        seen[p] = n
    for a, pa in prefixes.items():
        for b, pb in prefixes.items():
            if (
                a != b
                and pa != pb
                and pb.startswith(pa)
                and re.fullmatch(r"\d", pb[len(pa) : len(pa) + 1] or "x")
            ):
                problems.append(f"tag_prefix {pa!r} ({a}) would also match {pb!r} ({b}) tags")

    for name, comp in registry.items():
        for dep in comp.get("floor_dependents", []):
            if dep not in registry:
                problems.append(f"{name}: floor_dependents names unknown component {dep!r}")

    dist_to_component = {}
    for name, comp in registry.items():
        if "native" in comp.get("kinds", []) and comp.get("path"):
            dist_to_component[name] = name
    for host, comp in registry.items():
        if "python" not in comp.get("kinds", []) or not comp.get("path"):
            continue
        for pin in python_pins(root / comp["path"]):
            native = dist_to_component.get(pin)
            if (
                native
                and pin.endswith("-native")
                and host not in registry[native].get("floor_dependents", [])
            ):
                problems.append(
                    f"{native}: {host} pins {native}>= but {host} is not in "
                    f"{native}'s floor_dependents, so a native release won't bump it"
                )

    return problems, len(registry)


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    problems, n = check(ROOT)
    if n < MIN_COMPONENTS:
        print(
            f"::error::scanned {n} component(s), below the {MIN_COMPONENTS} floor, so the scan "
            f"is broken, not clean",
            file=sys.stderr,
        )
        return 2
    print(f"release registry: {n} component(s) checked against {CONFIG} and {MANIFEST}")
    if problems:
        for p in problems:
            print(f"::error::{p}", file=sys.stderr)
        print(
            f"\n{len(problems)} problem(s). Fix {REGISTRY}, {CONFIG} or {MANIFEST} so they agree.",
            file=sys.stderr,
        )
        return 1
    print("  OK -- registry, release-please config and manifest agree.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
