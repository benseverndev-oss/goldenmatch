"""``survivorship_decide_values`` against ``survivorship_decide`` fed Python's
own encoding.

The values entry interns a field's values and measures ``len(str(v))`` in Rust,
so ``merge_field`` no longer builds codes and lengths per call. The encoding has
to be exactly ``_intern``'s dict semantics (hash, then ``is`` or ``==``) and
Python's ``len(str(v))``, or a winner moves. These fields aim at the places the
two could part: values equal across types (``1 == 1.0 == True``), a ``str``
subclass with its own ``__str__``, non-string values, NaN (identity, not
equality), equal-hash unequal values, and clusters past the linear-scan limit
(the hashed path).
"""
from __future__ import annotations

import math
import random
from typing import Any

import pytest
from goldenmatch.config.schemas import GoldenFieldRule
from goldenmatch.core import golden as golden_mod
from goldenmatch.core._native_loader import native_enabled, native_module
from goldenmatch.core.golden_fused import _GOLDEN_STRATEGY_IDS


def _kernels() -> tuple[Any, Any]:
    mod = native_module()
    values = getattr(mod, "survivorship_decide_values", None) if mod is not None else None
    if values is None or not native_enabled("survivorship"):
        pytest.skip("survivorship_decide_values not in this goldenmatch-native build")
    return mod.survivorship_decide, values


class Shout(str):
    """A str whose str() is longer than itself."""

    def __str__(self) -> str:
        return self.upper() + "!!"


class SameHash:
    """Distinct values that all hash alike: equality, not the hash, decides."""

    def __init__(self, k: int) -> None:
        self.k = k

    def __hash__(self) -> int:
        return 7

    def __eq__(self, other: object) -> bool:
        return isinstance(other, SameHash) and other.k == self.k

    def __str__(self) -> str:
        return "s" * (self.k + 1)


NAN = float("nan")

FIELDS: list[list[Any]] = [
    ["a", "bb", "a", None, "ccc", "bb"],
    [1, 1.0, True, "1", None, 2],
    [Shout("ab"), "abcd", Shout("ab"), "xy"],
    [NAN, NAN, 1.5, float("nan"), None],
    [SameHash(0), SameHash(1), SameHash(0), SameHash(2), None],
    ["Zoë", "Zoe", "😀😀", "abc", "Zoë"],
    [None, None, None],
    ["same", None, "same"],
]


def _random_field(rng: random.Random, n: int) -> list[Any]:
    pool: list[Any] = ["a", "b", "cc", 1, 1.0, 2, Shout("q"), SameHash(1), SameHash(2), NAN]
    return [None if rng.random() < 0.2 else rng.choice(pool) for _ in range(n)]


def _fields() -> list[list[Any]]:
    rng = random.Random(3)
    # 40 and 90 members exercise the hashed path (past the 32-member scan).
    return FIELDS + [_random_field(rng, n) for n in (5, 12, 33, 40, 90) for _ in range(4)]


@pytest.mark.parametrize("strategy", sorted(_GOLDEN_STRATEGY_IDS, key=_GOLDEN_STRATEGY_IDS.get))
def test_values_entry_matches_python_encoding(strategy: str) -> None:
    decide, decide_values = _kernels()
    sid = _GOLDEN_STRATEGY_IDS[strategy]
    for values in _fields():
        n = len(values)
        codes = golden_mod._intern(values, {})
        lens = [0 if v is None else len(str(v)) for v in values]
        weights = [0.5 + (i % 3) / 4 for i in range(n)]
        sources = [i % 2 for i in range(n)]
        dates = [i % 4 for i in range(n)]
        date_null = [int(i % 5 == 0) for i in range(n)]
        edges = [(i, (i + 1) % n, 0.5 + i / (4 * n)) for i in range(n)] if n else []
        for extra in ((), (weights,), (None, sources, [1, 0], dates, date_null, edges)):
            want = decide(sid, codes, lens, *extra)
            got = decide_values(sid, values, *extra)
            assert got[0] == want[0] and math.isclose(got[1], want[1], abs_tol=0), (
                strategy, values, extra, got, want,
            )


def test_merge_field_reaches_the_values_entry_once_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every field goes to the kernel, early-outs included; the Python
    strategies agree on all of them."""
    _, decide_values = _kernels()
    calls = [0]

    def counted(*a: Any) -> Any:
        calls[0] += 1
        return decide_values(*a)

    mod = native_module()
    monkeypatch.setattr(mod, "survivorship_decide_values", counted)
    monkeypatch.setattr(golden_mod, "_NATIVE_SURVIVORSHIP", None)
    rules = [GoldenFieldRule(strategy=s) for s in ("most_complete", "majority_vote", "first_non_null")]
    fields = [f for f in _fields() if not any(isinstance(v, float) and v != v for v in f)]
    got = [golden_mod.merge_field(f, r) for f in fields for r in rules]
    assert calls[0] == len(got)
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    want = [golden_mod.merge_field(f, r) for f in fields for r in rules]
    assert calls[0] == len(got)
    for g, w in zip(got, want):
        assert g[0] == w[0] and g[2] == w[2] and math.isclose(g[1], w[1], abs_tol=1e-12)


def test_unhashable_values_still_raise_as_merge_field_does() -> None:
    _kernels()
    with pytest.raises(TypeError):
        golden_mod.merge_field([["a"], ["b"]], GoldenFieldRule(strategy="majority_vote"))


def test_missing_inputs_still_early_out_then_raise() -> None:
    _kernels()
    rule = GoldenFieldRule(strategy="source_priority", source_priority=["x"])
    assert golden_mod.merge_field([None, None], rule) == (None, 0.0, None)
    with pytest.raises(ValueError, match="requires sources"):
        golden_mod.merge_field(["a", "b"], rule)
