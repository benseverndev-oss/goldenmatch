"""The date family reaches its Rust owner (goldenflow-core::dates) by default.

Plan step 5c. Two things are proven here:

1. **Conformance.** Over a generated corpus (the shared ``dates_corpus.jsonl``
   inputs plus thousands of generated shapes: every supported format, 2-digit
   and 1/3-digit years, year 0, invalid calendar dates, trailing times, the
   Python-only whitespace U+001C..U+001F), every date transform gives the SAME
   values through the kernel as the pure-Python reference. This is the test that
   found the two kernel divergences fixed with this change (year 0 and Python's
   whitespace set).
2. **Routing.** The default call paths (``transform_df`` on a Polars frame and
   the Polars-free ``transform`` on a dict) call the kernel: the kernel entry
   points are wrapped with counters, and a path that bypassed the kernel would
   leave them at zero.

Skipped when the native kernel with the ``dates`` floor symbol isn't built
(the pure-Python fallback is then the only path, covered by the corpus tests).
"""
from __future__ import annotations

import json
import random
from pathlib import Path

import goldenflow
import polars as pl
import pytest
from goldenflow.config.schema import GoldenFlowConfig, TransformSpec
from goldenflow.core import _native_loader
from goldenflow.transforms import dates as D
from goldenflow.transforms import get_transform

pytestmark = pytest.mark.skipif(
    D._dates_kernel() is None, reason="goldenflow native dates kernel not built"
)

_CORPUS = Path(__file__).parent.parent / "parity" / "dates_corpus.jsonl"

# name -> (pure-Python reference over one value, params)
_REFS = {
    "date_iso8601": (D._date_iso8601_py, []),
    "date_parse": (D._date_iso8601_py, []),
    "date_us": (D._date_us_py, []),
    "date_eu": (D._date_eu_py, []),
    "datetime_iso8601": (D._datetime_iso8601_py, []),
    "extract_year": (D._extract_year_py, []),
    "extract_month": (D._extract_month_py, []),
    "extract_day": (D._extract_day_py, []),
    "extract_quarter": (D._extract_quarter_py, []),
    "extract_day_of_week": (D._extract_day_of_week_py, []),
    "date_validate": (D._date_validate_py, []),
    "age_from_dob": (D._age_from_dob_factory(["2024-06-15"]), ["2024-06-15"]),
    "date_shift": (D._date_shift_factory(["-45"]), ["-45"]),
}


def _inputs() -> list[str | None]:
    with _CORPUS.open(encoding="utf-8") as f:
        vals: list[str | None] = [json.loads(line)["input"] for line in f if line.strip()]
    rng = random.Random(5)
    months = ["Jan", "january", "FEB", "Sept", "sep.", "Mar", "May", "Dec", "Foo"]
    years = ["0000", "0001", "1900", "2024", "9999", "24", "69", "68", "0", "5", "123", "12345"]
    md = ["1", "01", "12", "13", "0", "2", "29", "30", "31", "32"]
    times = ["", " 12:30", "T23:59:59", " 24:00", " 1:2:3", " 12:30:60", " 9:05pm", "T1:2"]
    pads = ["", " ", "\t", " ", "　", "\x1c", "\x1f", "\x85", "\n"]
    for _ in range(6000):
        y, m, d = rng.choice(years), rng.choice(md), rng.choice(md)
        sep = rng.choice("-/")
        shape = rng.randrange(7)
        s = [
            f"{y}{sep}{m}{sep}{d}",
            f"{m}{sep}{d}{sep}{y}",
            f"{rng.choice(months)} {d}, {y}",
            f"{d} {rng.choice(months)} {y}",
            f"{rng.choice(months)} {y}",
            y,
            "".join(rng.choice("0123456789-/ :TJanb\x1c") for _ in range(rng.randrange(12))),
        ][shape] + rng.choice(times)
        s = s.replace(" ", rng.choice(pads) or " ")
        vals.append(rng.choice(pads) + s + rng.choice(pads))
    vals += [None, "", "   "]
    return vals


_VALUES = _inputs()


def _values_for(name: str) -> list[str | None]:
    """The corpus minus inputs the reference itself raises on (date_shift past
    year 1 / 9999 raises OverflowError; pinned separately below)."""
    ref, _ = _REFS[name]
    out = []
    for v in _VALUES:
        try:
            ref(v)
        except OverflowError:
            continue
        out.append(v)
    return out


