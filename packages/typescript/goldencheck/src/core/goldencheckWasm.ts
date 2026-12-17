/**
 * goldencheckWasm.ts — synchronous, edge-safe loader for the goldencheck-core
 * deep-profiling kernels (composite-key / functional-dependency mining, Benford,
 * near-duplicate clustering), compiled to wasm.
 *
 * This is the SAME code the Python `goldencheck-native` wheel and the Rust core
 * run, so the outputs are byte-identical across Python / Rust / TS — proven by
 * the shared golden vector (`tests/parity/goldencheck-wasm.parity.test.ts` reads
 * the fixture generated from the kernel; `goldencheck-core/tests/golden.rs`
 * checks the same one). `enableGoldencheckWasm()` reroutes the checks and
 * relations off their hand-written TS re-implementations onto this one core.
 * The batteries `goldencheck` entry (src/index.ts) calls it at import, so it is
 * the default there; `goldencheck/core` stays wasm-free and this subpath is its
 * opt-in.
 *
 * Edge-safe: no `node:*`. The wasm is inlined as base64 and instantiated
 * synchronously via wasm-bindgen's `initSync` (browsers / Workers / Node). JSON
 * crosses the boundary (columnar inputs don't fit typed arrays cleanly).
 */
import {
  initSync,
  gc_composite_key_search,
  gc_discover_functional_dependencies,
  gc_discover_approximate_fds,
  gc_functional_dependency_holds,
  gc_fd_violation_rows,
  gc_benford_leading_digits,
  gc_near_duplicate_clusters,
  gc_date_freshness,
  gc_sequence_analysis,
  gc_age_mismatch,
  gc_pearson_r,
  gc_chi2_contingency_stat,
  gc_dc_row_evidence,
  gc_dc_pair_evidence,
} from "./_wasm/goldencheckWasmBindings.js";
import { GOLDENCHECK_WASM_BASE64 } from "./_wasm/goldencheckWasmBytes.js";
import {
  setGoldencheckWasmBackend,
  disableGoldencheckWasm,
  type WasmColumn,
  type DcKernelArgs,
} from "./goldencheckWasmBackend.js";
import type { AgeStats, FreshStats, SeqStats } from "./checkKernels.js";

// ── one-time synchronous wasm init (edge-safe: atob, no fs/fetch) ────────────

let initialized = false;

