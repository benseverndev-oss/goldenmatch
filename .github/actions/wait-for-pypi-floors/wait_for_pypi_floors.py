#!/usr/bin/env python3
"""Wait until PyPI's index serves the floors a source install will resolve.

A CI lane that runs `pip install ./packages/python/<pkg>` resolves that
package's own requirements from PyPI. When a release has just raised one of
those floors to a version published seconds earlier (the floor-bump PR the
release opens, e.g. goldenmatch -> goldenmatch-native>=0.4.0 on #3480), pip
can read a CDN copy of the simple index that does not list the new version
yet, and fails with "No matching distribution found". That is a gap between
publish and index propagation, not a bug in the change, so the lane waits for
the one condition it depends on: this runner's view of the index serving each
floor. It is not a retry of the install. A floor that never shows up (raised
to a version nobody published) still fails, with a message that says so.

Two things make "the index serves it" mean "pip will see it":

- The page is requested with pip's own headers. PyPI's CDN caches the simple
  page per `Accept` header (`Vary: Accept`), so a request with a different
  `Accept` reads a different cache entry. On #3568 this waiter asked for plain
  PEP 691 JSON, saw goldenmatch-native 0.8.0 100 s after its upload, and pip
  failed two seconds later on a copy that still stopped at 0.7.0.
- A version uploaded less than SETTLE_SECONDS ago is not trusted yet, however
  many times it has been seen. PyPI's simple pages carry
  `Cache-Control: max-age=600`, and an edge purged on upload can still answer
  with its old copy while it revalidates. Seeing the new version is therefore
  no promise that the next request, pip's, will: on #3579 this waiter saw
  goldenmatch-native 0.9.0 on three looks in a row, 126 s after its upload,
  and pip failed on the next request with a copy that stopped at 0.8.0. Any
  copy fetched before the upload has expired SETTLE_SECONDS after it, so from
  then on one look is enough. A version older than that passes at once, so a
  lane whose floor was published long ago pays nothing.

Only floors on packages this repository publishes are checked: those are the
ones a release moves. Everything else resolves the way it always did.

Usage:
    wait_for_pypi_floors.py [PROJECT ...] [--require NAME>=VERSION ...]

PROJECT is a repo-relative package directory in pip's extras syntax, e.g.
`packages/python/goldenmatch[web,polars]`: its base requirements plus the
named extras are read from its pyproject.toml. `--require` names a floor
directly (the release workflow's floor-bump job uses it).

Stdlib only: lanes call it before anything is installed.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path

INDEX = "https://pypi.org/simple"
# Exactly the headers pip sends for an index page
# (pip/_internal/index/collector.py, `_get_simple_response`). The CDN keys its
# cache on `Accept`, so any other value reads a different, possibly staler,
# copy of the page than the one pip resolves from. PyPI answers this `Accept`
# with PEP 691 JSON.
HEADERS = {
    "Accept": (
        "application/vnd.pypi.simple.v1+json, "
        "application/vnd.pypi.simple.v1+html; q=0.1, "
        "text/html; q=0.01"
    ),
    "Cache-Control": "max-age=0",
    "User-Agent": "goldenmatch-ci-wait-for-pypi-floors",
}
# How old an upload must be before any CDN copy of the index is sure to list
# it: the simple page's max-age, since every copy fetched before the upload
# has expired by then. Seeing it earlier proves nothing about pip's request.
SETTLE_SECONDS = 600.0

_REQ = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*)")
_FLOOR = re.compile(r">=\s*([0-9][0-9A-Za-z.+!-]*)")
_PROJECT = re.compile(r"^(?P<path>[^\[]+?)(?:\[(?P<extras>[^\]]*)\])?$")
_FINAL = re.compile(r"^\d+(?:\.\d+)*(?:\.post\d+)?$")


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _release(version: str) -> tuple[int, ...]:
    m = re.match(r"^(\d+(?:\.\d+)*)", version)
    if not m:
        return ()
    parts = [int(p) for p in m.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def satisfies(listed: Iterable[str], floor: str) -> str | None:
    """The listed version pip would accept for `>=floor`, or None.

    pip skips pre-releases unless the floor is one, so a final floor is met only
    by a final version at or above it; a pre-release floor needs that exact
    version listed. (Yanked files are not considered: a release floor never
    points at a yanked version.)
    """
    listed = list(listed)
    if not _FINAL.match(floor):
        return floor if floor in listed else None
    want = _release(floor)
    best = None
    for v in listed:
        if _FINAL.match(v) and _release(v) >= want:
            if best is None or _release(v) > _release(best):
                best = v
    return best


def parse_floor(requirement: str) -> tuple[str, str] | None:
    """(normalized name, floor) for a `name[extras]>=X,...; marker` string."""
    m = _REQ.match(requirement)
    if not m:
        return None
    f = _FLOOR.search(m.group(2))
    if not f:
        return None
    return normalize(m.group(1)), f.group(1)


def workspace_names(root: Path) -> set[str]:
    """Every package name this repository publishes (each tracked pyproject)."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "*pyproject.toml"],
            cwd=root,
            capture_output=True,
            check=True,
        ).stdout.decode()
        files = [root / f for f in out.split("\0") if f]
    except (OSError, subprocess.CalledProcessError):
        files = list((root / "packages").glob("**/pyproject.toml"))
    names = set()
    for f in files:
        try:
            name = tomllib.loads(f.read_text(encoding="utf-8")).get("project", {}).get("name")
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if name:
            names.add(normalize(name))
    return names


