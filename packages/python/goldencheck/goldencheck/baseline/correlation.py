"""Correlation analyzer — Pearson (numeric-numeric) and Cramer's V (categorical-categorical).

**Polars-accelerator-only (declined from the seam eviction, R4).** The core is a
``group_by([a, b]).agg(pl.len()).pivot(on=b, index=a, values=...)`` plus a hard ``numpy``
dependency (``.to_numpy()``; the Pearson r + chi-squared statistics are owned now,
no scipy) -- a ``group_by().agg()`` + real
``.pivot()`` the ``Frame``/``Column`` seam does not model. It is NOT routed through the seam; it stays
import-safe for the goldencheck import gate (lazy ``pl``; ``baseline`` is imported lazily) but requires
Polars (and the ``[baseline]`` numpy extra) at runtime. See
``docs/superpowers/specs/2026-07-09-goldencheck-relation-ports-r4-decline.md``.
"""
from __future__ import annotations

import itertools
import logging
from typing import TYPE_CHECKING

try:
    import numpy as np
except ImportError as _err:  # pragma: no cover
    raise ImportError(
        "numpy is required for deep-profiling baseline. "
        "Install it with: pip install 'goldencheck[baseline]'"
    ) from _err

from goldencheck._polars_lazy import pl
from goldencheck.baseline._owned_stats import (
    chi2_contingency_stat as _owned_chi2_contingency_stat,
)
from goldencheck.baseline._owned_stats import (
    pearson_r as _owned_pearson_r,
)
from goldencheck.baseline.models import CorrelationEntry
from goldencheck.core._native_loader import native_enabled, native_module

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

__all__ = ["analyze_correlations", "_cramers_v", "_cramers_v_value"]

# Threshold constants
_STRONG_THRESHOLD = 0.7
_MODERATE_THRESHOLD = 0.4

# Maximum number of column pairs to evaluate (prevents O(n²) blowup on wide datasets)
_MAX_PAIRS = 500

# Minimum non-null rows required per pair
_MIN_ROWS = 30

# Maximum unique values for a string column to be treated as categorical
_MAX_CAT_UNIQUE = 100


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _strength(value: float) -> str:
    """Classify absolute correlation value into 'strong', 'moderate', or 'weak'."""
    abs_val = abs(value)
    if abs_val >= _STRONG_THRESHOLD:
        return "strong"
    if abs_val >= _MODERATE_THRESHOLD:
        return "moderate"
    return "weak"


def _pearson_entry(df: pl.DataFrame, col_a: str, col_b: str) -> CorrelationEntry | None:
    """Compute Pearson correlation between two numeric columns, or return None."""
    sub = df.select([col_a, col_b]).drop_nulls()
    if len(sub) < _MIN_ROWS:
        return None

    a_vals = sub[col_a].to_numpy()
    b_vals = sub[col_b].to_numpy()

    # Guard against zero-variance columns (pearsonr would raise or return NaN)
    if np.std(a_vals) == 0.0 or np.std(b_vals) == 0.0:
        return None

    # Owned Pearson r (W4 Flip): the native kernel when available, else the pure
    # `_owned_stats` mirror -- no scipy. Both reproduce `scipy.stats.pearsonr[0]`
    # to float epsilon (the emitted value is `round(corr, 6)`, so identical).
    corr: float | None = None
    if native_enabled("pearson_r"):
        try:
            import pyarrow as pa

            # Cast to float64 -- the kernel downcasts to Float64Array (numeric
            # columns may arrive as int dtype). Mirrors the benford kernel path.
            xa = pa.array(np.asarray(a_vals, dtype=np.float64))
            ya = pa.array(np.asarray(b_vals, dtype=np.float64))
            corr = float(native_module().pearson_r(xa, ya))
        except BaseException:  # noqa: BLE001 - swallow even PyO3 PanicException, fall back to pure
            logger.debug("native pearson_r failed; using owned pure", exc_info=True)
            corr = None
    if corr is None:
        corr = _owned_pearson_r(
            np.asarray(a_vals, dtype=np.float64).tolist(),
            np.asarray(b_vals, dtype=np.float64).tolist(),
        )
    if not np.isfinite(corr):
        return None

    strength = _strength(corr)
    if strength == "weak":
        return None

    return CorrelationEntry(
        columns=sorted([col_a, col_b]),
        measure="pearson",
        value=round(float(corr), 6),
        strength=strength,
        note=None,
    )