function base64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64); // browsers, Workers, Node >= 18 — edge-safe
  const len = bin.length;
  const bytes = new Uint8Array(len);
  for (let i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function ensureInit(): void {
  if (initialized) return;
  initSync({ module: base64ToBytes(GOLDENCHECK_WASM_BASE64) });
  initialized = true;
}

// ── typed wrappers (JSON boundary hidden) ────────────────────────────────────

/** Strict single-column FDs `(detIdx, depIdx)` among `columns`. */
export function discoverFunctionalDependencies(
  columns: readonly WasmColumn[],
): Array<[number, number]> {
  ensureInit();
  return JSON.parse(gc_discover_functional_dependencies(JSON.stringify(columns)));
}

/** Approximate FDs `(detIdx, depIdx, nViolations)` at `minConfidence`. */
export function discoverApproximateFds(
  columns: readonly WasmColumn[],
  minConfidence: number,
): Array<[number, number, number]> {
  ensureInit();
  return JSON.parse(gc_discover_approximate_fds(JSON.stringify(columns), minConfidence));
}

/** Whether `lhs -> rhs` holds. */
export function functionalDependencyHolds(lhs: WasmColumn, rhs: WasmColumn): boolean {
  ensureInit();
  return JSON.parse(
    gc_functional_dependency_holds(JSON.stringify(lhs), JSON.stringify(rhs)),
  );
}

/** Row indices where `dep` deviates from its per-`det`-group mode. */
export function fdViolationRows(det: WasmColumn, dep: WasmColumn): number[] {
  ensureInit();
  return JSON.parse(gc_fd_violation_rows(JSON.stringify(det), JSON.stringify(dep)));
}

/** Minimal composite keys among `columns` (subsets of column indices). */
export function compositeKeySearch(
  columns: readonly WasmColumn[],
  maxSize: number,
  singleUnique: readonly boolean[],
): number[][] {
  ensureInit();
  return JSON.parse(
    gc_composite_key_search(JSON.stringify(columns), maxSize, JSON.stringify(singleUnique)),
  );
}

/** Benford leading-digit histogram (9 bins) over the finite positive values. */
export function benfordLeadingDigits(values: readonly (number | null)[]): number[] {
  ensureInit();
  return JSON.parse(gc_benford_leading_digits(JSON.stringify(values)));
}

/** Cluster near-duplicate (edit-distance-close) values (indices into `values`). */
export function nearDuplicateClusters(
  values: readonly string[],
  minSimilarity: number,
): number[][] {
  ensureInit();
  return JSON.parse(
    gc_near_duplicate_clusters(JSON.stringify(values), minSimilarity),
  );
}

// ── per-column check kernels (typed arrays, one call per column) ────────────

/** `date_freshness`: `epochMs` NaN = null; null when no non-null value. */
export function dateFreshness(epochMs: Float64Array, nowMs: number): FreshStats | null {
  ensureInit();
  const out = gc_date_freshness(epochMs, nowMs);
  return out.length === 0 ? null : { futureCount: out[0]!, maxEpoch: out[1]! };
}

/** `sequence_analysis` over non-null integers in row order; null when < 2. */
export function sequenceAnalysis(values: Float64Array): SeqStats | null {
  ensureInit();
  const o = gc_sequence_analysis(values);
  if (o.length === 0) return null;
  return {
    nDiffs: o[0]!,
    unitDiffCount: o[1]!,
    positiveDiffCount: o[2]!,
    isSorted: o[3]! === 1,
    min: o[4]!,
    max: o[5]!,
    presentSize: o[6]!,
    gapCount: o[7]!,
    gapSample: Array.from(o.subarray(8)),
  };
}

/** `age_mismatch` over one (age, dob) pair; `valid[i]` = both present. */
export function ageMismatch(
  actual: Float64Array,
  dobDays: Int32Array,
  valid: Uint8Array,
  refEpochDays: number,
): AgeStats {
  ensureInit();
  const o = gc_age_mismatch(actual, dobDays, valid, refEpochDays);
  return { mismatchCount: o[0]!, sampleIndices: Array.from(o.subarray(1)) };
}

/** `pearson_r` (scipy `pearsonr[0]`, clamped) of a null-free column pair. */
export function pearsonR(x: Float64Array, y: Float64Array): number {
  ensureInit();
  return gc_pearson_r(x, y);
}

/** `chi2_contingency_stat` of a row-major `nrows x ncols` table. */
export function chi2ContingencyStat(values: Float64Array, nrows: number, ncols: number): number {
  ensureInit();
  return gc_chi2_contingency_stat(values, nrows, ncols);
}

function histFromFlat(flat: BigUint64Array): Map<bigint, number> {
  const hist = new Map<bigint, number>();
  for (let i = 0; i < flat.length; i += 2) hist.set(flat[i]!, Number(flat[i + 1]!));
  return hist;
}

/** Denial-constraint Pass 1 evidence (`mask -> row count`). */
export function dcRowEvidence(args: DcKernelArgs, n: number): Map<bigint, number> {
  ensureInit();
  return histFromFlat(
    gc_dc_row_evidence(args.cols, args.nulls, args.preds, args.nCols, args.nRows, n),
  );
}

/** Denial-constraint Pass 2 evidence (`mask -> ordered-pair count`). */
export function dcPairEvidence(
  args: DcKernelArgs,
  sampleIdx: readonly number[],
): Map<bigint, number> {
  ensureInit();
  return histFromFlat(
    gc_dc_pair_evidence(
      args.cols,
      args.nulls,
      args.preds,
      args.nCols,
      args.nRows,
      Uint32Array.from(sampleIdx),
    ),
  );
}

// ── enable / disable ─────────────────────────────────────────────────────────

/** True once the embedded module has been compiled (a kernel was called). */
export function isGoldencheckWasmInstantiated(): boolean {
  return initialized;
}

/**
 * Route the goldencheck checks and relations off their pure-TS
 * re-implementations onto the shared wasm core. Synchronous and idempotent; the
 * wasm compiles LAZILY on the first kernel call (every wrapper above calls
 * `ensureInit`), not here, so registering costs nothing. The batteries
 * `goldencheck` entry calls this at import; from `goldencheck/core` it is the
 * opt-in. Call `disableGoldencheckWasm()` to revert (test isolation / opt-out).
 */
export function enableGoldencheckWasm(): void {
  setGoldencheckWasmBackend({
    compositeKeySearch,
    discoverFunctionalDependencies,
    discoverApproximateFds,
    fdViolationRows,
    nearDuplicateClusters,
    benfordLeadingDigits,
    dateFreshness,
    sequenceAnalysis,
    ageMismatch,
    pearsonR,
    chi2ContingencyStat,
    dcRowEvidence,
    dcPairEvidence,
  });
}

export { disableGoldencheckWasm };
