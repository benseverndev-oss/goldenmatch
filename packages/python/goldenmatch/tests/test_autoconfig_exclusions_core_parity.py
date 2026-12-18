"""M6: the auto-config column-exclusion decision through ``autoconfig-core`` == the pure-Python reference.

The six GoldenCheck preflight detectors, their order and the force-include /
force-exclude / skip overrides are owned by the Rust core
(``autoconfig-core/src/exclusions.rs``) and routed through the native wheel;
``decide_exclusions_pure`` is the fallback behind ``GOLDENMATCH_NATIVE=0``.

- random inputs (``scripts/emit_exclusions_core_vectors.py``) through the kernel
  and the reference give the same reply, ``need`` replies included;
- ``detect_autoconfig_exclusions`` and ``auto_configure_df`` on the conformance
  datasets (real frames, real host measurements) return identical exclusions
  with the core on and off, and a call counter on the kernel fails the test if
  the core were bypassed;
- ``test_exclusions_vectors_are_fresh`` keeps the committed golden vectors
  (replayed by ``autoconfig-core/tests/exclusions_golden.rs`` and the TS parity
  test) in step with the reference.
"""
from __future__ import annotations

import importlib.util
import json
import random
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "emit_exclusions_core_vectors.py"
_spec = importlib.util.spec_from_file_location("emit_exclusions_core_vectors", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gen = importlib.util.module_from_spec(_spec)
sys.modules["emit_exclusions_core_vectors"] = gen
_spec.loader.exec_module(gen)

from goldenmatch.core import autoconfig_exclusions_core as aec  # noqa: E402
from goldenmatch.core._native_loader import native_module  # noqa: E402
from goldenmatch.core.quality_exclusions import detect_autoconfig_exclusions  # noqa: E402


def _native_or_skip():
    nm = native_module()
    if nm is None or not hasattr(nm, aec._SYMBOL):
        pytest.skip("native wheel without the M6 decide_exclusions kernel")
    return nm


@pytest.fixture
def counted(monkeypatch):
    """Force the native path and count every core call."""
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
    _native_or_skip()
    calls = {"n": 0}
    real = aec._kernel

    def _counting():
        fn = real()
        if fn is None:  # GOLDENMATCH_NATIVE=0 inside a test: the reference runs
            return None

        def _wrapped(payload):
            calls["n"] += 1
            return fn(payload)

        return _wrapped

    monkeypatch.setattr(aec, "_kernel", _counting)
    return calls


def test_core_equals_reference_on_random_inputs(counted):
    rng = random.Random(6060)
    kinds = set()
    for i in range(2000):
        inp = gen.random_input(rng)
        pure = aec.decide_exclusions_pure(json.loads(json.dumps(inp)))
        core = aec.decide_exclusions(inp)
        assert core == pure, f"case {i}:\n{json.dumps(inp)}"
        kinds.add(core["kind"])
    assert counted["n"] == 2000, "decide_exclusions not routed under GOLDENMATCH_NATIVE=auto"
    assert kinds == {"need", "decided"}


def _datasets():
    import polars as pl

    for f in sorted(gen.DATASETS.glob("*.json")):
        ds = json.loads(f.read_text(encoding="utf-8"))
        df = pl.DataFrame({k: pl.Series(v, dtype=pl.Utf8) for k, v in ds["columns"].items()})
        yield ds, df


def _dump(excl):
    return [(e.column, e.detector, e.reason, e.evidence) for e in excl]


def test_detect_same_with_core_on_and_off(counted, monkeypatch):
    import pyarrow as pa

    seen = 0
    for ds, df in _datasets():
        for frame in (df, pa.table({c: df[c].to_list() for c in df.columns})):
            for kw in ({}, {"force_exclude": ["zip"], "force_include": ["state"]}):
                before = counted["n"]
                core = _dump(detect_autoconfig_exclusions(frame, skip_columns={"__row_id__"}, **kw))
                assert counted["n"] == before + 2, f"{ds['id']}: one need + one decision"
                monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
                pure = _dump(detect_autoconfig_exclusions(frame, skip_columns={"__row_id__"}, **kw))
                monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
                assert core == pure, ds["id"]
                seen += 1
    assert seen >= 32


def test_auto_configure_reaches_core_and_keeps_fixture_exclusions(counted):
    """The zero-config entry: the committed exclusions the conformance fixture
    pins come out of the core."""
    from goldenmatch.core import autoconfig as ac

    for ds, df in _datasets():
        before = counted["n"]
        ac._LAST_AUTOCONFIG_EXCLUSIONS.set([])
        try:
            ac.auto_configure_df(df, allow_red_config=True)
        except Exception:  # noqa: BLE001 - a refusal still ran the exclusion block
            pass
        assert counted["n"] > before, f"{ds['id']}: auto_configure_df bypassed the core"
        got = sorted(e.column for e in (ac._LAST_AUTOCONFIG_EXCLUSIONS.get() or []))
        assert got == ds["expected"]["committed"]["exclusions"], ds["id"]


def test_pure_path_runs_without_the_kernel(monkeypatch):
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    assert aec._kernel() is None
    ds, df = next(d for d in _datasets() if d[0]["id"] == "product_small")
    assert [e.column for e in detect_autoconfig_exclusions(df)] == ["description"]


def test_unmeasured_columns_are_asked_once_then_settle():
    inp = {
        "columns": ["__row_id__", "status", "zip", "notes"],
        "skip": ["__row_id__"], "force_exclude": ["zip"], "force_include": [],
        "measured": {},
    }
    out = aec.decide_exclusions_pure(inp)
    assert out == {"kind": "need", "measure": ["status", "notes"]}
    inp["measured"] = {
        "status": {
            "cardinality_ratio": 0.002, "null_rate": 0.0, "distinct_count": 2,
            "dtype": "String", "mean_string_length": 6.0,
            "sample": ["inactive", "active", "inactive", "active"],
        },
        "notes": {
            "cardinality_ratio": 1.0, "null_rate": 0.1, "distinct_count": 900,
            "dtype": "String", "mean_string_length": 80.25, "sample": ["x" * 80],
        },
    }
    out = aec.decide_exclusions_pure(inp)
    assert out["kind"] == "decided"
    assert [(e["column"], e["detector"]) for e in out["excluded"]] == [
        ("status", "soft_delete_flag"), ("zip", "user_force_exclude"), ("notes", "free_text_notes"),
    ]
    # First distinct values in sample order, not set order.
    assert out["excluded"][0]["evidence"]["distinct_sample"] == ["inactive", "active"]
    # Python round(): ties to even on the binary value.
    assert out["excluded"][2]["evidence"]["mean_length"] == 80.2


def test_exclusions_vectors_are_fresh():
    assert gen.main(["--check"]) == 0, "re-run scripts/emit_exclusions_core_vectors.py"
