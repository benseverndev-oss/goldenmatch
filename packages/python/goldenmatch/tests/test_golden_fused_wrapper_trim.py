"""The trimmed ``golden_fused`` wrapper (plan step 4, D3 option A).

The wrapper now sorts only the two key columns, reads the user columns through
that permutation, lets ``golden_fused_v2`` derive string codes in Rust and return
Arrow arrays, resolves independent columns in parallel, and folds the cluster
confidence with numpy. Each test here would fail if one of those pieces changed
an answer:

- ``golden_fused_v2`` (with derived codes, text in original order) must return
  the same golden frame as ``golden_fused`` (the previous boundary, resolved
  sequentially) on every covered config, on both frame lanes, with v2's
  column-parallel path forced on and forced off. The v2 run must actually call
  v2 (kernel calls are counted).
- ``_py_float_sum`` must be bit-identical to the builtin ``sum`` it replaced.
"""

from __future__ import annotations

import math
import random

import pyarrow as pa
import pytest
from goldenmatch.config.schemas import GoldenFieldRule, GoldenGroupRule, GoldenRulesConfig
from goldenmatch.core import golden_fused as gf

pytestmark = pytest.mark.skipif(
    gf._native_golden_symbol("golden_fused_v2") is None,
    reason="goldenmatch-native without golden_fused_v2",
)

_POOL = ["ann", "anna", "annabel", "bob", "bobby", "Zoë", "zoe", "ÅSA", "x", ""]


def _frame(seed: int) -> pa.Table:
    """Unsorted cluster frame: shuffled row ids, clusters of 1..40 members (so
    both the linear and the hash code-derivation paths run), nulls, unicode,
    length ties, a source column and an integer date column."""
    rng = random.Random(seed)
    rows = []
    cid = 0
    while len(rows) < 600:
        size = rng.choice([1, 2, 2, 3, 4, 5, 6, 17, 40])
        for _ in range(size):
            rows.append(cid)
        cid += 1
    rng.shuffle(rows)
    n = len(rows)
    row_ids = list(range(n))
    rng.shuffle(row_ids)

    def col(null_rate: float) -> list:
        return [None if rng.random() < null_rate else rng.choice(_POOL) for _ in range(n)]

    return pa.table(
        {
            "__row_id__": pa.array(row_ids, type=pa.int64()),
            "__cluster_id__": pa.array(rows, type=pa.int64()),
            "__source__": pa.array([rng.choice(["crm", "erp", "web", None]) for _ in range(n)]),
            "name": pa.array(col(0.1), type=pa.large_string()),
            "city": pa.array(col(0.3), type=pa.string()),
            "email": pa.array(col(0.0), type=pa.large_string()),
            "note": pa.array(col(0.9), type=pa.string()),
            "seen": pa.array([rng.randint(0, 5) for _ in range(n)], type=pa.int64()),
        }
    )


_CONFIGS = {
    "zero_config": GoldenRulesConfig(default_strategy="most_complete"),
    "per_field": GoldenRulesConfig(
        default_strategy="most_complete",
        field_rules={
            "name": GoldenFieldRule(strategy="majority_vote"),
            "city": GoldenFieldRule(strategy="longest_value"),
            "email": GoldenFieldRule(strategy="unanimous_or_null"),
            "note": GoldenFieldRule(strategy="first_non_null"),
        },
    ),
    "source_and_date": GoldenRulesConfig(
        default_strategy="most_complete",
        field_rules={
            "name": GoldenFieldRule(strategy="source_priority", source_priority=["erp", "crm"]),
            "city": GoldenFieldRule(strategy="most_recent", date_column="seen"),
        },
    ),
    "group": GoldenRulesConfig(
        default_strategy="most_complete",
        field_groups=[GoldenGroupRule(name="place", columns=["city", "note"], strategy="most_complete")],
    ),
    "conditional": GoldenRulesConfig(
        default_strategy="most_complete",
        field_rules={
            "city": [
                GoldenFieldRule(strategy="longest_value", when="name == 'anna'"),
                GoldenFieldRule(strategy="majority_vote"),
            ],
        },
    ),
}


