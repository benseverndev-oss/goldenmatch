#!/usr/bin/env python3
"""Keep path-dependency versions in every committed Cargo.lock in step with Cargo.toml.

release-please bumps a crate's own ``Cargo.toml`` version, but other crates in
the repo depend on it by path and commit their own ``Cargo.lock``. Those lock
entries keep the old version, and every ``cargo ... --locked`` lane then refuses
to build ("cannot update the lock file ... because --locked was passed").
goldenfuzz-core 0.1.2 (#3327) needed 14 lockfiles fixed by hand.

A path dependency's ``[[package]]`` block in a lockfile has no ``source`` line,
which is what separates it from a registry crate of the same name. This script
rewrites the version of each such block to the version in that crate's
``Cargo.toml``. release.yml's release-pr-docs job runs it on every release PR.

    python scripts/sync_path_dep_locks.py          # rewrite stale entries
    python scripts/sync_path_dep_locks.py --check  # exit 1 if any are stale
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent

_BLOCK_SPLIT = re.compile(r"(?m)^\[\[package\]\]\n")
_NAME = re.compile(r'(?m)^name = "([^"]+)"$')
_VERSION = re.compile(r'(?m)^version = "([^"]+)"$')


def _tracked(pattern: str, root: pathlib.Path) -> list[pathlib.Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z", pattern], cwd=root, capture_output=True, text=True, check=True
    ).stdout
    return [root / p for p in out.split("\0") if p]


def crate_versions(manifests: list[pathlib.Path]) -> dict[str, str]:
    """Package name -> version, from every manifest with a literal version.

    A name declared by two manifests is dropped: there is no single right answer.
    """
    seen: dict[str, set[str]] = {}
    for m in manifests:
        pkg = tomllib.loads(m.read_text(encoding="utf-8")).get("package") or {}
        name, version = pkg.get("name"), pkg.get("version")
        if isinstance(name, str) and isinstance(version, str):
            seen.setdefault(name, set()).add(version)
    return {n: next(iter(v)) for n, v in seen.items() if len(v) == 1}


def sync_lock(text: str, versions: dict[str, str]) -> tuple[str, list[str]]:
    """Return the lockfile text with stale path-dependency versions fixed, and what changed."""
    parts = _BLOCK_SPLIT.split(text)
    head, blocks = parts[0], parts[1:]
    registry_names = {
        m.group(1)
        for b in blocks
        if "\nsource = " in "\n" + b and (m := _NAME.search(b))
    }
    changes: list[str] = []
    for i, block in enumerate(blocks):
        name_m, ver_m = _NAME.search(block), _VERSION.search(block)
        if not name_m or not ver_m or "\nsource = " in "\n" + block:
            continue
        name, old = name_m.group(1), ver_m.group(1)
        new = versions.get(name)
        # With a registry crate of the same name in the lock, dependents name the
        # path one as "name version"; rewriting only the block would leave those
        # pointing nowhere. None exist today, so leave it to a human.
        if new is None or new == old or name in registry_names:
            continue
        blocks[i] = block[: ver_m.start(1)] + new + block[ver_m.end(1) :]
        changes.append(f"{name} {old} -> {new}")
    return head + "".join("[[package]]\n" + b for b in blocks), changes


def main(argv: list[str]) -> int:
    check = "--check" in argv
    versions = crate_versions(_tracked("*Cargo.toml", ROOT))
    stale = 0
    for lock in _tracked("*Cargo.lock", ROOT):
        text = lock.read_text(encoding="utf-8")
        new, changes = sync_lock(text, versions)
        if not changes:
            continue
        stale += len(changes)
        rel = lock.relative_to(ROOT).as_posix()
        for c in changes:
            print(f"{rel}: {c}")
        if not check:
            lock.write_text(new, encoding="utf-8", newline="\n")
    if check and stale:
        print(f"{stale} stale path-dependency version(s); run: python scripts/sync_path_dep_locks.py")
        return 1
    print(f"path-dependency lock entries: {stale} {'stale' if check else 'updated'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
