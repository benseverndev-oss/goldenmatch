#!/usr/bin/env python3
"""Per-component version audit: version file, newest tag, and (opt-in) registry.

The 2026-12-07 release-pipeline audit, kept runnable. It's how we learned that 25
published versions had no tag and that the version files, not tags, are the
right seed for release-please's manifest.

    python scripts/release_audit.py               # offline: version file vs newest tag
    python scripts/release_audit.py --registries  # + live PyPI / npm / crates.io

`--registries` needs the network and is never run in CI. It reads public JSON
APIs only and sends no credentials.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).parent))

from check_release_registry import REGISTRY, version_of  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
REGISTRY_KINDS = {"python": "pypi", "native": "pypi", "js": "npm", "crate": "crates"}


def _semver_key(v: str) -> tuple[int, int, int, int]:
    m = _SEMVER.match(v)
    assert m
    # a pre-release sorts below its release
    return (int(m[1]), int(m[2]), int(m[3]), 0 if ("-" in v) else 1)


def newest_tag(prefix: str, tags: list[str], all_prefixes: list[str]) -> str | None:
    """Highest semver among tags owned by `prefix`. A tag is owned by the LONGEST
    registered prefix it starts with, so `goldencheck-types-v0.3.0` never counts
    for `goldencheck-v`, and component tags never count for bare `v`."""
    best = None
    for t in tags:
        owner = max((p for p in all_prefixes if t.startswith(p)), key=len, default=None)
        if owner != prefix:
            continue
        v = t[len(prefix) :]
        if not _SEMVER.match(v):
            continue
        if best is None or _semver_key(v) > _semver_key(best):
            best = v
    return best


def registry_target(name: str, comp: dict, npm_name: str | None) -> tuple[str, str] | None:
    """(registry, package name) a component publishes to, or None for asset-only kinds."""
    reg = REGISTRY_KINDS.get(comp["kinds"][0])
    if reg is None:
        return None
    if reg == "npm":
        return ("npm", npm_name or name.removesuffix("-js"))
    return (reg, name)


def _load(root: pathlib.Path) -> dict:
    return json.loads((root / REGISTRY).read_text(encoding="utf-8"))["components"]


def rows(root: pathlib.Path, tags: list[str]) -> list[dict]:
    reg = _load(root)
    prefixes = [c["tag_prefix"] for c in reg.values() if c.get("tag_prefix")]
    out = []
    for name, comp in sorted(reg.items()):
        if comp.get("dispatch_only"):
            continue
        path = root / comp["path"]
        npm_name = None
        if comp["kinds"][0] == "js":
            npm_name = json.loads((path / "package.json").read_text(encoding="utf-8")).get("name")
        out.append(
            {
                "component": name,
                "version": version_of(path, comp["kinds"][0]),
                "tag": newest_tag(comp["tag_prefix"], tags, prefixes),
                "target": registry_target(name, comp, npm_name),
            }
        )
    return out


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "goldenmatch-release-audit/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"_status": e.code}


def published(target: tuple[str, str] | None) -> str:
    if target is None:
        return "-"
    reg, pkg = target
    if reg == "pypi":
        d = _get(f"https://pypi.org/pypi/{pkg}/json")
        return d.get("info", {}).get("version") or f"({d.get('_status')})"
    if reg == "npm":
        d = _get(f"https://registry.npmjs.org/{pkg}")
        return d.get("dist-tags", {}).get("latest") or f"({d.get('_status')})"
    d = _get(f"https://crates.io/api/v1/crates/{pkg}")
    return d.get("crate", {}).get("max_version") or f"({d.get('_status')})"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--registries", action="store_true", help="also query PyPI / npm / crates.io")
    args = ap.parse_args(argv)
    tags = subprocess.run(
        ["git", "tag", "-l"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    table = rows(ROOT, tags)
    head = f"{'component':28} {'file':10} {'tag':10}" + (
        f" {'registry':10}" if args.registries else ""
    )
    print(head)
    mismatches = 0
    for r in table:
        line = f"{r['component']:28} {r['version'] or '?':10} {r['tag'] or '-':10}"
        flag = r["tag"] != r["version"]
        if args.registries:
            pub = published(r["target"])
            line += f" {pub:10}"
            flag = r["target"] is not None and pub != r["version"]
        mismatches += flag
        print(line + ("  <-" if flag else ""))
    what = "registry" if args.registries else "tag"
    print(
        f"\n{len(table)} components, {mismatches} where the version file differs from the {what}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
