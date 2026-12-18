"""M8: the negative-evidence gate through ``autoconfig-core`` == the pure-Python reference.

``promote_negative_evidence`` decides which identity-prior columns become
negative evidence on each weighted and exact matchkey. The decision is owned by
the Rust core (``autoconfig-core/src/negative_evidence.rs``) and routed through
the native wheel; ``_promote_negative_evidence_pure`` is the fallback behind
``GOLDENMATCH_NATIVE=0``.

Seeded random cases (``scripts/emit_negative_evidence_core_vectors.py``: real
Arrow frames at the cardinality / row-key / numeric-id edges, priors around the
identity and FD-anchor thresholds, existing negative evidence, blocking keys)
go through BOTH paths via ``promote_negative_evidence``, the entry the
controller calls, and must give the same config. A call counter on the kernel
fails the test if the core were bypassed.
``test_negative_evidence_vectors_are_fresh`` keeps the committed golden vectors
(replayed by ``autoconfig-core/tests/negative_evidence_golden.rs`` and the TS
parity test) in step with the Python reference.
"""
from __future__ import annotations

import importlib.util
import os
import random
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "emit_negative_evidence_core_vectors.py"
_spec = importlib.util.spec_from_file_location("emit_negative_evidence_core_vectors", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gen = importlib.util.module_from_spec(_spec)
sys.modules["emit_negative_evidence_core_vectors"] = gen
_spec.loader.exec_module(gen)

from goldenmatch.core import autoconfig_negative_evidence as ane  # noqa: E402
from goldenmatch.core import autoconfig_negative_evidence_core as anc  # noqa: E402
from goldenmatch.core._native_loader import native_module  # noqa: E402

_N_CASES = 2000


@pytest.fixture
def counted(monkeypatch):
    """Force the native path and count every core call."""
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
    nm = native_module()
    if nm is None or not hasattr(nm, anc._SYMBOL):
        pytest.skip("native wheel without the M8 negative-evidence kernel")
    calls = {"n": 0}
    real = anc._kernel

    def _counting():
        fn = real()
        if fn is None:  # GOLDENMATCH_NATIVE=0 inside a test: the pure path
            return None

        def _wrapped(payload):
            calls["n"] += 1
            return fn(payload)

        return _wrapped

    monkeypatch.setattr(anc, "_kernel", _counting)
    return calls


def _dump(cfg):
    return [m.model_dump(mode="json") for m in (cfg.matchkeys or [])]


def test_negative_evidence_core_equals_python_on_random_cases(counted):
    rng = random.Random(20261219)
    promoted = 0
    for i in range(_N_CASES):
        case = gen.random_case(rng)
        pure = gen.run_promote(case, ane._promote_negative_evidence_pure)
        before = counted["n"]
        core = gen.run_promote(case, ane.promote_negative_evidence)
        assert counted["n"] > before, f"case {i}: the core was not called"
        assert (core is case["config"]) == (pure is case["config"]), f"case {i}: unchanged differs"
        assert _dump(core) == _dump(pure), f"case {i} diverged"
        promoted += sum(len(m.negative_evidence or []) for m in (pure.matchkeys or []))
    assert promoted > 0


def test_need_round_trip_measures_only_what_is_asked(counted, monkeypatch):
    """The host measures cardinality only for columns that reach the gate."""
    import pyarrow as pa
    from goldenmatch.config.schemas import (
        GoldenMatchConfig,
        MatchkeyConfig,
        MatchkeyField,
    )
    from goldenmatch.core.complexity_profile import ColumnPrior

    asked: list[str] = []
    real = anc._cardinality

    def _spy(frame, height, col):
        asked.append(col)
        return real(frame, height, col)

    monkeypatch.setattr(anc, "_cardinality", _spy)
    n = 10
    frame = pa.table({
        "email": [f"e{i}@x" for i in range(n)],
        "phone": [f"555-{i:04d}" for i in range(n)],
        "city": ["a"] * n,
    })
    cfg = GoldenMatchConfig.model_construct(
        matchkeys=[MatchkeyConfig(name="exact_email", type="exact",
                                  fields=[MatchkeyField(field="email")])],
        blocking=None,
    )
    priors = {
        "email": ColumnPrior(identity_score=0.9, corruption_score=0.0),
        "phone": ColumnPrior(identity_score=0.9, corruption_score=0.0),
        "city": ColumnPrior(identity_score=0.1, corruption_score=0.0),
    }
    out = ane.promote_negative_evidence(cfg, frame, priors)
    assert asked == ["phone"]
    assert counted["n"] == 2  # need, then decided
    mk = out.matchkeys[0]
    assert [n.field for n in mk.negative_evidence] == ["phone"]
    assert mk.threshold == 0.5


def test_non_finite_input_falls_back(counted):
    import pyarrow as pa
    from goldenmatch.config.schemas import GoldenMatchConfig
    from goldenmatch.core.complexity_profile import ColumnPrior

    cfg = GoldenMatchConfig.model_construct(matchkeys=[], blocking=None)
    priors = {"a": ColumnPrior(identity_score=float("nan"), corruption_score=0.0)}
    assert anc.core_promote_negative_evidence(cfg, pa.table({"a": [1]}), priors) is anc.NOT_ROUTED
    assert counted["n"] == 0


def test_negative_evidence_vectors_are_fresh():
    """`autoconfig-core/golden/negative_evidence_vectors.json` is what the pure
    Python reference decides today (the Rust and TS replays are only as good as this)."""
    saved = os.environ.get("GOLDENMATCH_NATIVE")
    try:
        assert gen.main(["--check"]) == 0, (
            "negative-evidence vectors are stale: run `uv run --no-sync python "
            "packages/python/goldenmatch/scripts/emit_negative_evidence_core_vectors.py`"
        )
    finally:
        if saved is None:
            os.environ.pop("GOLDENMATCH_NATIVE", None)
        else:
            os.environ["GOLDENMATCH_NATIVE"] = saved
