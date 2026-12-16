"""The cross-engine auto-config conformance fixture is current and deterministic.

``scripts/emit_autoconfig_conformance.py`` writes the fixture the TS parity test
(``packages/typescript/goldenmatch/tests/parity/autoconfig-conformance.parity.test.ts``)
holds TS auto-config to. Python is the reference, so a Python auto-config change
that is not re-emitted would leave TS measured against stale decisions.

The second test re-emits the sampled (>= 5000 row) datasets under a different
``PYTHONHASHSEED``: the controller's sample seed and every decision must not
depend on string-hash order, or the fixture would flake between processes.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

EMITTER = Path(__file__).resolve().parents[1] / "scripts" / "emit_autoconfig_conformance.py"


def _check(hash_seed: str, *only: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    args = [sys.executable, str(EMITTER), "--check"]
    if only:
        args += ["--only", *only]
    return subprocess.run(args, capture_output=True, text=True, env=env)


def test_fixture_is_fresh() -> None:
    r = _check("0")
    assert r.returncode == 0, r.stderr


def test_fixture_does_not_depend_on_hash_seed() -> None:
    r = _check("4242", "person_medium", "id_heavy_medium", "biblio_small")
    assert r.returncode == 0, r.stderr
