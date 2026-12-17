/**
 * Correlation analyzer — Pearson (numeric-numeric) and Cramer's V (categorical-categorical).
 * TypeScript port of goldencheck/baseline/correlation.py.
 * The statistics are the goldencheck-core `pearson_r` / `chi2_contingency_stat`
 * kernels (`checkKernels`): wasm when enabled, the pure-TS mirror otherwise.
 * Edge-safe: no external dependencies.
 */

import type { TabularData } from "../data.js";
import type { CorrelationEntry } from "./models.js";
import { pearsonR } from "../checkKernels.js";
import { cramersV } from "../stats.js";

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

/** Threshold for "strong" correlation. */
const STRONG_THRESHOLD = 0.7;

/** Threshold for "moderate" correlation. */
const MODERATE_THRESHOLD = 0.4;

/** Maximum number of column pairs to evaluate. */
const MAX_PAIRS = 500;

/** Minimum non-null rows required per pair. */
const MIN_ROWS = 30;

/** Maximum unique values for a string column to be treated as categorical. */
const MAX_CAT_UNIQUE = 100;

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function strength(value: number): "strong" | "moderate" | "weak" {
  const abs = Math.abs(value);
  if (abs >= STRONG_THRESHOLD) return "strong";
  if (abs >= MODERATE_THRESHOLD) return "moderate";
  return "weak";
}

function isConstant(values: Float64Array): boolean {
  for (let i = 1; i < values.length; i++) if (values[i] !== values[0]) return false;
  return true;
}

function pearsonEntry(
  data: TabularData,
  colA: string,
  colB: string,
): CorrelationEntry | null {
  // Paired non-null numeric values, written straight into the typed arrays the
  // kernel takes (no intermediate number[] copy).
  const rows = data.rows;
  const aBuf = new Float64Array(rows.length);
  const bBuf = new Float64Array(rows.length);
  let k = 0;
  for (const row of rows) {
    const aRaw = row[colA];
    const bRaw = row[colB];
    if (aRaw === null || aRaw === undefined || bRaw === null || bRaw === undefined) continue;
    const a = Number(aRaw);
    const b = Number(bRaw);
    if (!Number.isFinite(a) || !Number.isFinite(b)) continue;
    aBuf[k] = a;
    bBuf[k] = b;
    k++;
  }

  if (k < MIN_ROWS) return null;
  const aValues = aBuf.subarray(0, k);
  const bValues = bBuf.subarray(0, k);

  // Zero-variance guard (Python: `np.std(...) == 0.0 -> None`): the kernel
  // clamps an undefined r to -1, so a constant column must not reach it.
  if (isConstant(aValues) || isConstant(bValues)) return null;

  const corr = pearsonR(aValues, bValues);
  if (!Number.isFinite(corr)) return null;

  const s = strength(corr);
  if (s === "weak") return null;

  return {
    col1: colA < colB ? colA : colB,
    col2: colA < colB ? colB : colA,
    method: "pearson",
    value: Math.round(corr * 1e6) / 1e6,
    strength: s,
  };
}

/**
 * Cramer's V entry for two categorical columns, or null, exactly as Python's
 * `_cramers_v`: pairs with a null on either side are dropped, fewer than
 * `MIN_ROWS` pairs or a weak (< 0.4) value give null, the value is rounded to
 * 6 places. The drift detector reads `.value` from this too (Python's drift
 * `_compute_correlation` calls `_cramers_v`).
 */
export function cramersVEntry(
  data: TabularData,
  colA: string,
  colB: string,
): CorrelationEntry | null {
  const v = cramersVValue(data, colA, colB);
  if (v === null) return null;

  const s = strength(v);
  if (s === "weak") return null;

  return {
    col1: colA < colB ? colA : colB,
    col2: colA < colB ? colB : colA,
    method: "cramers_v",
    value: Math.round(v * 1e6) / 1e6,
    strength: s,
  };
}

/**
 * Raw (unrounded) bias-corrected Cramer's V, or null when undefined (fewer
 * than `MIN_ROWS` non-null pairs, a degenerate table), exactly as Python's
 * `_cramers_v_value`. Weak values are returned: the drift detector needs them,
 * since a strong baseline that collapses to weak is a break. The contingency
 * table is keyed by value (Map of Map), so a level equal to a column name can't
 * collide with anything (the Python pivot bug this mirrors the fix of).
 */
export function cramersVValue(
  data: TabularData,
  colA: string,
  colB: string,
): number | null {
  // Build contingency table
  const contingency = new Map<string, Map<string, number>>();
  let validCount = 0;

  for (const row of data.rows) {
    const aRaw = row[colA];
    const bRaw = row[colB];
    if (aRaw === null || aRaw === undefined || bRaw === null || bRaw === undefined) continue;
    const a = String(aRaw);
    const b = String(bRaw);

    let bMap = contingency.get(a);
    if (!bMap) {
      bMap = new Map<string, number>();
      contingency.set(a, bMap);
    }
    bMap.set(b, (bMap.get(b) ?? 0) + 1);
    validCount++;
  }

  if (validCount < MIN_ROWS) return null;

  return cramersV(contingency);
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

/**
 * Analyze pairwise correlations in the data and return reportable entries.
 *
 * - Numeric pairs: Pearson correlation.
 * - Categorical pairs: Cramer's V.
 * - Only moderate (>= 0.4) or strong (>= 0.7) correlations are reported.
 * - At most MAX_PAIRS (500) column pairs are evaluated.
 * - String columns must have nUnique < MAX_CAT_UNIQUE (100) to qualify as categorical.
 * - Each pair must have at least MIN_ROWS (30) non-null rows.
 */
export function analyzeCorrelations(data: TabularData): CorrelationEntry[] {
  // Partition columns by type
  const numericCols: string[] = [];
  const categoricalCols: string[] = [];

  for (const col of data.columns) {
    const dt = data.dtype(col);
    if (dt === "integer" || dt === "float") {
      numericCols.push(col);
    } else if (dt === "string") {
      if (data.nUnique(col) < MAX_CAT_UNIQUE) {
        categoricalCols.push(col);
      }
    }
  }

  const results: CorrelationEntry[] = [];
  let pairsEvaluated = 0;

  // --- Numeric-numeric pairs ---
  for (let i = 0; i < numericCols.length && pairsEvaluated < MAX_PAIRS; i++) {
    for (let j = i + 1; j < numericCols.length && pairsEvaluated < MAX_PAIRS; j++) {
      pairsEvaluated++;
      const entry = pearsonEntry(data, numericCols[i]!, numericCols[j]!);
      if (entry !== null) {
        results.push(entry);
      }
    }
  }

  // --- Categorical-categorical pairs ---
  for (let i = 0; i < categoricalCols.length && pairsEvaluated < MAX_PAIRS; i++) {
    for (let j = i + 1; j < categoricalCols.length && pairsEvaluated < MAX_PAIRS; j++) {
      pairsEvaluated++;
      const entry = cramersVEntry(data, categoricalCols[i]!, categoricalCols[j]!);
      if (entry !== null) {
        results.push(entry);
      }
    }
  }

  return results;
}
