/**
 * checkKernels.ts — one entry point per check kernel, for the freshness,
 * sequence-detection, age-validation and correlation checks.
 *
 * The Rust `goldencheck-core` kernel is the owner of each computation
 * (`date_freshness`, `sequence_analysis`, `age_mismatch`, `pearson_r`,
 * `chi2_contingency_stat`). When the wasm backend is registered
 * (`enableGoldencheckWasm()` from `goldencheck/core/wasm`) these functions call
 * it, one call per column (or column pair), never one per value. Otherwise they
 * run the pure-TS fallback below, a line-for-line mirror of the Rust kernel.
 * `tests/parity/check-kernels.parity.test.ts` proves kernel == Python reference
 * on the committed vectors and that both TS paths agree.
 *
 * Edge-safe: no `node:` imports, and only a registry lookup (no wasm bytes).
 */
import { getGoldencheckWasmBackend } from "./goldencheckWasmBackend.js";

/** `date_freshness`: strict `> now` count and the max, over non-null values. */
export interface FreshStats {
  futureCount: number;
  maxEpoch: number;
}

/** `sequence_analysis`: order-preserving gap signals of an integer column. */
export interface SeqStats {
  nDiffs: number;
  unitDiffCount: number;
  positiveDiffCount: number;
  isSorted: boolean;
  min: number;
  max: number;
  presentSize: number;
  gapCount: number;
  /** First 10 missing values, ascending (empty when no gaps are flagged). */
  gapSample: number[];
}

/** `age_mismatch`: rows whose age is more than two years off the DOB. */
export interface AgeStats {
  mismatchCount: number;
  /** First 5 mismatch row indices, ascending. */
  sampleIndices: number[];
}

// ── pure-TS fallbacks (mirror goldencheck-core) ──────────────────────────────

/** Mirror of `freshness.rs::scan`. `epochMs[i]` is NaN for null. */
export function dateFreshnessTs(epochMs: Float64Array, nowMs: number): FreshStats | null {
  let futureCount = 0;
  let maxEpoch: number | null = null;
  for (let i = 0; i < epochMs.length; i++) {
    const v = epochMs[i]!;
    if (Number.isNaN(v)) continue;
    if (v > nowMs) futureCount++;
    if (maxEpoch === null || v > maxEpoch) maxEpoch = v;
  }
  return maxEpoch === null ? null : { futureCount, maxEpoch };
}

/** Mirror of `sequence.rs::sequence_analysis_slice`. */
export function sequenceAnalysisTs(vals: Float64Array): SeqStats | null {
  const n = vals.length;
  if (n < 2) return null;
  let unitDiffCount = 0;
  let positiveDiffCount = 0;
  let isSorted = true;
  let min = vals[0]!;
  let max = vals[0]!;
  const present = new Set<number>([vals[0]!]);
  for (let i = 1; i < n; i++) {
    const prev = vals[i - 1]!;
    const cur = vals[i]!;
    const d = cur - prev;
    if (d === 1) unitDiffCount++;
    if (d > 0) positiveDiffCount++;
    if (cur < prev) isSorted = false;
    if (cur < min) min = cur;
    if (cur > max) max = cur;
    present.add(cur);
  }
  const presentSize = present.size;
  const span = max - min + 1;
  let gapCount = 0;
  const gapSample: number[] = [];
  if (span > n) {
    // Every distinct value lies in [min, max]: the missing count is arithmetic,
    // and the sample stops at 10 so a huge span never scans the whole range.
    gapCount = span - presentSize;
    // (Safe-integer guard: past 2^53, `v++` stops advancing.)
    for (let v = min; v <= max && gapSample.length < 10 && Number.isSafeInteger(v); v++) {
      if (!present.has(v)) gapSample.push(v);
    }
  }
  return {
    nDiffs: n - 1,
    unitDiffCount,
    positiveDiffCount,
    isSorted,
    min,
    max,
    presentSize,
    gapCount,
    gapSample,
  };
}