def _count(monkeypatch, *attrs: str) -> dict[str, int]:
    """Wrap native entry points with call counters (patched on the module the
    loader hands out, so every caller sees the wrapper)."""
    nm = _native_loader.native_module()
    counts = {a: 0 for a in attrs}
    for a in attrs:
        real = getattr(nm, a)

        def wrapped(*args, _real=real, _a=a, **kw):
            counts[_a] += 1
            return _real(*args, **kw)

        monkeypatch.setattr(nm, a, wrapped)
    return counts


@pytest.mark.parametrize("name", sorted(_REFS))
def test_series_path_matches_reference_and_calls_kernel(name, monkeypatch) -> None:
    ref, params = _REFS[name]
    values = _values_for(name)
    want = [ref(v) for v in values]
    counts = _count(monkeypatch, "parse_date_arrow", "apply_chain_arrow")
    info = get_transform(name)
    series = pl.Series("v", values, dtype=pl.Utf8)
    typed = [int(p) for p in params] if name == "date_shift" else params
    got = info.func(series, *typed).to_list()
    assert got == want
    assert sum(counts.values()) == 1, counts


@pytest.mark.parametrize(
    "name", sorted(n for n in _REFS if get_transform(n).batch is not None)
)
def test_list_batch_matches_reference_and_calls_kernel(name, monkeypatch) -> None:
    ref, params = _REFS[name]
    values = _values_for(name)
    counts = _count(monkeypatch, "parse_date_str_list")
    got = get_transform(name).batch(list(values), params)
    assert got == [ref(v) for v in values]
    assert counts["parse_date_str_list"] == 1


def test_date_shift_overflow_raises_like_the_reference() -> None:
    with pytest.raises(OverflowError):
        D._date_shift_scalar("9999-12-31", 1)
    with pytest.raises(OverflowError):
        get_transform("date_shift").batch(["9999-12-31"], ["1"])


def test_batch_declines_non_string_values() -> None:
    # A previous op left ints in the list: decline, so the per-element scalar
    # keeps its behavior on those values.
    assert get_transform("extract_year").batch([2024, "2024-01-01"], []) is None


_CFG = GoldenFlowConfig(
    transforms=[
        TransformSpec(column="d", ops=["date_iso8601"]),
        TransformSpec(column="y", ops=["extract_year"]),
    ]
)
_ROWS = {"d": ["2024-03-15", "3/15/2024", "Mar 15, 2024", None], "y": ["0000", "Jan 2, 1999", None, "x"]}


def test_transform_df_default_path_reaches_kernel(monkeypatch) -> None:
    counts = _count(monkeypatch, "parse_date_arrow", "apply_chain_arrow")
    out = goldenflow.transform_df(pl.DataFrame(_ROWS), config=_CFG).df
    assert out["d"].to_list() == ["2024-03-15"] * 3 + [None]
    assert out["y"].to_list() == [None, 1999, None, None]
    assert counts["apply_chain_arrow"] >= 1
    assert counts["parse_date_arrow"] >= 1


def test_columnar_transform_default_path_reaches_kernel(monkeypatch) -> None:
    counts = _count(monkeypatch, "parse_date_str_list")
    out = goldenflow.transform(dict(_ROWS), config=_CFG)
    assert out.columns["y"] == [None, 1999, None, None]
    assert counts["parse_date_str_list"] >= 1


def test_native_off_uses_reference(monkeypatch) -> None:
    monkeypatch.setenv("GOLDENFLOW_NATIVE", "0")
    counts = _count(monkeypatch, "parse_date_arrow", "apply_chain_arrow")
    got = get_transform("extract_year").func(pl.Series("v", ["2024-01-01", "0000"])).to_list()
    assert got == [2024, None]
    assert sum(counts.values()) == 0


def test_numeric_year_column_reaches_kernel(monkeypatch) -> None:
    """An Int64 year column used to skip the kernel (date_iso8601 formatted any
    integer as "{n}-01-01"; the others raised on the ints). It now goes to the
    kernel as its strings: one column call, the core's answer."""
    counts = _count(monkeypatch, "parse_date_arrow", "apply_chain_arrow")
    years = pl.Series("y", [1995, 95, 0, 12345, None], dtype=pl.Int64)
    assert get_transform("date_iso8601").func(years).to_list() == [
        "1995-01-01", "95", "0", "12345", None,
    ]
    assert counts == {"parse_date_arrow": 0, "apply_chain_arrow": 1}
    assert get_transform("extract_year").func(years).to_list() == [1995, None, None, None, None]
    assert counts == {"parse_date_arrow": 1, "apply_chain_arrow": 1}
