"""Byte-parity gate for the owned date kernel over the shared corpus.

Parametrizes over ``tests/parity/dates_corpus.jsonl`` -- the SAME file (committed
byte-for-byte in both the Python and TS packages; CI's ``goldenflow_wasm`` corpus
sync-check enforces they stay identical). Each row's ``iso``/``us``/``eu``/
``datetime`` are the expected outputs of the four owned string transforms.

This asserts the pure-Python scalars reproduce the corpus. The TS side asserts the
same corpus in ``tests/parity/dates.parity.test.ts``, and the WASM (built from
``goldenflow_core::dates``) is proven equal to pure-TS in the fused-chain parity
lane -- so one committed oracle pins all three surfaces to the same bytes.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from goldenflow.transforms.dates import (
    _age_from_dob_factory,
    _date_eu_py,
    _date_iso8601_py,
    _date_shift_scalar,
    _date_us_py,
    _date_validate_py,
    _datetime_iso8601_py,
    _extract_day_of_week_py,
    _extract_day_py,
    _extract_month_py,
    _extract_quarter_py,
    _extract_year_py,
)

_CORPUS = Path(__file__).parent.parent / "parity" / "dates_corpus.jsonl"


def _load() -> list[dict]:
    with _CORPUS.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


_ROWS = _load()
_FIELD_FN = {
    "iso": _date_iso8601_py,
    "us": _date_us_py,
    "eu": _date_eu_py,
    "datetime": _datetime_iso8601_py,
    # The derived transforms (one value each; TS asserts the same fields).
    "year": _extract_year_py,
    "month": _extract_month_py,
    "day": _extract_day_py,
    "quarter": _extract_quarter_py,
    "dow": _extract_day_of_week_py,
    "valid": _date_validate_py,
    "shift_45": lambda v: _date_shift_scalar(v, 45),
    "age_2024_06_15": _age_from_dob_factory(["2024-06-15"]),
}


@pytest.mark.parametrize("row", _ROWS, ids=[r["input"] or "<empty>" for r in _ROWS])
def test_date_scalars_match_corpus(row: dict) -> None:
    for field, fn in _FIELD_FN.items():
        assert fn(row["input"]) == row[field], f"{field} mismatch for {row['input']!r}"


def test_corpus_nonempty() -> None:
    # Guard against an empty/mis-pathed fixture silently passing the parametrize.
    assert len(_ROWS) >= 30


# The Polars series path WITHOUT the kernel (GOLDENFLOW_NATIVE=0, or no native
# build): its vectorized shortcuts must give the corpus bytes too. Each input is
# run alone (a one-value column, so a year-only input takes the whole-column
# year shortcut in date_iso8601 / date_parse) and as one whole-corpus column.
# The corpus is goldenflow-core's output, so this holds the fallback to the owner.
# Found by a differential over edge strings (Unicode digits in the year shortcut).
_SERIES = {
    "date_iso8601": ("iso", []),
    "date_parse": ("iso", []),
    "date_us": ("us", []),
    "date_eu": ("eu", []),
    "datetime_iso8601": ("datetime", []),
    "extract_year": ("year", []),
    "extract_month": ("month", []),
    "extract_day": ("day", []),
    "extract_quarter": ("quarter", []),
    "extract_day_of_week": ("dow", []),
    "date_validate": ("valid", []),
    "date_shift": ("shift_45", [45]),
    "age_from_dob": ("age_2024_06_15", ["2024-06-15"]),
}


@pytest.mark.parametrize("name", sorted(_SERIES))
def test_fallback_series_path_matches_corpus(name: str, monkeypatch) -> None:
    import polars as pl
    from goldenflow.transforms import get_transform

    monkeypatch.setenv("GOLDENFLOW_NATIVE", "0")
    field, params = _SERIES[name]
    fn = get_transform(name).func
    want = [r[field] for r in _ROWS]
    inputs = [r["input"] for r in _ROWS]
    alone = [fn(pl.Series("v", [v], dtype=pl.Utf8), *params).to_list()[0] for v in inputs]
    assert {v: g for v, g, w in zip(inputs, alone, want) if g != w} == {}
    whole = fn(pl.Series("v", inputs, dtype=pl.Utf8), *params).to_list()
    assert whole == want


def test_year_shortcut_is_ascii_digits_only(monkeypatch) -> None:
    import polars as pl
    from goldenflow.transforms import get_transform

    monkeypatch.setenv("GOLDENFLOW_NATIVE", "0")
    col = ["1995", "1\u0669\u0669\u0665", "2\uff10\uff12\uff14", " 2024\u3000"]
    got = get_transform("date_iso8601").func(pl.Series("v", col)).to_list()
    assert got == ["1995-01-01", "1\u0669\u0669\u0665", "2\uff10\uff12\uff14", "2024-01-01"]
