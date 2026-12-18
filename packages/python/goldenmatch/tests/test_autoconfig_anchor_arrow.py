"""The composite phonetic-anchor test (#510) measures an Arrow frame too.

``_anchor_n_unique`` counts the distinct values of a date / year column on the
sample frame; ``phonetic_identity`` needs at least 150 of them, and only a host
with no frame falls back to the cardinality ratio (>= 0.2). It tested
``p.name in df.columns``, which on a ``pyarrow.Table`` compares the name with a
list of ChunkedArrays, so every Arrow frame read as "no such column" and took
the ratio fallback without saying so. The two frames below make the ratio and
the count disagree, so the old code gave different matchkeys for the same rows
on Polars and on Arrow.
"""
from __future__ import annotations

import pyarrow as pa
import pytest
from goldenmatch.core import autoconfig as ac
from goldenmatch.core import autoconfig_composite_core as acc


def _profiles(dob_ratio: float) -> list[ac.ColumnProfile]:
    return [
        ac.ColumnProfile(name="first_name", dtype="String", col_type="name", confidence=0.9,
                         null_rate=0.0, cardinality_ratio=0.4),
        ac.ColumnProfile(name="last_name", dtype="String", col_type="name", confidence=0.9,
                         null_rate=0.0, cardinality_ratio=0.6),
        ac.ColumnProfile(name="dob", dtype="String", col_type="date", confidence=0.9,
                         null_rate=0.0, cardinality_ratio=dob_ratio),
    ]


def _columns(n: int, n_dob: int) -> dict[str, list[str | None]]:
    dob: list[str | None] = [f"19{i % n_dob // 12:02d}-{i % 12 + 1:02d}-01" for i in range(n)]
    dob[0] = None  # nulls count as one value, as Polars' n_unique counts them
    return {
        "first_name": [f"f{i % 120}" for i in range(n)],
        "last_name": [f"l{i % 180}" for i in range(n)],
        "dob": dob,
    }


# (rows, distinct dob values, profile ratio, phonetic_identity expected)
CASES = [
    # A large sample: 600 distinct DOBs is specific, the ratio (0.06) says not.
    (10_000, 600, 0.06, True),
    # A small sample: 60 distinct years is not specific, the ratio (0.3) says it is.
    (200, 60, 0.3, False),
]


def _frames(cols: dict[str, list[str | None]]) -> dict[str, object]:
    pl = pytest.importorskip("polars")
    return {
        "polars": pl.DataFrame(cols, schema={c: pl.Utf8 for c in cols}),
        "arrow": pa.table({c: pa.array(v, pa.string()) for c, v in cols.items()}),
    }


@pytest.mark.parametrize("n,n_dob,ratio,phonetic", CASES)
def test_arrow_measures_the_anchor(n: int, n_dob: int, ratio: float, phonetic: bool) -> None:
    cols = _columns(n, n_dob)
    expected = len({v for v in cols["dob"] if v is not None}) + 1
    p = _profiles(ratio)[2]
    for frame in _frames(cols).values():
        assert ac._anchor_n_unique(p, frame) == expected
        assert acc._anchor_n_unique(p, frame) == expected


def test_anchor_missing_column_or_no_frame() -> None:
    p = ac.ColumnProfile(name="dob", dtype="String", col_type="date", confidence=0.9)
    assert ac._anchor_n_unique(p, None) is None
    for frame in _frames({"other": ["a", "b"]}).values():
        assert ac._anchor_n_unique(p, frame) is None


@pytest.mark.parametrize("native", ["0", "auto"])
@pytest.mark.parametrize("n,n_dob,ratio,phonetic", CASES)
def test_polars_and_arrow_give_the_same_matchkeys(
    monkeypatch, native: str, n: int, n_dob: int, ratio: float, phonetic: bool,
) -> None:
    monkeypatch.setenv("GOLDENMATCH_NATIVE", native)
    calls = {"n": 0}
    if native == "auto":
        if acc._kernel() is None:
            pytest.skip("native wheel without the M5 composite kernel")
        real = acc._kernel

        def _counting():
            fn = real()

            def _wrapped(payload):
                calls["n"] += 1
                return fn(payload)

            return _wrapped

        monkeypatch.setattr(acc, "_kernel", _counting)
    profiles = _profiles(ratio)
    got = {
        kind: [m.model_dump(mode="json") for m in ac.build_matchkeys(profiles, df=frame)]
        for kind, frame in _frames(_columns(n, n_dob)).items()
    }
    # The core decided both (auto), or neither (the pure path).
    assert calls["n"] == (2 if native == "auto" else 0)
    assert got["arrow"] == got["polars"]
    names = [m["name"] for m in got["arrow"]]
    assert ("phonetic_identity" in names) is phonetic, names
    # The core reads the same count from either frame.
    payloads = {
        kind: acc.composite_input(profiles, frame) for kind, frame in _frames(_columns(n, n_dob)).items()
    }
    assert payloads["arrow"] == payloads["polars"]
