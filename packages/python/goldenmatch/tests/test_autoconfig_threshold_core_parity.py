"""M9: the weighted threshold through ``autoconfig-core`` == the pure-Python reference.

The threshold of a weighted matchkey is decided in three steps (the ladder in
``build_matchkeys``, the null / length nudge in ``_legacy_auto_configure_v0``,
and the finalize step in ``_rebuild_from_decisions`` that drops the fields the
final blocking or the data make constant and rescales). The decision is owned by
the Rust core (``autoconfig-core/src/weighted_threshold.rs``) and routed through
the native wheel; ``_adaptive_threshold_pure``, ``_nudge_weighted_thresholds_pure``
and ``_finalize_weighted_matchkeys_pure`` are the fallback behind
``GOLDENMATCH_NATIVE=0``.

Seeded random inputs (``scripts/emit_threshold_core_vectors.py``) go through BOTH
paths via the host entries (``_adaptive_threshold``, ``_nudge_weighted_thresholds``,
``_finalize_weighted_matchkeys``) and must give the same matchkeys, thresholds
compared exactly (bit for bit, not to a tolerance). A call counter on the kernel
fails the test if the core were bypassed. ``test_threshold_vectors_are_fresh``
keeps the committed golden vectors (replayed by
``autoconfig-core/tests/threshold_golden.rs`` and the TS parity test) in step
with the Python reference.
"""
from __future__ import annotations

import copy
import importlib.util
import os
import random
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "emit_threshold_core_vectors.py"
_spec = importlib.util.spec_from_file_location("emit_threshold_core_vectors", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gen = importlib.util.module_from_spec(_spec)
sys.modules["emit_threshold_core_vectors"] = gen
_spec.loader.exec_module(gen)

from goldenmatch.config.schemas import (  # noqa: E402
    BlockingConfig,
    BlockingKeyConfig,
    MatchkeyConfig,
    MatchkeyField,
)
from goldenmatch.core import autoconfig as ac  # noqa: E402
from goldenmatch.core import autoconfig_threshold_core as atc  # noqa: E402
from goldenmatch.core._native_loader import native_module  # noqa: E402

_N_CASES = 1000


@pytest.fixture
def counted(monkeypatch):
    """Force the native path and count every core call."""
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
    nm = native_module()
    if nm is None or not hasattr(nm, atc._SYMBOL):
        pytest.skip("native wheel without the M9 threshold kernel")
    calls = {"n": 0}
    real = atc._kernel

    def _counting():
        fn = real()
        if fn is None:  # GOLDENMATCH_NATIVE=0 inside a test: the pure path
            return None

        def _wrapped(payload):
            calls["n"] += 1
            return fn(payload)

        return _wrapped

    monkeypatch.setattr(atc, "_kernel", _counting)
    return calls


def _dump(mks):
    return [m.model_dump(mode="json") for m in mks]


def _run(case, *, pure: bool):
    """Apply one step to a private copy through the host entry (or the pure path)."""
    c = copy.deepcopy(case)
    if c["step"] == "ladder":
        fn = ac._adaptive_threshold_pure if pure else ac._adaptive_threshold
        return fn(c["fields"])
    if c["step"] == "nudge":
        fn = ac._nudge_weighted_thresholds_pure if pure else ac._nudge_weighted_thresholds
        fn(c["matchkeys"], c["profiles"])
    else:
        fn = ac._finalize_weighted_matchkeys_pure if pure else ac._finalize_weighted_matchkeys
        fn(c["matchkeys"], c["blocking"], c["profiles"])
    return _dump(c["matchkeys"])


@pytest.mark.parametrize("step", ["ladder", "nudge", "finalize"])
def test_threshold_core_equals_python_on_random_inputs(counted, step):
    rng = random.Random(f"20261218:{step}")
    changed = 0
    for i in range(_N_CASES):
        case = gen.random_case(rng, step)
        pure = _run(case, pure=True)
        before = counted["n"]
        core = _run(case, pure=False)
        assert counted["n"] == before + 1, f"case {i}: the core was not called"
        assert core == pure, f"case {i} diverged:\n python={pure}\n core  ={core}"
        if step != "ladder" and pure != _dump(case["matchkeys"]):
            changed += 1
    if step != "ladder":
        assert changed >= 50, f"only {changed} {step} cases changed anything"


def test_rescale_rounds_half_to_even_like_cpython(counted):
    """37/64 over two unit weights rescales to exactly 0.15625; CPython's
    round(.., 4) gives 0.1562 (ties to even), not JavaScript's 0.1563."""
    mk = MatchkeyConfig(name="m", type="weighted", threshold=0.578125, fields=[
        MatchkeyField(field="k", scorer="exact", weight=1.0),
        MatchkeyField(field="n", scorer="jaro_winkler", weight=1.0),
    ])
    blocking = BlockingConfig(strategy="static", keys=[BlockingKeyConfig(fields=["k"],
                                                                         transforms=["lowercase"])])
    ac._finalize_weighted_matchkeys([mk], blocking, [])
    assert counted["n"] == 1
    assert mk.threshold == 0.1562
    assert [f.field for f in mk.fields] == ["n"]


def test_auto_configure_routes_through_the_core(counted, monkeypatch):
    """The v0 build calls all three steps on the core, and gives the config the
    pure path gives."""
    pl = pytest.importorskip("polars")
    n = 300
    df = pl.DataFrame({
        "first_name": [f"f{i % 120}" for i in range(n)],
        "last_name": [f"l{i % 180}" for i in range(n)],
        "address": [None if i % 3 == 0 else f"{i} Main St" for i in range(n)],
        "kind": ["x"] * n,
    })
    monkeypatch.setenv("GOLDENMATCH_AUTOCONFIG_MEMORY", "0")
    for k in atc.CALLS:
        atc.CALLS[k] = 0
    routed = ac._legacy_auto_configure_v0(df)
    assert all(atc.CALLS[k] >= 1 for k in ("ladder", "nudge", "finalize")), atc.CALLS
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    pure = ac._legacy_auto_configure_v0(df)
    assert _dump(routed.matchkeys) == _dump(pure.matchkeys)


def test_non_finite_or_weightless_input_falls_back(counted):
    mk = MatchkeyConfig(name="m", type="weighted", threshold=0.8,
                        fields=[MatchkeyField(field="a", scorer="exact", weight=1.0)])
    p = ac.ColumnProfile(name="a", dtype="String", col_type="string", confidence=0.9,
                         null_rate=float("nan"), cardinality_ratio=0.5)
    assert atc.core_nudge_thresholds([mk], [p]) is atc.NOT_ROUTED
    mk.fields[0].weight = None  # a validator bypass: the pure path raises, as before
    assert atc.core_finalize([mk], None, []) is atc.NOT_ROUTED
    assert counted["n"] == 0


def test_threshold_vectors_are_fresh():
    """`autoconfig-core/golden/threshold_vectors.json` is what the pure Python
    reference decides today (the Rust and TS replays are only as good as this)."""
    saved = dict(os.environ)
    try:
        assert gen.main(["--check"]) == 0, (
            "threshold vectors are stale: run "
            "`uv run --no-sync python packages/python/goldenmatch/scripts/emit_threshold_core_vectors.py`"
        )
    finally:
        os.environ.clear()
        os.environ.update(saved)
