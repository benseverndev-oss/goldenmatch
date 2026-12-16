/**
 * Correlation analyzer — Pearson (numeric-numeric) and Cramer's V (categorical-categorical).
 * TypeScript port of goldencheck/baseline/correlation.py.
 * The statistics are the goldencheck-core `pearson_r` / `chi2_contingency_stat`
 * kernels (`checkKernels`): wasm when enabled, the pure-TS mirror otherwise.
 * Edge-safe: no external dependencies.
 */

import type { TabularData } from "../data.js";
import type { CorrelationEntry } from "./models.js";
import { pearsonR, chi2ContingencyStat } from "../checkKernels.js";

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

/**
 * Bias-corrected Cramer's V (Bergsma & Wicher 2013) over a contingency table,
 * exactly as Python's `_cramers_v`: chi2 from the `chi2_contingency_stat`
 * kernel (Yates for 2x2), then the bias correction. Null when undefined.
 */
function cramersV(
  contingency: ReadonlyMap<string, ReadonlyMap<string, number>>,
  n: number,
): number | null {
  const rowKeys = [...contingency.keys()];
  const colKeys: string[] = [];
  const colIndex = new Map<string, number>();
  for (const row of contingency.values()) {
    for (const ck of row.keys()) {
      if (!colIndex.has(ck)) {
        colIndex.set(ck, colKeys.length);
        colKeys.push(ck);
      }
    }
  }
  const r = rowKeys.length;
  const k = colKeys.length;
  if (r < 2 || k < 2) return null;

  const matrix = new Float64Array(r * k);
  rowKeys.forEach((rk, i) => {
    for (const [ck, cnt] of contingency.get(rk)!) matrix[i * k + colIndex.get(ck)!] = cnt;
  });
  const chi2 = chi2ContingencyStat(matrix, r, k);
  if (!Number.isFinite(chi2) || n === 0) return null;

  const phi2 = chi2 / n;
  const phi2Corr = Math.max(0, phi2 - ((k - 1) * (r - 1)) / (n - 1));
  const rCorr = r - (r - 1) ** 2 / (n - 1);
  const kCorr = k - (k - 1) ** 2 / (n - 1);
  const denom = Math.min(kCorr - 1, rCorr - 1);
  if (denom <= 0) return null;
  const v = Math.sqrt(phi2Corr / denom);
  return Number.isFinite(v) ? v : null;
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

function cramersVEntry(
  data: TabularData,
  colA: string,
  colB: string,
): CorrelationEntry | null {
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

  const v = cramersV(contingency, validCount);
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
