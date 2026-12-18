"""Route the auto-config column-exclusion decision through ``autoconfig-core``.

Migration M6 of ``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``:
which columns the six GoldenCheck preflight detectors take out of the candidate
pool (audit timestamps, system hashes, lifecycle flags, free-text notes,
foreign-system IDs, sentinel values), after the force-include / force-exclude
overrides, is owned by the Rust core (``autoconfig-core/src/exclusions.rs``,
``decide_exclusions``).

Boundary (design doc section 3): JSON in, JSON out, nothing bulk. The host
measures, the core decides. Per column the host measures the detector profile
(``quality_exclusions.ColumnProfile``) and the first ``sample_size`` non-null
values as ``str(v)``; the first call returns the columns that reach a detector,
so only those are measured, as before. Source-correlated exclusions (#858) read
the frame and stay with the caller, folded into ``force_exclude``.

:func:`decide_exclusions_pure` is the pure-Python reference for the same JSON
contract, built on the ``quality_exclusions`` detectors. It runs when the native
kernel is off (``GOLDENMATCH_NATIVE=0``, an older wheel) and emits the golden
vectors the Rust and TS surfaces replay (``scripts/emit_exclusions_core_vectors.py``).
``tests/test_autoconfig_exclusions_core_parity.py`` holds the two equal.
"""
from __future__ import annotations

import json
import math
from typing import Any

_SYMBOL = "autoconfig_decide_exclusions"
# One `need` (the columns to measure), then the decision.
_MAX_ROUNDS = 3


def _kernel() -> Any | None:
    from goldenmatch.core._native_loader import native_enabled, native_module

    if not native_enabled("autoconfig", _SYMBOL):
        return None
    return getattr(native_module(), _SYMBOL, None)


# ── Host measurement ────────────────────────────────────────────────────────

def measure_column(
    df: Any, col: str, total_rows: int, *, is_polars: bool, sample_size: int,
) -> dict[str, Any]:
    """The detector profile and head sample for one column, as the core reads them."""
    from goldenmatch.core.quality_exclusions import (
        _build_column_profile,
        _build_column_profile_seam,
        _sample_non_null_seam,
        _sample_non_null_values,
    )

    if is_polars:
        series = df[col]
        profile = _build_column_profile(series, total_rows)
        sampled = _sample_non_null_values(series, sample_size=sample_size)
    else:
        column = df.column(col)
        profile = _build_column_profile_seam(column, total_rows)
        sampled = _sample_non_null_seam(column, sample_size=sample_size)
    return {
        "cardinality_ratio": float(profile.cardinality_ratio),
        "null_rate": float(profile.null_rate),
        "distinct_count": int(profile.distinct_count),
        "dtype": profile.dtype,
        "mean_string_length": (
            None if profile.mean_string_length is None
            else float(profile.mean_string_length)
        ),
        "sample": [str(v) for v in sampled if v is not None],
    }


# ── Pure-Python reference (the same contract as the Rust core) ──────────────

def _scanned(inp: dict[str, Any]) -> list[str]:
    skip = set(inp["skip"])
    inc = set(inp["force_include"])
    exc = set(inp["force_exclude"])
    return [c for c in inp["columns"] if c not in skip and c not in inc and c not in exc]


def decide_exclusions_pure(inp: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.core.quality_exclusions import _DETECTORS, ColumnProfile

    measured = inp["measured"]
    need = [c for c in _scanned(inp) if c not in measured]
    if need:
        return {"kind": "need", "measure": need}
    skip = set(inp["skip"])
    inc = set(inp["force_include"])
    exc = set(inp["force_exclude"])
    out: list[dict[str, Any]] = []
    for col in inp["columns"]:
        if col in skip or col in inc:
            continue
        if col in exc:
            out.append({
                "column": col,
                "detector": "user_force_exclude",
                "reason": "caller-supplied force-exclude (config.quality.autoconfig_force_exclude)",
                "evidence": {},
            })
            continue
        m = measured[col]
        profile = ColumnProfile(
            cardinality_ratio=m["cardinality_ratio"],
            null_rate=m["null_rate"],
            distinct_count=m["distinct_count"],
            dtype=m["dtype"],
            mean_string_length=m["mean_string_length"],
        )
        for detector in _DETECTORS:
            hit = detector(col, m["sample"], profile)
            if hit is not None:
                out.append({
                    "column": hit.column,
                    "detector": hit.detector,
                    "reason": hit.reason,
                    # The wire shape: tuples become lists, as through the core.
                    "evidence": json.loads(json.dumps(hit.evidence)),
                })
                break
    return {"kind": "decided", "excluded": out}


# ── Router ──────────────────────────────────────────────────────────────────

def _finite(m: dict[str, Any]) -> bool:
    vals = [m["cardinality_ratio"], m["null_rate"], m["mean_string_length"]]
    return all(v is None or math.isfinite(v) for v in vals)


def decide_exclusions(inp: dict[str, Any]) -> dict[str, Any]:
    """One ``decide_exclusions`` call: the core when the wheel has it, else the
    pure-Python reference. A value that cannot cross as JSON takes the reference."""
    kernel = _kernel()
    if kernel is not None and all(_finite(m) for m in inp["measured"].values()):
        try:
            payload = json.dumps(inp, allow_nan=False)
        except ValueError:
            payload = None
        if payload is not None:
            return json.loads(kernel(payload))
    return decide_exclusions_pure(inp)


def resolve_exclusions(
    df: Any,
    *,
    force_exclude: list[str] | None = None,
    force_include: list[str] | None = None,
    sample_size: int = 1000,
    skip_columns: set[str] | None = None,
) -> list[Any]:
    """Run ``decide_exclusions`` to a decision, measuring each column the core
    asks for. Returns ``quality_exclusions.ExcludedColumn`` in frame order."""
    from goldenmatch.core.frame import is_polars_dataframe, to_frame
    from goldenmatch.core.quality_exclusions import ExcludedColumn

    is_polars = is_polars_dataframe(df)
    if is_polars:
        frame, columns, total_rows = df, list(df.columns), df.height
    else:
        frame = to_frame(df)
        columns, total_rows = list(frame.columns), frame.height

    inp: dict[str, Any] = {
        "columns": columns,
        "skip": sorted(skip_columns or ()),
        "force_exclude": list(dict.fromkeys(force_exclude or [])),
        "force_include": list(dict.fromkeys(force_include or [])),
        "measured": {},
    }
    for _ in range(_MAX_ROUNDS):
        out = decide_exclusions(inp)
        if out["kind"] == "decided":
            return [
                ExcludedColumn(
                    column=e["column"], detector=e["detector"],
                    reason=e["reason"], evidence=e["evidence"],
                )
                for e in out["excluded"]
            ]
        for col in out["measure"]:
            inp["measured"][col] = measure_column(
                frame, col, total_rows, is_polars=is_polars, sample_size=sample_size,
            )
    raise RuntimeError("autoconfig decide_exclusions did not settle")
