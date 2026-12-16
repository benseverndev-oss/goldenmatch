"""The TS check-kernel parity vectors must match what the Python reference emits now.

`packages/typescript/goldencheck/tests/parity/fixtures/check_kernel_vectors.json`
holds the Python reference outputs (native off) that the TS parity test replays
through the goldencheck-core wasm kernel. A change to the Python reference
(freshness / sequence seam ops, `_age_mismatch`, `_owned_stats`, the correlation
analyzer, `_evidence_python`) that is not regenerated would leave the TS gate
checking against stale numbers; this test fails instead.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "gen_check_kernel_vectors_js.py"


def test_committed_vectors_match_the_python_reference():
    if not SCRIPT.exists():
        pytest.skip("generator script not present")
    prev = os.environ.get("GOLDENCHECK_NATIVE")
    spec = importlib.util.spec_from_file_location("gen_check_kernel_vectors_js", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)  # sets GOLDENCHECK_NATIVE=0 for the reference
        if not mod.OUT.exists():
            pytest.skip("TS package not checked out next to the Python package")
        committed = json.loads(mod.OUT.read_text())
        assert committed == json.loads(json.dumps(mod.build())), (
            "check_kernel_vectors.json is stale: run "
            "packages/python/goldencheck/scripts/gen_check_kernel_vectors_js.py"
        )
    finally:
        # The generator sets the variable at import; put the caller's value back.
        if prev is None:
            os.environ.pop("GOLDENCHECK_NATIVE", None)
        else:
            os.environ["GOLDENCHECK_NATIVE"] = prev
