"""Fail when a built file differs from the file PyPI already holds under the same name.

A republish rebuilds from the tag. PyPI keeps the files it has (skip-existing), so a
rebuild that is not byte-identical would attest and attach bytes nobody installs.
Files PyPI lacks are fine: uploading those is what a republish is for.

    python scripts/release_pypi_match.py <dist-dir> <project> <version>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys
import urllib.error
import urllib.request


def pypi_digests(project: str, version: str) -> dict[str, str] | None:
    """filename -> sha256 for the release on PyPI; None when PyPI has no such release."""
    url = f"https://pypi.org/pypi/{project}/{version}/json"
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return {u["filename"]: u["digests"]["sha256"] for u in data.get("urls", [])}


def mismatches(dist: pathlib.Path, on_pypi: dict[str, str]) -> list[str]:
    bad = []
    for f in sorted(p for p in dist.iterdir() if p.is_file()):
        want = on_pypi.get(f.name)
        if want is None:
            continue
        got = hashlib.sha256(f.read_bytes()).hexdigest()
        if got != want:
            bad.append(f"{f.name}: built {got[:16]}, PyPI has {want[:16]}")
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("dist", type=pathlib.Path)
    ap.add_argument("project")
    ap.add_argument("version")
    a = ap.parse_args(argv)
    on_pypi = pypi_digests(a.project, a.version)
    if on_pypi is None:
        print(f"{a.project} {a.version} is not on PyPI yet; nothing to compare.")
        return 0
    bad = mismatches(a.dist, on_pypi)
    for b in bad:
        print(f"::error::{b}", file=sys.stderr)
    if bad:
        print(
            "::error::the rebuild is not byte-identical to what PyPI serves; refusing to "
            "attest or attach it. Cut a new patch release instead.",
            file=sys.stderr,
        )
        return 1
    print(f"{a.project} {a.version}: every built file PyPI already has matches it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
