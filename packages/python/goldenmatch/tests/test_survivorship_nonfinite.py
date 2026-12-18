"""``merge_field`` on NaN, -0.0 and inf: the Python strategies against survivorship-core.

The shared corpus (``test_survivorship_conformance.py``) is string-valued, because
every replay host, the Rust one included, reads its values as strings. NaN, -0.0
and inf only exist in a host's value encoding: Python codes values the way a
``dict`` keys them (identity, then ``==``, so ONE NaN object groups with itself
while two NaN objects stay apart, and -0.0 groups with 0.0), and survivorship-core
decides over the codes. So these cases live here, and each runs through both
routes: ``GOLDENMATCH_NATIVE=0`` (the Python strategies) and, when the wheel has
it, the kernel (its calls counted). They must agree with each other and with the
pinned answer.

The Python ``_majority_vote`` used to raise ``StopIteration`` when a NaN won the
unweighted vote: it looked the winner's first member up with ``v == winner``, and
NaN is never ``==`` itself.
"""
from __future__ import annotations

import math
from typing import Any

import pytest
from goldenmatch.config.schemas import GoldenFieldRule

NAN = math.nan  # one object: members holding it share a code
INF = math.inf

# (strategy, values, quality_weights, (value, confidence, source_index))
CASES: list[tuple[str, list[Any], list[float] | None, tuple[Any, float, int | None]]] = [
    ("majority_vote", [1.0, NAN, NAN], None, (NAN, 2 / 3, 1)),
    ("majority_vote", [1.0, NAN, NAN], [1.0, 1.0, 1.0], (NAN, 2 / 3, 1)),
    ("majority_vote", [None, NAN, 2.0, NAN], None, (NAN, 2 / 3, 1)),
    ("majority_vote", [NAN, 1.0, 1.0, NAN], None, (NAN, 0.5, 0)),
    # Two distinct NaN objects are two values, as dict / Counter see them.
    ("majority_vote", [1.0, float("nan"), float("nan"), 1.0], None, (1.0, 0.5, 0)),
    ("majority_vote", [-0.0, 0.0, 1.0], None, (-0.0, 2 / 3, 0)),
    ("majority_vote", [1.0, -0.0, 0.0], [1.0, 1.0, 1.0], (-0.0, 2 / 3, 1)),
    ("majority_vote", [-0.0, 1.0, 0.0, 1.0], [1.0, 1.0, 1.0, 1.0], (-0.0, 0.5, 0)),
    ("majority_vote", [INF, 1.0, INF], None, (INF, 2 / 3, 0)),
    ("majority_vote", [-INF, INF, INF], None, (INF, 2 / 3, 1)),
    # NaN weights: no tally beats a NaN one, and a NaN total is not positive.
    ("majority_vote", [1.0, 2.0, 2.0], [NAN, NAN, NAN], (1.0, 0.0, 0)),
    ("majority_vote", [1.0, 2.0, 2.0], [1.0, NAN, 5.0], (1.0, 0.0, 0)),
    ("most_complete", ["ab", "cd"], [NAN, 2.0], ("ab", 1.0, 0)),
    ("most_complete", ["ab", "cd"], [1.0, NAN], ("ab", 0.7, 0)),
    ("first_non_null", [None, NAN, 1.0], [1.0, NAN, 2.0], (NAN, 0.6, 1)),
]


def _same(got: tuple[Any, float, int | None], want: tuple[Any, float, int | None]) -> bool:
    gv, gc, gi = got
    wv, wc, wi = want
    if isinstance(wv, float) and math.isnan(wv):
        value_ok = isinstance(gv, float) and math.isnan(gv)
    elif isinstance(wv, float):
        # -0.0 == 0.0, so compare the sign as well.
        value_ok = gv == wv and math.copysign(1.0, gv) == math.copysign(1.0, wv)
    else:
        value_ok = gv == wv
    return value_ok and gi == wi and abs(gc - wc) <= 1e-12


def _run_all() -> list[str]:
    from goldenmatch.core.golden import merge_field

    bad = []
    for k, (strategy, values, weights, want) in enumerate(CASES):
        try:
            got = merge_field(values, GoldenFieldRule(strategy=strategy), quality_weights=weights)
        except Exception as e:  # noqa: BLE001 - a raise is a divergence too
            bad.append(f"{k}: raised {type(e).__name__}")
            continue
        if not _same(got, want):
            bad.append(f"{k}: got {got}, want {want}")
    return bad


def test_python_strategies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    assert _run_all() == []


def test_survivorship_core(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from goldenmatch.core._native_loader import native_enabled, native_module

    if os.environ.get("GOLDENMATCH_NATIVE") == "0" or not native_enabled("survivorship"):
        pytest.skip("survivorship_decide not in this goldenmatch-native build")
    calls = [0]
    mod = native_module()
    for name in ("survivorship_decide", "survivorship_decide_values"):
        real = getattr(mod, name, None)
        if real is None:
            continue

        def counted(*args: Any, _real: Any = real) -> Any:
            calls[0] += 1
            return _real(*args)

        monkeypatch.setattr(mod, name, counted)
    import goldenmatch.core.golden as golden_mod

    monkeypatch.setattr(golden_mod, "_NATIVE_SURVIVORSHIP", None)
    assert _run_all() == []
    assert calls[0] == len(CASES), f"kernel ran {calls[0]} times for {len(CASES)} cases"
