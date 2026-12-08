#!/usr/bin/env python3
"""Raise a released member's `>=` floor in a dependent's pyproject.toml.

release.yml's floor-bump job runs this after a component publishes, once per
entry in its `floor_dependents`, then opens a `fix(<dependent>): require
<member> >= <version>` PR. Every quoted requirement for the member is raised,
extras, environment markers, upper bounds and trailing comments untouched. A
floor already at or above the version is left alone, so a re-run is a no-op.

    python scripts/release_floor_bump.py --member goldenmatch-native --version 0.2.4 \\
        --pyproject packages/python/goldenmatch/pyproject.toml

Prints the number of pins raised. Exit 0 whether or not anything changed.

Spec: docs/superpowers/specs/2026-12-07-release-pipeline-rebuild-design.md
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys


def _release(v: str) -> tuple[int, ...]:
    m = re.match(r"\d+(?:\.\d+)*", v)
    if m is None:
        raise ValueError(f"not a version: {v!r}")
    return tuple(int(x) for x in m.group(0).split("."))


def newer(a: str, b: str) -> bool:
    """True if version a is strictly greater than b (release segments only)."""
    return _release(a) > _release(b)


def bump(text: str, member: str, version: str) -> tuple[str, int]:
    # The name must be followed by extras or `>=`, so `goldenmatch` never
    # matches inside `"goldenmatch-native>=..."`.
    pin = re.compile(
        r"""(?P<head>["'])(?P<name>""" + re.escape(member) + r""")"""
        r"""(?P<extras>\[[^\]]*\])?(?P<sp>\s*)>=\s*(?P<ver>\d+(?:\.\d+)*)""",
        re.IGNORECASE,
    )
    count = 0

    def sub(m: re.Match) -> str:
        nonlocal count
        if not newer(version, m.group("ver")):
            return m.group(0)
        count += 1
        return (
            f"{m.group('head')}{m.group('name')}{m.group('extras') or ''}{m.group('sp')}>={version}"
        )

    return pin.sub(sub, text), count


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--member", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--pyproject", required=True, type=pathlib.Path)
    args = ap.parse_args(argv)

    raw = args.pyproject.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    out, n = bump(raw.replace("\r\n", "\n"), args.member, args.version)
    if n:
        args.pyproject.write_bytes(out.replace("\n", nl).encode("utf-8"))
    print(n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