/** Mirror of `age.rs::scan`. A row counts only when `valid[i]` is 1. */
export function ageMismatchTs(
  actual: Float64Array,
  dobDays: Int32Array,
  valid: Uint8Array,
  refEpochDays: number,
): AgeStats {
  let mismatchCount = 0;
  const sampleIndices: number[] = [];
  for (let i = 0; i < actual.length; i++) {
    if (!valid[i]) continue;
    const expected = (refEpochDays - dobDays[i]!) / 365.25;
    const diff = Math.abs(actual[i]! - expected);
    // Polars orders NaN above everything, so a NaN diff is a mismatch.
    if (Number.isNaN(diff) || diff > 2.0) {
      mismatchCount++;
      if (sampleIndices.length < 5) sampleIndices.push(i);
    }
  }
  return { mismatchCount, sampleIndices };
}

/** Mirror of `correlation.rs::pearson_r_slice` (scipy `pearsonr[0]`, clamped). */
export function pearsonRTs(x: Float64Array, y: Float64Array): number {
  const n = x.length;
  if (n === 0 || n !== y.length) return NaN;
  let meanX = 0;
  let meanY = 0;
  for (let i = 0; i < n; i++) {
    meanX += x[i]!;
    meanY += y[i]!;
  }
  meanX /= n;
  meanY /= n;
  let sxy = 0;
  let sxx = 0;
  let syy = 0;
  for (let i = 0; i < n; i++) {
    const dx = x[i]! - meanX;
    const dy = y[i]! - meanY;
    sxy += dx * dy;
    sxx += dx * dx;
    syy += dy * dy;
  }
  const r = sxy / Math.sqrt(sxx * syy);
  // Rust `f64::max/min` ignore a NaN operand, so a NaN r clamps to -1.0 there.
  if (Number.isNaN(r)) return -1;
  return Math.min(Math.max(r, -1), 1);
}

/** Mirror of `correlation.rs::chi2_contingency_stat` (Yates for 2x2 only). */
export function chi2ContingencyStatTs(values: Float64Array, nrows: number, ncols: number): number {
  if (nrows === 0 || ncols === 0 || values.length !== nrows * ncols) return NaN;
  const rowSums = new Float64Array(nrows);
  const colSums = new Float64Array(ncols);
  let total = 0;
  for (let i = 0; i < nrows; i++) {
    for (let j = 0; j < ncols; j++) {
      const v = values[i * ncols + j]!;
      rowSums[i] = rowSums[i]! + v;
      colSums[j] = colSums[j]! + v;
      total += v;
    }
  }
  const yates = nrows === 2 && ncols === 2;
  let chi2 = 0;
  for (let i = 0; i < nrows; i++) {
    for (let j = 0; j < ncols; j++) {
      const obs = values[i * ncols + j]!;
      const exp = (rowSums[i]! * colSums[j]!) / total;
      const diff = Math.abs(obs - exp);
      const residual = yates ? Math.max(diff - 0.5, 0) : diff;
      chi2 += (residual * residual) / exp;
    }
  }
  return chi2;
}

// ── dispatch: the Rust kernel when registered, else the fallback ─────────────

export function dateFreshness(epochMs: Float64Array, nowMs: number): FreshStats | null {
  const backend = getGoldencheckWasmBackend();
  return backend ? backend.dateFreshness(epochMs, nowMs) : dateFreshnessTs(epochMs, nowMs);
}

export function sequenceAnalysis(vals: Float64Array): SeqStats | null {
  const backend = getGoldencheckWasmBackend();
  return backend ? backend.sequenceAnalysis(vals) : sequenceAnalysisTs(vals);
}

export function ageMismatch(
  actual: Float64Array,
  dobDays: Int32Array,
  valid: Uint8Array,
  refEpochDays: number,
): AgeStats {
  const backend = getGoldencheckWasmBackend();
  return backend
    ? backend.ageMismatch(actual, dobDays, valid, refEpochDays)
    : ageMismatchTs(actual, dobDays, valid, refEpochDays);
}

export function pearsonR(x: Float64Array, y: Float64Array): number {
  const backend = getGoldencheckWasmBackend();
  return backend ? backend.pearsonR(x, y) : pearsonRTs(x, y);
}

export function chi2ContingencyStat(values: Float64Array, nrows: number, ncols: number): number {
  const backend = getGoldencheckWasmBackend();
  return backend
    ? backend.chi2ContingencyStat(values, nrows, ncols)
    : chi2ContingencyStatTs(values, nrows, ncols);
}