def _cramers_v_value(df: pl.DataFrame, col_a: str, col_b: str) -> float | None:
    """Raw (unrounded) bias-corrected Cramer's V, or None when undefined.

    None means "not computable" (fewer than ``_MIN_ROWS`` pairs, a degenerate
    table, a non-finite statistic) -- never "weak". The drift detector needs the
    weak values too: a strong baseline that collapses to weak is a break.
    """
    # Fixed internal names, so neither a column name nor a category value can
    # collide with the index or count column of the contingency table.
    sub = df.select([pl.col(col_a).alias("a"), pl.col(col_b).alias("b")]).drop_nulls()
    if len(sub) < _MIN_ROWS:
        return None

    # Contingency table from (a, b) group counts, scattered into a dense matrix.
    # Not a `pivot(on=b, index=a)`: pivot turns the b VALUES into column names,
    # so a b value equal to the index column's name collided with it and the
    # category was silently dropped (or the pivot failed). chi2 is invariant
    # under row/column permutation, so first-seen ordering is fine.
    try:
        counts = sub.group_by(["a", "b"]).agg(pl.len().alias("n"))
    except Exception as exc:
        logger.debug("Contingency table failed for (%s, %s): %s", col_a, col_b, exc)
        return None
    a_keys = counts["a"].to_list()
    b_keys = counts["b"].to_list()
    a_idx: dict[object, int] = {}
    b_idx: dict[object, int] = {}
    for v in a_keys:
        a_idx.setdefault(v, len(a_idx))
    for v in b_keys:
        b_idx.setdefault(v, len(b_idx))
    if len(a_idx) < 2 or len(b_idx) < 2:
        return None
    matrix = np.zeros((len(a_idx), len(b_idx)), dtype=np.float64)
    for av, bv, n_ab in zip(a_keys, b_keys, counts["n"].to_list()):
        matrix[a_idx[av], b_idx[bv]] = n_ab

    # Owned chi-squared statistic (W4 Flip): native kernel when available, else
    # the pure `_owned_stats` mirror -- no scipy. Both reproduce
    # `scipy.stats.chi2_contingency(matrix)[0]` (default Yates for 2x2) to float
    # epsilon; only the statistic is used (Cramer's V), never scipy's p-value.
    nrows_m, ncols_m = matrix.shape[0], matrix.shape[1]
    flat = matrix.astype(np.float64).flatten().tolist()
    chi2: float | None = None
    if native_enabled("chi2_contingency"):
        try:
            chi2 = float(native_module().chi2_contingency_stat(flat, nrows_m, ncols_m))
        except BaseException:  # noqa: BLE001 - swallow even PyO3 PanicException, fall back to pure
            logger.debug("native chi2_contingency failed; using owned pure", exc_info=True)
            chi2 = None
    if chi2 is None:
        chi2 = _owned_chi2_contingency_stat(flat, nrows_m, ncols_m)
    if not np.isfinite(chi2):
        return None

    n = int(matrix.sum())
    if n == 0:
        return None

    # Cramer's V formula with bias correction (Bergsma & Wicher, 2013)
    r, k = matrix.shape
    phi2 = chi2 / n
    phi2_corr = max(0.0, phi2 - (k - 1) * (r - 1) / (n - 1))
    r_corr = r - (r - 1) ** 2 / (n - 1)
    k_corr = k - (k - 1) ** 2 / (n - 1)
    denom = min(k_corr - 1, r_corr - 1)
    if denom <= 0:
        return None

    v = float(np.sqrt(phi2_corr / denom))
    if not np.isfinite(v):
        return None
    return v


def _cramers_v(df: pl.DataFrame, col_a: str, col_b: str) -> CorrelationEntry | None:
    """Compute Cramer's V between two categorical columns, or return None.

    None when undefined or weak (< 0.4). Exposed at module level for the drift
    detector, which reads the raw value via ``_cramers_v_value``.
    """
    v = _cramers_v_value(df, col_a, col_b)
    if v is None:
        return None

    strength = _strength(v)
    if strength == "weak":
        return None

    return CorrelationEntry(
        columns=sorted([col_a, col_b]),
        measure="cramers_v",
        value=round(v, 6),
        strength=strength,
        note=None,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def analyze_correlations(df: pl.DataFrame) -> list[CorrelationEntry]:
    """Analyze pairwise correlations in *df* and return reportable entries.

    - Numeric pairs: Pearson correlation via the owned `_owned_stats.pearson_r`.
    - Categorical pairs: Cramer's V via the owned `_owned_stats.chi2_contingency_stat`.
    - Only moderate (>=0.4) or strong (>=0.7) correlations are reported.
    - At most _MAX_PAIRS column pairs are evaluated to prevent O(n²) blowup.
    - String columns must have n_unique < _MAX_CAT_UNIQUE to qualify as categorical.
    - Each pair must have at least _MIN_ROWS non-null rows.
    """
    # Partition columns by type
    # TODO(W-path): route via dtype_category
    numeric_cols: list[str] = [
        c for c in df.columns if df[c].dtype in (pl.Float32, pl.Float64, pl.Int8, pl.Int16,
                                                  pl.Int32, pl.Int64, pl.UInt8, pl.UInt16,
                                                  pl.UInt32, pl.UInt64)
    ]
    categorical_cols: list[str] = [
        c for c in df.columns
        if df[c].dtype in (pl.Utf8, pl.String, pl.Categorical)
        and df[c].n_unique() < _MAX_CAT_UNIQUE
    ]

    results: list[CorrelationEntry] = []

    # --- Numeric-numeric pairs ---
    num_pairs = list(itertools.combinations(numeric_cols, 2))
    for col_a, col_b in num_pairs[:_MAX_PAIRS]:
        entry = _pearson_entry(df, col_a, col_b)
        if entry is not None:
            results.append(entry)

    # --- Categorical-categorical pairs ---
    num_evaluated = min(len(num_pairs), _MAX_PAIRS)
    remaining_budget = _MAX_PAIRS - num_evaluated
    if remaining_budget > 0:
        cat_pairs = list(itertools.combinations(categorical_cols, 2))
        for col_a, col_b in cat_pairs[:remaining_budget]:
            entry = _cramers_v(df, col_a, col_b)
            if entry is not None:
                results.append(entry)

    return results