def _quality(tbl: pa.Table) -> dict[tuple[int, str], float]:
    rng = random.Random(7)
    return {
        (rid, c): rng.choice([0.2, 0.5, 0.9])
        for rid in tbl.column("__row_id__").to_pylist()
        for c in ("name", "city")
        if rng.random() < 0.2
    }


def _run(tbl, rules, quality, lane: str):
    frame = tbl if lane == "arrow" else __import__("polars").from_arrow(tbl)
    out = gf.run_golden_fused_arrow(frame, rules, quality_scores=quality)
    assert out is not None, "fused declined"
    if not isinstance(out, pa.Table):
        out = out.to_arrow()
    return out.sort_by("__cluster_id__")


@pytest.mark.parametrize("lane", ["arrow", "polars"])
@pytest.mark.parametrize("parallel", [True, False])
@pytest.mark.parametrize("config", sorted(_CONFIGS))
@pytest.mark.parametrize("with_quality", [False, True])
def test_v2_matches_v1_boundary(monkeypatch, lane, parallel, config, with_quality):
    if lane == "polars":
        pytest.importorskip("polars")
    # The polars fast-path decline only applies off the arrow frame backend;
    # quality scores take the zero-config rules off it either way.
    monkeypatch.setenv("GOLDENMATCH_FRAME", "arrow")
    monkeypatch.setenv("GOLDENMATCH_NATIVE_GOLDEN_PAR_MIN_CELLS", "0" if parallel else "1000000000000")
    tbl = _frame(seed=sorted(_CONFIGS).index(config))
    rules = _CONFIGS[config]
    quality = _quality(tbl) if with_quality else None

    real = gf._native_golden_symbol
    calls = {"golden_fused": 0, "golden_fused_v2": 0}

    def counting(name: str = "golden_fused"):
        fn = real(name)
        if fn is None:
            return None

        def wrapped(*a, **k):
            calls[name] += 1
            return fn(*a, **k)

        return wrapped

    monkeypatch.setattr(gf, "_native_golden_symbol", counting)
    got_v2 = _run(tbl, rules, quality, lane)
    assert calls == {"golden_fused": 0, "golden_fused_v2": 1}

    # The baseline is the old boundary resolved in the calling thread, so the
    # parallel arm is checked against a sequential answer too.
    monkeypatch.setenv("GOLDENMATCH_NATIVE_GOLDEN_PAR_MIN_CELLS", "1000000000000")
    monkeypatch.setattr(
        gf,
        "_native_golden_symbol",
        lambda name="golden_fused": None if name == "golden_fused_v2" else counting(name),
    )
    got_v1 = _run(tbl, rules, quality, lane)
    assert calls == {"golden_fused": 1, "golden_fused_v2": 1}

    assert got_v2.num_rows > 0
    assert got_v2.equals(got_v1), f"{config}/{lane}: v2 differs from golden_fused"


def test_py_float_sum_is_the_builtin_sum():
    np = pytest.importorskip("numpy")
    rng = random.Random(3)
    vals = [0.0, 1.0, 0.7, 0.6, 0.5, 1 / 3, 2 / 3, 0.1, 0.2, 1e16, -1e16, 1e-300, 0.35]
    n = 400
    for n_cols in range(0, 9):
        cols = [[rng.choice(vals) * rng.choice([1, 1, -1]) for _ in range(n)] for _ in range(n_cols)]
        want = [sum(c[k] for c in cols) for k in range(n)]
        got = gf._py_float_sum([np.array(c, dtype=np.float64) for c in cols], n)
        for k in range(n):
            assert got[k] == want[k] or (math.isnan(got[k]) and math.isnan(want[k])), (
                n_cols,
                k,
                got[k],
                want[k],
            )
            assert math.copysign(1.0, got[k]) == math.copysign(1.0, want[k])
