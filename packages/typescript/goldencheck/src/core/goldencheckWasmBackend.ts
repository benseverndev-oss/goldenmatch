/**
 * goldencheckWasmBackend.ts — lean runtime registry for the OPT-IN goldencheck
 * wasm backend. Edge-safe: no `node:` imports, and (critically) NO value import
 * of the heavy `goldencheckWasm` module — only `import type`, which tsc/esbuild
 * fully erase. So a relation importing this registry pulls ZERO wasm bytes into
 * the default bundle.
 *
 * The heavy `goldencheck/core/wasm` subpath registers a backend here via
 * `enableGoldencheckWasm()`; until then `getGoldencheckWasmBackend()` returns
 * null and callers run their pure-TS path. Mirrors goldenmatch's
 * `autoconfigWasmBackend` split and the Python default-OFF native gate.
 */
import { createBackendRegistry } from "goldenmatch-wasm-runtime";
import type { AgeStats, FreshStats, SeqStats } from "./checkKernels.js";

/** Nullable-string column (JSON null -> null), as the kernels consume it. */
export type WasmColumn = readonly (string | null)[];

/**
 * The shared deep-profiling surface the wasm core implements: the relation
 * kernels (keys, FDs, near-duplicates, Benford) and the per-column check
 * kernels (freshness, sequence, age, correlation, denial-constraint evidence).
 */
export interface GoldencheckWasmBackend {
  /** Minimal composite keys among `columns` (subsets of column indices). */
  compositeKeySearch(
    columns: readonly WasmColumn[],
    maxSize: number,
    singleUnique: readonly boolean[],
  ): number[][];
  /** Strict single-column FDs `(detIdx, depIdx)` among `columns`. */
  discoverFunctionalDependencies(columns: readonly WasmColumn[]): Array<[number, number]>;
  /** Approximate FDs `(detIdx, depIdx, nViolations)` at `minConfidence`. */
  discoverApproximateFds(
    columns: readonly WasmColumn[],
    minConfidence: number,
  ): Array<[number, number, number]>;
  /** Row indices where `dep` deviates from its per-`det`-group mode (ascending). */
  fdViolationRows(det: WasmColumn, dep: WasmColumn): number[];
  /** Edit-distance-close value clusters (indices into `values`), size >= 2. */
  nearDuplicateClusters(values: readonly string[], minSimilarity: number): number[][];
  /** Benford leading-digit histogram (9 bins, digits 1..9) over finite positives. */
  benfordLeadingDigits(values: readonly (number | null)[]): number[];
  /** `date_freshness` over one column of epoch-ms values (NaN = null). */
  dateFreshness(epochMs: Float64Array, nowMs: number): FreshStats | null;
  /** `sequence_analysis` over one column's non-null integers, in row order. */
  sequenceAnalysis(values: Float64Array): SeqStats | null;
  /** `age_mismatch` over one (age, dob) column pair. */
  ageMismatch(
    actual: Float64Array,
    dobDays: Int32Array,
    valid: Uint8Array,
    refEpochDays: number,
  ): AgeStats;
  /** `pearson_r` over one null-free numeric column pair. */
  pearsonR(x: Float64Array, y: Float64Array): number;
  /** `chi2_contingency_stat` over one row-major contingency table. */
  chi2ContingencyStat(values: Float64Array, nrows: number, ncols: number): number;
  /** Denial-constraint Pass 1 evidence (`mask -> row count`). */
  dcRowEvidence(args: DcKernelArgs, n: number): Map<bigint, number>;
  /** Denial-constraint Pass 2 evidence (`mask -> ordered-pair count`). */
  dcPairEvidence(args: DcKernelArgs, sampleIdx: readonly number[]): Map<bigint, number>;
}

/**
 * Denial-constraint kernel inputs, flat: `cols` holds `nCols` blocks of `nRows`
 * rank ids, `nulls` the matching 0/1 flags, `preds` five ints per predicate
 * `(kind, colA, op, colB, literalId)`.
 */
export interface DcKernelArgs {
  cols: Uint32Array;
  nulls: Uint8Array;
  preds: Uint32Array;
  nCols: number;
  nRows: number;
}

// Process-wide slot, not a module variable: see createBackendRegistry.
const _registry = createBackendRegistry<GoldencheckWasmBackend>("goldencheck.profiling.v2");

/** Register the wasm backend (called by the opt-in subpath's enable fn). */
export function setGoldencheckWasmBackend(backend: GoldencheckWasmBackend): void {
  _registry.set(backend);
}

/** The registered backend, or null when wasm is not enabled (the default). */
export function getGoldencheckWasmBackend(): GoldencheckWasmBackend | null {
  return _registry.get();
}

/** Clear the backend — restores the pure-TS path (test isolation / opt-out). */
export function disableGoldencheckWasm(): void {
  _registry.set(null);
}
