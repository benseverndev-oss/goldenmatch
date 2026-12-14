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
   During the migration the packages are split across two files: the live
   `release-please-config.json` (components cut over to release.yml, which
   release-please acts on) and `release-please-config.pending.json` (components
   still published by their old workflows, which release-please never reads).
   The two must be disjoint, and the pending file holds `packages` only:
   top-level options there would be silently ignored.
2. Each registry `tag_prefix` equals the tag release-please will create
   (`<component>-v`, or bare `v` when `include-component-in-tag` is false), and
   no prefix is a prefix of another (the router could mis-resolve a tag).
3. Each component's path exists, and its manifest version equals its version
   file (pyproject, package.json, Cargo.toml or version.txt).
4. Every `floor_dependents` entry names a known component, and every Python
   package that pins `<x>-native>=` is listed in `<x>-native`'s
   `floor_dependents`, so a native release always bumps its host's floor.

5. Every live package that is an editable uv workspace member updates its
   version in `uv.lock` through a TOML `extra-files` entry. uv.lock records a
   workspace member's version, so a release PR that bumps pyproject alone fails
   the required `uv lock --check` job and can never merge.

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
PENDING = "release-please-config.pending.json"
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


def _packages(root: pathlib.Path) -> tuple[dict, dict, dict, list[str]]:
    """(live config, live packages, pending packages, problems with the split)."""
    config = _load_json(root, CONFIG)
    live: dict[str, dict] = config.get("packages", {})
    pending_file = root / PENDING
    pending_cfg = _load_json(root, PENDING) if pending_file.exists() else {}
    pending: dict[str, dict] = pending_cfg.get("packages", {})
    problems = [
        f"{PENDING}: top-level option {k!r} is ignored there; set it in {CONFIG}"
        for k in pending_cfg
        if k not in ("packages", "$comment")
    ]
    problems += [
        f"{path}: listed in both {CONFIG} and {PENDING}" for path in sorted(live.keys() & pending)
    ]
    return config, live, pending, problems


def live_components(root: pathlib.Path = ROOT) -> set[str]:
    """Components cut over to release.yml: the ones release-please acts on."""
    _, live, _, _ = _packages(root)
    return {p.get("component") for p in live.values()}


def expected_tag_prefix(name: str, pkg: dict, config: dict) -> str:
    include = pkg.get("include-component-in-tag", config.get("include-component-in-tag", False))
    return f"{name}-v" if include else "v"


def check(root: pathlib.Path) -> tuple[list[str], int]:
    """Return (problems, components_scanned)."""
    registry = _load_json(root, REGISTRY)["components"]
    config, live, pending, problems = _packages(root)
    manifest = _load_json(root, MANIFEST)
    packages: dict[str, dict] = {**pending, **live}
    by_component = {p.get("component"): (path, p) for path, p in packages.items()}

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
            problems.append(f"{name}: in {REGISTRY} but not a package in {CONFIG} or {PENDING}")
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
            problems.append(
                f"{name}: a package in {CONFIG} or {PENDING} but missing from {REGISTRY}"
            )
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

    # release-please parses a toml extra-file with a tagging parser that wraps every scalar as
    # {value, start, end}, so a filter must compare `@.<key>.value`. `@.name=='x'` compares the
    # wrapper object, matches nothing, and release-please only logs "No entries modified": the
    # release PR silently skips the file (goldenmatch 3.23.1's PR left uv.lock stale).
    for path, pkg in packages.items():
        for e in pkg.get("extra-files", []):
            if not isinstance(e, dict) or e.get("type") != "toml":
                continue
            for key in re.findall(
                r"@\.([A-Za-z_][\w-]*)(?!\.value)\s*[=!<>]", e.get("jsonpath", "")
            ):
                problems.append(
                    f"{pkg.get('component')}: toml extra-file {e.get('path')} filters on "
                    f"@.{key}, which release-please never matches; use @.{key}.value"
                )

    # A JS package that depends on another workspace package (`workspace:` range)
    # needs that package BUILT before its own typecheck/build: the dependency
    # resolves to its dist/. _build-js.yml builds workspace deps only when
    # build_deps is set, so a missing flag passes CI (which builds the whole
    # workspace with turbo) and fails at release time -- what hit goldengraph-js and
    # goldenprofile-js 0.2.2 once they started importing goldenmatch-wasm-runtime.
    for name, comp in registry.items():
        if "js" not in comp.get("kinds", []) or not comp.get("path"):
            continue
        pkg_json = root / comp["path"] / "package.json"
        if not pkg_json.exists():
            continue
        manifest_js = json.loads(pkg_json.read_text(encoding="utf-8"))
        ws = sorted(
            dep
            for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
            for dep, rng in (manifest_js.get(field) or {}).items()
            if isinstance(rng, str) and rng.startswith("workspace:")
        )
        if ws and not (comp.get("build") or {}).get("build_deps"):
            problems.append(
                f"{name}: depends on workspace package(s) {', '.join(ws)}, so its release build "
                f'must build them first; set "build": {{"build_deps": true}} in {REGISTRY}'
            )

    lock_file = root / "uv.lock"
    if lock_file.exists():
        lock = tomllib.loads(lock_file.read_text(encoding="utf-8"))
        editable = {
            pkg["source"]["editable"]: pkg["name"]
            for pkg in lock.get("package", [])
            if isinstance(pkg.get("source"), dict) and "editable" in pkg["source"]
        }
        for path, pkg in live.items():
            lock_name = editable.get(path)
            if lock_name is None:
                continue
            want = f"$.package[?(@.name.value=='{lock_name}')].version"
            has = any(
                isinstance(e, dict)
                and e.get("type") == "toml"
                and e.get("path") == "/uv.lock"
                and e.get("jsonpath") == want
                for e in pkg.get("extra-files", [])
            )
            if not has:
                problems.append(
                    f"{pkg.get('component')}: is a uv workspace member, so its release PR must "
                    f"update uv.lock; add extra-files "
                    f'{{"type": "toml", "path": "/uv.lock", "jsonpath": "{want}"}} in {CONFIG}'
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
