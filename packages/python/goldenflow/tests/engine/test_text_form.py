"""The canonical text form of a non-text column, and the engines agreeing on it.

A string op (goldenflow-core takes strings) reads a non-text column through its
text form. Every engine uses the same one: ``transform()`` (``_text_form`` over a
list), ``transform_df`` (``_text_series`` over a Polars Series, in the per-op
engine and the ``GOLDENFLOW_ENGINE=columnar`` path) and goldenflow-js
(``String(v)``, ``dateText``):

- a whole finite float below 2**53 is its integer string (``1995.0`` -> ``"1995"``,
  as an int column and JavaScript read it), so a float year column is a year;
- any other float is its Polars float string (``2001.5`` -> ``"2001.5"``), never
  truncated (``transform_df`` used to read it as the year 2001, and ``1e20`` as
  null);
- a datetime is ``str(datetime)`` (``"2024-01-02 03:04:05"``, a fraction only when
  non-zero), which the core's date parser reads, not Polars' ``cast(Utf8)``
  (``"2024-01-02 03:04:05.000000"``), which it does not.

Number parsers (the numeric chain) keep Polars' ``cast(Utf8)`` form in every
engine, so ``-0.0`` keeps its sign there.
"""
from __future__ import annotations

import datetime as dt
import math

import pytest

pl = pytest.importorskip("polars")

import goldenflow  # noqa: E402
from goldenflow import GoldenFlowConfig, TransformSpec  # noqa: E402
from goldenflow.core._native_loader import native_can, native_module  # noqa: E402
from goldenflow.engine.columnar import _text_form  # noqa: E402
from goldenflow.transforms._native import _text_series  # noqa: E402

NM = native_module()
needs_native = pytest.mark.skipif(
    not native_can(NM, "numeric"), reason="goldenflow-native not available"
)

FLOATS = [
    1995.0, 2001.5, None, 0.0, -0.0, -3.0, 12345.0, 1e20, 0.1, 1e-7,
    float(2**53 - 1), float(2**53), math.inf, -math.inf, math.nan,
]
DATETIMES = [
    dt.datetime(2024, 1, 2, 3, 4, 5), dt.datetime(2024, 1, 2), None,
    dt.datetime(1999, 12, 31, 23, 59, 59, 123456), dt.datetime(2000, 2, 29, 12),
    dt.datetime(1, 1, 1),
]


def test_whole_floats_read_as_integers() -> None:
    got = _text_form(FLOATS, NM)
    assert got[:7] == ["1995", "2001.5", None, "0", "0", "-3", "12345"]
    assert got[9] != "0" and got[8] == "0.1"
    assert got[10] == str(2**53 - 1)
    # 2**53 and past: not every integer is exact, so the float string stays.
    assert got[11] != str(2**53)


def test_datetimes_read_as_str() -> None:
    assert _text_form(DATETIMES, NM) == [
        "2024-01-02 03:04:05", "2024-01-02 00:00:00", None,
        "1999-12-31 23:59:59.123456", "2000-02-29 12:00:00", "0001-01-01 00:00:00",
    ]


@needs_native
@pytest.mark.parametrize("values", [FLOATS, DATETIMES], ids=["float", "datetime"])
def test_series_and_list_forms_agree(values: list) -> None:
    assert _text_series(pl.Series("c", values)).to_list() == _text_form(values, NM)


@needs_native
@pytest.mark.parametrize("unit", ["ms", "us", "ns"])
def test_datetime_units_and_zones(unit: str) -> None:
    """The vectorized naive-datetime form equals str() for every time unit (a
    Python datetime carries microseconds, so ns truncates as to_list() does),
    and an aware datetime keeps its offset."""
    values = [
        dt.datetime(1970, 1, 1), dt.datetime(2024, 1, 2, 3, 4, 5, 7), None,
        dt.datetime(2100, 12, 31, 23, 59, 59, 999999), dt.datetime(2000, 1, 1, 0, 0, 0, 123000),
    ]
    s = pl.Series("c", values).cast(pl.Datetime(unit))
    assert _text_series(s).to_list() == _text_form(s.to_list(), NM)
    aware = pl.Series("c", [dt.datetime(2024, 1, 2, tzinfo=dt.UTC)]).cast(
        pl.Datetime(unit, "UTC")
    )
    assert _text_series(aware).to_list() == ["2024-01-02 00:00:00+00:00"]


