"""M4: the matchkey field decision through ``autoconfig-core`` == the pure-Python reference.

``build_matchkeys``' per-column decision (scorer, weight, transforms, the
exact-matchkey guards, the multi-source demotions, the fuzzy-field budget and
the confidence cap) is owned by the Rust core (``autoconfig-core/src/fields.rs``)
and routed through the native wheel; ``decide_fields_py`` is the fallback behind
``GOLDENMATCH_NATIVE=0``.

- random inputs (``scripts/emit_fields_core_vectors.py``) through the kernel and
  the reference give the same reply, ``need`` replies included;
- ``build_matchkeys`` on the conformance datasets (real frames, real host
  measurements) returns identical matchkeys with the core on and off, and a
  call counter on the kernel fails the test if the core were bypassed;
- ``test_fields_vectors_are_fresh`` keeps the committed golden vectors (replayed
  by ``autoconfig-core/tests/fields_golden.rs`` and the TS parity test) in step
  with the reference.
"""
from __future__ import annotations

import importlib.util
import json
import random
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "emit_fields_core_vectors.py"
_spec = importlib.util.spec_from_file_location("emit_fields_core_vectors", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gen = importlib.util.module_from_spec(_spec)
sys.modules["emit_fields_core_vectors"] = gen
_spec.loader.exec_module(gen)

from goldenmatch.core import autoconfig as ac  # noqa: E402
from goldenmatch.core import autoconfig_fields_core as afc  # noqa: E402
from goldenmatch.core._native_loader import native_module  # noqa: E402


def _native_or_skip():
    nm = native_module()
    if nm is None or not hasattr(nm, afc._SYMBOL):
        pytest.skip("native wheel without the M4 decide_fields kernel")
    return nm


@pytest.fixture
def counted(monkeypatch):
    """Force the native path and count every core call."""
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
    _native_or_skip()
    calls = {"n": 0}
    real = afc._kernel

    def _counting():
        fn = real()
        if fn is None:  # GOLDENMATCH_NATIVE=0 inside a test: the reference runs
            return None

        def _wrapped(payload):
            calls["n"] += 1
            return fn(payload)

        return _wrapped

    monkeypatch.setattr(afc, "_kernel", _counting)
    return calls


def test_core_equals_reference_on_random_inputs(counted):
    rng = random.Random(4242)
    kinds = set()
    for i in range(2000):
        inp = gen.random_input(rng)
        pure = afc.decide_fields_py(json.loads(json.dumps(inp)))
        core = afc.decide_fields(inp)
        assert core == pure, f"case {i}:\n{json.dumps(inp)}"
        kinds.add(core["kind"])
    assert counted["n"] == 2000, "decide_fields not routed under GOLDENMATCH_NATIVE=auto"
    assert kinds == {"need", "decided"}


def _datasets():
    import polars as pl

    for f in sorted(gen.DATASETS.glob("*.json")):
        ds = json.loads(f.read_text(encoding="utf-8"))
        df = pl.DataFrame({k: pl.Series(v, dtype=pl.Utf8) for k, v in ds["columns"].items()})
        yield ds["id"], df


def _dump(mks):
    return [m.model_dump(mode="json") for m in mks]


def test_build_matchkeys_same_with_core_on_and_off(counted, monkeypatch):
    seen = 0
    for name, df in _datasets():
        profiles = ac.profile_columns(df)
        for ms in (False, True):
            before = counted["n"]
            core = _dump(ac.build_matchkeys(profiles, df=df, multi_source=ms))
            assert counted["n"] > before, f"{name}: build_matchkeys bypassed the core"
            monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
            pure = _dump(ac.build_matchkeys(profiles, df=df, multi_source=ms))
            monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
            assert core == pure, name
            seen += 1
    assert seen >= 16


def test_pure_path_runs_without_the_kernel(monkeypatch):
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    assert afc._kernel() is None
    name, df = next(_datasets())
    assert ac.build_matchkeys(ac.profile_columns(df), df=df)


def test_unanswered_facts_are_asked_once_then_settle():
    inp = {
        "columns": [
            afc.column_dict(ac.ColumnProfile(
                name="last_name", dtype="String", col_type="name", confidence=0.9,
                cardinality_ratio=0.4, avg_len=6.0,
            )),
            afc.column_dict(ac.ColumnProfile(
                name="email", dtype="String", col_type="email", confidence=0.9,
                cardinality_ratio=0.9, avg_len=12.0,
            )),
        ],
        "multi_source": False, "knobs": afc.knobs(), "packs": {}, "demote": {}, "veto": {},
    }
    out = afc.decide_fields_py(inp)
    assert out["kind"] == "need"
    assert out["packs"] == ["surnames"]
    assert [d["column"] for d in out["demote"]] == ["email"]
    inp["packs"]["surnames"] = True
    inp["demote"]["email"] = False
    out = afc.decide_fields_py(inp)
    assert out["kind"] == "need" and out["veto"] == ["email"]
    inp["veto"]["email"] = True
    out = afc.decide_fields_py(inp)
    assert out["kind"] == "decided"
    assert out["exact"] == []
    assert out["skipped_exact"][0]["kind"] == "veto"
    assert out["weighted"][0]["scorer"] == "name_freq_weighted_jw"
    assert out["weighted"][0]["tf"] is True


def test_fields_vectors_are_fresh():
    assert gen.main(["--check"]) == 0, "re-run scripts/emit_fields_core_vectors.py"
