"""A transform that raises is RECORDED, not raised, on every engine.

``transform_df`` (the Polars engine) has always caught a per-transform exception:
one manifest error at row -1 with ``str(exc)``, no record for that op, the column
left as it was before the op, and the run going on to the next op and the next
spec. The Polars-free ``goldenflow.transform()`` raised instead (an out-of-range
``date_shift`` raised ``OverflowError`` out of the call), and so did the opt-in
``GOLDENFLOW_ENGINE=columnar`` path of ``transform_df``. These tests hold all
three to the same columns, records and errors.

Also pinned: a fused run (two or more owned kernels in a row) whose kernel call
raises no longer escapes ``transform_df``; it goes op by op and records the
failing op like a lone op.
"""
from __future__ import annotations

import goldenflow
import polars as pl
import pytest
from goldenflow.config.schema import GoldenFlowConfig, TransformSpec
from goldenflow.core._native_loader import native_module
from goldenflow.engine import columnar

pytestmark = pytest.mark.skipif(
    native_module() is None or not columnar.native_columns_ready(native_module()),
    reason="the Polars-free columnar engine needs the goldenflow native module",
)


def _cfg(specs):
    return GoldenFlowConfig(transforms=[TransformSpec(column=c, ops=o) for c, o in specs])


def _shape(manifest):
    return (
        [(r.column, r.transform, r.affected_rows) for r in manifest.records],
        [(e.column, e.transform, e.row, e.error) for e in manifest.errors],
    )


OVERFLOW = "date value out of range"

# (data, specs, expected columns, expected records, expected errors)
CASES = [
    pytest.param(
        {"d": ["9999-12-31", "2024-01-01"]},
        [("d", ["date_shift:1"])],
        {"d": ["9999-12-31", "2024-01-01"]},
        [],
        [("d", "date_shift", -1, OVERFLOW)],
        id="lone-op",
    ),
    pytest.param(
        {"d": ["9999-12-31", "2024-01-01"]},
        [("d", ["strip", "date_shift:1", "date_iso8601"])],
        {"d": ["9999-12-31", "2024-01-01"]},
        [("d", "strip", 0), ("d", "date_iso8601", 0)],
        [("d", "date_shift", -1, OVERFLOW)],
        id="mid-chain-op-skipped-rest-run",
    ),
    pytest.param(
        {"d": ["9999-12-31"], "e": ["9999-12-31"], "n": [" a "]},
        [("d", ["date_shift:1"]), ("e", ["date_us"]), ("n", ["strip"])],
        {"d": ["9999-12-31"], "e": ["12/31/9999"], "n": ["a"]},
        [("e", "date_us", 1), ("n", "strip", 1)],
        [("d", "date_shift", -1, OVERFLOW)],
        id="later-specs-run",
    ),
    pytest.param(
        {"d": ["2000-01-01"]},
        [("d", ["date_shift:abc"])],
        {"d": ["2000-01-01"]},
        [],
        [("d", "date_shift", -1, "invalid literal for int() with base 10: 'abc'")],
        id="bad-param",
    ),
]


@pytest.mark.parametrize(("data", "specs", "cols", "records", "errors"), CASES)
def test_polars_engine_records_the_error(data, specs, cols, records, errors) -> None:
    r = goldenflow.transform_df(pl.DataFrame(data), config=_cfg(specs))
    assert r.df.to_dict(as_series=False) == cols
    assert _shape(r.manifest) == (records, errors)


@pytest.mark.parametrize(("data", "specs", "cols", "records", "errors"), CASES)
def test_public_transform_records_the_error(data, specs, cols, records, errors) -> None:
    r = goldenflow.transform({k: list(v) for k, v in data.items()}, config=_cfg(specs))
    assert r.columns == cols
    assert _shape(r.manifest) == (records, errors)


@pytest.mark.parametrize(("data", "specs", "cols", "records", "errors"), CASES)
def test_columnar_transform_df_records_the_error(
    data, specs, cols, records, errors, monkeypatch
) -> None:
    monkeypatch.setenv("GOLDENFLOW_ENGINE", "columnar")
    cfg = _cfg(specs)
    assert columnar.config_is_columnar_ready(cfg)  # the columnar path really runs
    r = goldenflow.transform_df(pl.DataFrame(data), config=cfg)
    assert r.df.to_dict(as_series=False) == cols
    assert _shape(r.manifest) == (records, errors)


def test_failing_kernel_chain_is_redone_op_by_op(monkeypatch) -> None:
    """The owned string chain is one native call; when it raises, transform()
    reruns the ops one by one so the error lands on the op that raised."""
    nm = native_module()

    class _BrokenColumn:
        def __init__(self, col):
            self._col = col

        def apply_chain(self, ops_spec):
            raise ValueError("chain broke")

        def __getattr__(self, name):
            return getattr(self._col, name)

    class _ColumnFactory:
        @staticmethod
        def from_pylist(values):
            return _BrokenColumn(nm.Column.from_pylist(values))

        def __getattr__(self, name):
            return getattr(nm.Column, name)

    class _Proxy:
        # Wraps the native module without touching it, so nothing leaks into
        # other tests in the same worker.
        Column = _ColumnFactory()

        @staticmethod
        def apply_chain_str_list(values, ops):
            if any(n == "uppercase" for n, _ in ops):
                raise ValueError("uppercase broke")
            return nm.apply_chain_str_list(values, ops)

        def __getattr__(self, name):
            return getattr(nm, name)

    monkeypatch.setattr(columnar, "native_module", lambda: _Proxy())
    r = goldenflow.transform({"s": [" ab ", "c"]}, config=_cfg([("s", ["strip", "uppercase", "lowercase"])]))
    assert r.columns["s"] == ["ab", "c"]
    assert _shape(r.manifest) == (
        [("s", "strip", 1), ("s", "lowercase", 0)],
        [("s", "uppercase", -1, "uppercase broke")],
    )


def test_fused_run_that_raises_is_recorded_not_raised() -> None:
    # strip + truncate:abc + uppercase is one fusable run; truncate's bad
    # parameter used to raise out of transform_df from the fused path.
    cfg = _cfg([("s", ["strip", "truncate:abc", "uppercase"])])
    r = goldenflow.transform_df(pl.DataFrame({"s": ["hello", "x"]}), config=cfg)
    assert r.df["s"].to_list() == ["HELLO", "X"]
    assert _shape(r.manifest) == (
        [("s", "strip", 0), ("s", "uppercase", 2)],
        [("s", "truncate", -1, "invalid literal for int() with base 10: 'abc'")],
    )


def test_date_transforms_read_a_numeric_column_through_its_string_form() -> None:
    """An integer year column goes to the kernel as its strings on both engines
    (95 is not a date to goldenflow-core, so it passes through as "95")."""
    years = [1995, 0, 95, 12345, -5, None, 2024]
    for op, want in (
        ("date_iso8601", ["1995-01-01", "0", "95", "12345", "-5", None, "2024-01-01"]),
        ("date_us", ["01/01/1995", "0", "95", "12345", "-5", None, "01/01/2024"]),
        ("extract_year", [1995, None, None, None, None, None, 2024]),
        ("date_validate", [True, False, False, False, False, None, True]),
    ):
        cfg = _cfg([("y", [op])])
        df_out = goldenflow.transform_df(pl.DataFrame({"y": years}), config=cfg)
        col_out = goldenflow.transform({"y": list(years)}, config=cfg)
        assert df_out.df["y"].to_list() == want, op
        assert col_out.columns["y"] == want, op
        assert df_out.manifest.errors == [] and col_out.manifest.errors == [], op