def project_floors(root: Path, spec: str, published: set[str]) -> dict[str, str]:
    """Floors on repo-published packages in a project's base deps + extras."""
    m = _PROJECT.match(spec.strip())
    if not m:
        raise SystemExit(f"cannot parse project spec {spec!r}")
    path = root / m.group("path").strip().removeprefix("./")
    extras = [normalize(e) for e in (m.group("extras") or "").split(",") if e.strip()]
    project = tomllib.loads((path / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    own = normalize(project["name"])
    optional = {normalize(k): v for k, v in project.get("optional-dependencies", {}).items()}
    reqs = list(project.get("dependencies", []))
    for extra in extras:
        if extra not in optional:
            raise SystemExit(f"{spec}: no extra {extra!r} in {path / 'pyproject.toml'}")
        reqs.extend(optional[extra])
    floors: dict[str, str] = {}
    for req in reqs:
        parsed = parse_floor(req)
        if not parsed:
            continue
        name, floor = parsed
        # A self-reference (`goldenmatch[polars]` inside goldenmatch's own
        # extras) is satisfied by the source install, not by PyPI.
        if name == own or name not in published:
            continue
        if name not in floors or _release(floor) > _release(floors[name]):
            floors[name] = floor
    return floors


def _file_version(filename: str) -> str | None:
    """The version a wheel or sdist filename carries."""
    if filename.endswith(".whl"):
        parts = filename.split("-")
        return parts[1] if len(parts) >= 5 else None
    for ext in (".tar.gz", ".zip"):
        if filename.endswith(ext):
            stem = filename[: -len(ext)]
            return stem.rsplit("-", 1)[1] if "-" in stem else None
    return None


def _epoch(stamp: str) -> float | None:
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def parse_index(page: dict) -> dict[str, float | None]:
    """{version: newest upload time (epoch seconds) of its files, or None}."""
    uploaded: dict[str, float | None] = {v: None for v in page.get("versions", [])}
    for f in page.get("files", []):
        version = _file_version(f.get("filename", ""))
        when = _epoch(f.get("upload-time", ""))
        if version in uploaded and when is not None:
            prior = uploaded[version]
            uploaded[version] = when if prior is None else max(prior, when)
    return uploaded


def fetch_versions(name: str, index: str = INDEX) -> dict[str, float | None]:
    req = urllib.request.Request(f"{index}/{name}/", headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return parse_index(json.load(resp))


def wait(
    floors: dict[str, str],
    timeout: float,
    interval: float,
    fetch: Callable[[str], Iterable[str] | Mapping[str, float | None]] = fetch_versions,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], float] = time.time,
    settle_seconds: float = SETTLE_SECONDS,
) -> list[str]:
    """Poll until every floor is served. Returns the floors still missing.

    `fetch` returns the listed versions, or {version: upload epoch}. A version
    uploaded less than `settle_seconds` ago counts only once it is that old;
    until then the wait sleeps toward that moment.
    """
    pending = dict(floors)
    deadline = clock() + timeout
    while True:
        settling: list[float] = []
        for name, floor in list(pending.items()):
            try:
                listed = fetch(name)
            except (urllib.error.URLError, OSError, ValueError) as exc:
                print(f"  {name}: index read failed ({exc}); will look again")
                continue
            hit = satisfies(listed, floor)
            if not hit:
                continue
            uploaded = listed.get(hit) if isinstance(listed, Mapping) else None
            age = None if uploaded is None else now() - uploaded
            if age is not None and age < settle_seconds:
                left = settle_seconds - age
                print(
                    f"  {name}>={floor}: {hit} uploaded {age:.0f}s ago; trusting it in {left:.0f}s, "
                    "once no CDN copy can predate it"
                )
                settling.append(left)
                continue
            note = f", uploaded {age:.0f}s ago" if age is not None and age < 2 * settle_seconds else ""
            print(f"PyPI's index serves {name}>={floor} ({hit}{note})")
            del pending[name]
        if not pending or clock() >= deadline:
            return [f"{n}>={f}" for n, f in pending.items()]
        print(f"  waiting for {', '.join(f'{n}>={f}' for n, f in pending.items())}")
        # Every pending floor is listed and only settling: sleep to the moment
        # the first one settles rather than in `interval` steps. Never past the
        # deadline, so a floor that cannot settle in time still fails.
        step = max(1.0, min(settling)) if len(settling) == len(pending) else interval
        sleep(max(0.0, min(step, deadline - clock())))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("projects", nargs="*", help="package dir, pip extras syntax")
    ap.add_argument("--require", action="append", default=[], help="NAME>=VERSION")
    ap.add_argument("--timeout", type=float, default=900.0, help="seconds (default 900)")
    ap.add_argument("--interval", type=float, default=10.0, help="seconds between looks")
    ap.add_argument("--root", type=Path, default=Path.cwd(), help="repository root")
    args = ap.parse_args(argv)

    floors: dict[str, str] = {}
    if args.projects:
        published = workspace_names(args.root)
        for spec in args.projects:
            floors.update(project_floors(args.root, spec, published))
    for req in args.require:
        parsed = parse_floor(req)
        if not parsed:
            raise SystemExit(f"--require {req!r} is not NAME>=VERSION")
        floors[parsed[0]] = parsed[1]

    if not floors:
        print("no floors on packages this repository publishes; nothing to wait for")
        return 0
    missing = wait(floors, args.timeout, args.interval)
    if missing:
        print(
            f"::error::PyPI's index still does not serve {', '.join(missing)} after "
            f"{args.timeout:.0f}s. If the version was published, the index has not caught up; "
            "if it was not, the floor is unsatisfiable and the change must not raise it yet."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
