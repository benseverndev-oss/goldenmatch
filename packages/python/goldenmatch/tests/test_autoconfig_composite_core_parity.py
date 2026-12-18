"""M5: composite identity matchkeys through ``autoconfig-core`` == the pure-Python reference.

``build_matchkeys`` ORs in composite exact matchkeys (``exact_identity``,
``phonetic_identity``, ``exact_identity_name``) after its single-field exact
keys. The decision is owned by the Rust core (``autoconfig-core/src/composite.rs``)
and routed through the native wheel; ``_build_composite_matchkeys_pure`` is the
fallback behind ``GOLDENMATCH_NATIVE=0``.

Seeded random profile sets (``scripts/emit_composite_core_vectors.py``, biased
toward the null-rate gate, cardinality ties and the phonetic-anchor edges) go
through BOTH paths via ``_build_composite_matchkeys``, the entry
``build_matchkeys`` calls, and must give the same matchkeys. A call counter on
the kernel fails the test if the core were bypassed.
``test_composite_vectors_are_fresh`` keeps the committed golden vectors (replayed
by ``autoconfig-core/tests/composite_golden.rs`` and the TS parity test) in step
with the Python reference.
"""
from __future__ import annotations

import importlib.util
import os
import random
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "emit_composite_core_vectors.py"
_spec = importlib.util.spec_from_file_location("emit_composite_core_vectors", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gen = importlib.util.module_from_spec(_spec)
sys.modules["emit_composite_core_vectors"] = gen
_spec.loader.exec_module(gen)

from goldenmatch.core import autoconfig as ac  # noqa: E402
from goldenmatch.core import autoconfig_composite_core as acc  # noqa: E402
from goldenmatch.core._native_loader import native_module  # noqa: E402

_N_CASES = 3000


@pytest.fixture
def counted(monkeypatch):
    """Force the native path and count every core call."""
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
    nm = native_module()
    if nm is None or not hasattr(nm, acc._SYMBOL):
        pytest.skip("native wheel without the M5 composite kernel")
    calls = {"n": 0}
    real = acc._kernel

    def _counting():
        fn = real()
        if fn is None:  # GOLDENMATCH_NATIVE=0 inside a test: the pure path
            return None

        def _wrapped(payload):
            calls["n"] += 1
            return fn(payload)

        return _wrapped

    monkeypatch.setattr(acc, "_kernel", _counting)
    return calls


def test_composite_core_equals_python_on_random_profiles(counted):
    rng = random.Random(20261218)
    fired: dict[str, int] = {}
    for i in range(_N_CASES):
        case = gen.random_case(rng)
        pure = gen.run_pure(case)
        before = counted["n"]
        core = gen.matchkeys_json(ac._build_composite_matchkeys(case["profiles"], case["frame"]))
        assert counted["n"] == before + 1, f"case {i}: the core was not called"
        assert core == pure, f"case {i} diverged:\n python={pure}\n core  ={core}"
        for mk in pure:
            fired[mk["name"]] = fired.get(mk["name"], 0) + 1
    assert set(fired) == {"exact_identity", "phonetic_identity", "exact_identity_name"}, fired


def test_build_matchkeys_routes_through_the_core(counted, monkeypatch):
    """The whole of ``build_matchkeys`` is unchanged by the routing, and the
    composites in it come from the core."""
    profiles = [
        ac.ColumnProfile(name="first_name", dtype="String", col_type="name", confidence=0.9,
                         null_rate=0.0, cardinality_ratio=0.4),
        ac.ColumnProfile(name="last_name", dtype="String", col_type="name", confidence=0.9,
                         null_rate=0.0, cardinality_ratio=0.6),
        ac.ColumnProfile(name="dob", dtype="String", col_type="date", confidence=0.9,
                         null_rate=0.0, cardinality_ratio=0.9),
    ]
    pl = pytest.importorskip("polars")
    n = 300
    frame = pl.DataFrame({
        "first_name": [f"f{i % 120}" for i in range(n)],
        "last_name": [f"l{i % 180}" for i in range(n)],
        "dob": [f"19{i % 90:02d}-01-{i % 28 + 1:02d}" for i in range(n)],
    })
    routed = ac.build_matchkeys(profiles, df=frame)
    assert counted["n"] == 1
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    pure = ac.build_matchkeys(profiles, df=frame)
    assert counted["n"] == 1
    dump = lambda mks: [m.model_dump(mode="json") for m in mks]  # noqa: E731
    assert dump(routed) == dump(pure)
    assert [m.name for m in routed][:2] == ["exact_identity", "phonetic_identity"]


def test_non_finite_input_falls_back(counted):
    p = ac.ColumnProfile(name="dob", dtype="String", col_type="date", confidence=0.9,
                         null_rate=float("nan"), cardinality_ratio=0.5)
    assert acc.core_composite_matchkeys([p]) is acc.NOT_ROUTED
    assert counted["n"] == 0


def test_composite_vectors_are_fresh():
    """`autoconfig-core/golden/composite_vectors.json` is what the pure Python
    reference decides today (the Rust and TS replays are only as good as this)."""
    saved = os.environ.get("GOLDENMATCH_NATIVE")
    try:
        assert gen.main(["--check"]) == 0, (
            "composite vectors are stale: run "
            "`uv run --no-sync python packages/python/goldenmatch/scripts/emit_composite_core_vectors.py`"
        )
    finally:
        if saved is None:
            os.environ.pop("GOLDENMATCH_NATIVE", None)
        else:
            os.environ["GOLDENMATCH_NATIVE"] = saved
