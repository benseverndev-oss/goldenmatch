#!/usr/bin/env python3
"""Smoke-test a freshly built wheel: install it into a clean venv, check that it
carries the planned version, and import every top-level module it ships.

    python scripts/release_smoke.py <dist-dir> <distribution> <expected-version>

pip picks the wheel in <dist-dir> that matches this runner (`--no-index
--find-links`), so the same call works on every leg of the native matrix. No
compatible wheel is a failure, never a skip. Dependencies are not installed
(`--no-deps`): this checks the artifact, not the resolver, and an import that
needs a runtime dependency to succeed is retried with dependencies from PyPI.

Exit 0 pass, 1 fail. Used by .github/workflows/_build-python.yml and
_build-native.yml; spec: docs/superpowers/specs/2026-12-07-release-pipeline-rebuild-design.md
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import venv
import zipfile


def top_level_modules(wheel: pathlib.Path) -> list[str]:
    """Importable top-level names a wheel installs (packages and .py/.pyd/.so modules)."""
    names = set()
    with zipfile.ZipFile(wheel) as z:
        for entry in z.namelist():
            first = entry.split("/", 1)[0]
            if first.endswith((".dist-info", ".data")):
                continue
            if "/" in entry:
                names.add(first)
            else:
                names.add(first.split(".", 1)[0])
    return sorted(n for n in names if n.isidentifier() and not n.startswith("_"))


def _python(env_dir: pathlib.Path) -> pathlib.Path:
    return env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def run(dist: pathlib.Path, name: str, expected: str, env_dir: pathlib.Path) -> list[str]:
    venv.create(env_dir, with_pip=True, clear=True)
    py = str(_python(env_dir))
    install = [
        py,
        "-m",
        "pip",
        "install",
        "--quiet",
        "--disable-pip-version-check",
        "--no-deps",
        "--no-index",
        "--find-links",
        str(dist),
        "--only-binary",
        ":all:",
        f"{name}=={expected}",
    ]
    r = subprocess.run(install, capture_output=True, text=True)
    if r.returncode != 0:
        return [
            f"could not install {name}=={expected} from {dist} on this runner: "
            f"{(r.stderr or r.stdout).strip().splitlines()[-1:] or ['(no output)']}"
        ]

    errors = []
    got = subprocess.run(
        [py, "-c", f"import importlib.metadata as m; print(m.version({name!r}))"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if got != expected:
        errors.append(f"{name} installed as {got!r}, but the plan expects {expected}")

    wheel = next(iter(sorted(pathlib.Path(dist).glob("*.whl"))), None)
    modules = top_level_modules(wheel) if wheel else []
    if not modules:
        errors.append(f"{name}: the wheel ships no importable top-level module")
    deps_installed = False
    for mod in modules:
        r = subprocess.run([py, "-c", f"import {mod}"], capture_output=True, text=True)
        if r.returncode != 0 and "ModuleNotFoundError" in r.stderr and not deps_installed:
            # Missing runtime dependency, not a broken artifact: pull deps and retry.
            subprocess.run(
                [
                    py,
                    "-m",
                    "pip",
                    "install",
                    "--quiet",
                    "--disable-pip-version-check",
                    "--find-links",
                    str(dist),
                    f"{name}=={expected}",
                ],
                capture_output=True,
            )
            deps_installed = True
            r = subprocess.run([py, "-c", f"import {mod}"], capture_output=True, text=True)
        if r.returncode != 0:
            last = (r.stderr.strip().splitlines() or ["(no output)"])[-1]
            errors.append(f"import {mod} failed: {last}")
    return errors


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    dist, name, expected = pathlib.Path(argv[0]), argv[1], argv[2]
    with tempfile.TemporaryDirectory() as tmp:
        errors = run(dist, name, expected, pathlib.Path(tmp) / "venv")
    for e in errors:
        print(f"::error::{e}", file=sys.stderr)
    if not errors:
        print(f"OK: {name} {expected} installs and imports")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