def _run(engine: str, values: list, ops: list[str], monkeypatch: pytest.MonkeyPatch):
    cfg = GoldenFlowConfig(transforms=[TransformSpec(column="c", ops=ops)])
    if engine == "transform":
        r = goldenflow.transform({"c": values}, cfg)
        out, man = r.columns["c"], r.manifest
    else:
        if engine == "columnar":
            monkeypatch.setenv("GOLDENFLOW_ENGINE", "columnar")
        else:
            monkeypatch.delenv("GOLDENFLOW_ENGINE", raising=False)
        r = goldenflow.transform_df(pl.DataFrame({"c": values}), cfg)
        out, man = r.df["c"].to_list(), r.manifest
        monkeypatch.delenv("GOLDENFLOW_ENGINE", raising=False)
    recs = [(m.transform, m.affected_rows, m.sample_before, m.sample_after) for m in man.records]
    errs = [(e.transform, e.row) for e in man.errors]
    return [None if v is None else str(v) for v in out], recs, errs


COLS = {
    "float": [1995.0, 2001.5, None, 0.0, -0.0, -3.0, 1e20, 12345.0],
    "datetime": DATETIMES,
}
OPS = [
    ["date_iso8601"], ["date_us"], ["date_eu"], ["datetime_iso8601"], ["extract_year"],
    ["strip"], ["lowercase"], ["phone_digits"], ["category_auto_correct"],
    ["initial_expand"], ["strip", "date_iso8601"], ["date_iso8601", "strip"],
    ["currency_strip"], ["fraction_to_decimal"],
]
# Number parsers read Polars' cast(Utf8) form; on a datetime column the Polars
# engine's manifest still shows that form (a number parser on dates is not a
# shape anyone configures, and this change leaves numeric chains alone).
NUMERIC = {"currency_strip", "fraction_to_decimal"}


@needs_native
@pytest.mark.parametrize("col", list(COLS))
@pytest.mark.parametrize("ops", OPS, ids=",".join)
def test_engines_agree(col: str, ops: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    if col == "datetime" and NUMERIC & set(ops):
        pytest.skip("number parser on a datetime column: pre-existing manifest form")
    values = COLS[col]
    want = _run("transform", values, ops, monkeypatch)
    assert _run("polars", values, ops, monkeypatch) == want
    assert _run("columnar", values, ops, monkeypatch) == want


# The answers, pinned: the engines agreeing on a wrong form would pass above.
PINNED = [
    ("float", "date_iso8601",
     ["1995-01-01", "2001.5", None, "0", "0", "-3", "1e+20", "12345"]),
    ("float", "date_us",
     ["01/01/1995", "2001.5", None, "0", "0", "-3", "1e+20", "12345"]),
    ("float", "strip", ["1995", "2001.5", None, "0", "0", "-3", "1e+20", "12345"]),
    ("datetime", "date_iso8601",
     ["2024-01-02", "2024-01-02", None, "1999-12-31 23:59:59.123456", "2000-02-29",
      "0001-01-01"]),
    ("datetime", "strip",
     ["2024-01-02 03:04:05", "2024-01-02 00:00:00", None, "1999-12-31 23:59:59.123456",
      "2000-02-29 12:00:00", "0001-01-01 00:00:00"]),
]


@needs_native
@pytest.mark.parametrize(("col", "op", "want"), PINNED, ids=[f"{c}-{o}" for c, o, _ in PINNED])
def test_pinned(col: str, op: str, want: list, monkeypatch: pytest.MonkeyPatch) -> None:
    for engine in ("transform", "polars", "columnar"):
        assert _run(engine, COLS[col], [op], monkeypatch)[0] == want, engine


@needs_native
@pytest.mark.parametrize("col", list(COLS))
def test_polars_engine_asks_the_kernel(col: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """transform_df's date_iso8601 on a float / datetime column is decided by
    goldenflow-core: one apply_chain_arrow call over the column's text form."""
    from goldenflow.transforms import dates

    nm = dates._dates_kernel()
    if nm is None or not hasattr(nm, "apply_chain_arrow"):
        pytest.skip("dates kernel not in this goldenflow-native build")
    calls: list[list] = []
    real = nm.apply_chain_arrow

    class Counting:
        def __getattr__(self, name):
            return getattr(nm, name)

        def apply_chain_arrow(self, arr, names):
            calls.append(arr.to_pylist())
            return real(arr, names)

    monkeypatch.setattr(dates, "_dates_kernel", lambda: Counting())
    monkeypatch.delenv("GOLDENFLOW_ENGINE", raising=False)
    cfg = GoldenFlowConfig(transforms=[TransformSpec(column="c", ops=["date_iso8601"])])
    goldenflow.transform_df(pl.DataFrame({"c": COLS[col]}), cfg)
    assert len(calls) >= 1
    assert calls[0] == _text_form(COLS[col], NM)


@needs_native
def test_numeric_chain_ops_match_native() -> None:
    """The Polars engine's static numeric-op set is native-flow's numeric chain."""
    from goldenflow.engine.transformer import NUMERIC_CHAIN_OPS
    from goldenflow.transforms import list_transforms

    native = {t.name for t in list_transforms() if NM.columnar_numeric_ready([(t.name, [])])}
    assert native == NUMERIC_CHAIN_OPS
