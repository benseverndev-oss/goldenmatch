/**
 * transitivity.ts — in-cluster triangle agreement, the controller's
 * `ClusterProfile.transitivityRate` signal.
 *
 * Owner: `cluster-core::transitivity_rate` (Rust). This is the pure-TS
 * transcription of that kernel for the lean `goldenmatch/core` entry (D5: lean
 * fallbacks stay exact); the batteries entry routes through the wasm kernel via
 * `clusterWasmBackend`. Both are pinned to the same golden vectors
 * (`tests/parity/transitivity.parity.test.ts`).
 *
 * Semantics follow Python `_profile_helpers.transitivity_rate` exactly when no
 * sampling happens (every cluster has at most 20 members and the triples total
 * at most `maxSamples`), which is the common case. The two sampled branches use
 * a defined PRNG (mulberry32, seeded) instead of CPython's Mersenne Twister, so
 * there the rate is numerically equivalent to Python, not identical (decision
 * AC-2 in docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md).
 */

import { getClusterWasmBackend } from "./clusterWasmBackend.js";

/** Below this many in-cluster triples the rate is vacuously 1.0 (Python `_MIN_TRIPLE_SUPPORT`). */
export const MIN_TRIPLE_SUPPORT = 30;
/** Clusters up to this size enumerate every triple; larger ones are sampled. */
export const EXHAUSTIVE_CLUSTER_MAX = 20;
export const DEFAULT_MAX_SAMPLES = 1000;

/** mulberry32: one u32 per call, identical in the Rust kernel. */
function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return (t ^ (t >>> 14)) >>> 0;
  };
}

/** Uniform index in [0, n): (u32 * n) >> 32, exact for n < 2^21. */
function pick(next: () => number, n: number): number {
  return Math.floor((next() * n) / 4294967296);
}

/**
 * Fraction of in-cluster `(a, b, c)` triples whose three edges all score at or
 * above `threshold`. `clusters` is the member lists in cluster iteration order;
 * `edgeScore(x, y)` returns the pair score with `x < y`, or 0 when absent.
 */
export function transitivityRate(
  clusters: readonly (readonly number[])[],
  edgeScore: (x: number, y: number) => number,
  threshold: number,
  maxSamples: number = DEFAULT_MAX_SAMPLES,
  seed = 0,
): number {
  const next = mulberry32(seed);
  const ta: number[] = [];
  const tb: number[] = [];
  const tc: number[] = [];
  for (const raw of clusters) {
    const n = raw.length;
    if (n < 3) continue;
    const m = [...raw].sort((x, y) => x - y);
    if (n <= EXHAUSTIVE_CLUSTER_MAX) {
      for (let i = 0; i < n - 2; i++) {
        for (let j = i + 1; j < n - 1; j++) {
          for (let k = j + 1; k < n; k++) {
            ta.push(m[i]!);
            tb.push(m[j]!);
            tc.push(m[k]!);
          }
        }
      }
    } else {
      const draws = Math.min(maxSamples, 100);
      for (let d = 0; d < draws; d++) {
        const i = pick(next, n);
        let j = pick(next, n - 1);
        if (j >= i) j += 1;
        let k = pick(next, n - 2);
        const lo = Math.min(i, j);
        const hi = Math.max(i, j);
        if (k >= lo) k += 1;
        if (k >= hi) k += 1;
        const s = [i, j, k].sort((x, y) => x - y);
        ta.push(m[s[0]!]!);
        tb.push(m[s[1]!]!);
        tc.push(m[s[2]!]!);
      }
    }
  }
  const total = ta.length;
  if (total < MIN_TRIPLE_SUPPORT) return 1.0;
  // Partial Fisher-Yates over triple indices: the first `kept` slots are the sample.
  const kept = Math.min(total, maxSamples);
  let order: Int32Array | null = null;
  if (total > maxSamples) {
    order = new Int32Array(total);
    for (let i = 0; i < total; i++) order[i] = i;
    for (let i = 0; i < kept; i++) {
      const j = i + pick(next, total - i);
      const t = order[i]!;
      order[i] = order[j]!;
      order[j] = t;
    }
  }
  let agree = 0;
  for (let s = 0; s < kept; s++) {
    const idx = order ? order[s]! : s;
    const a = ta[idx]!;
    const b = tb[idx]!;
    const c = tc[idx]!;
    if (edgeScore(a, b) >= threshold && edgeScore(b, c) >= threshold && edgeScore(a, c) >= threshold) {
      agree += 1;
    }
  }
  return agree / kept;
}

/** Flattened kernel input: clusters as CSR (`offsets` into `members`), edges as parallel arrays. */
export interface TransitivityInput {
  readonly offsets: Uint32Array;
  readonly members: Int32Array;
  readonly edgesA: Int32Array;
  readonly edgesB: Int32Array;
  readonly edgesW: Float64Array;
  readonly threshold: number;
}

/**
 * Build the kernel input from dedupe clusters the way Python's cluster profile
 * does (`cluster.py`, the `ClusterProfile` emission): every cluster's member
 * list in iteration order, all in-cluster pair scores, and the threshold proxy
 * = the minimum in-cluster pair score (any clustered pair already passed its
 * matchkey threshold), 0.5 when there are none.
 */
export function transitivityInput(
  clusters: ReadonlyMap<number, { readonly members: readonly number[]; readonly pairScores: ReadonlyMap<string, number> }>,
): TransitivityInput {
  let nMembers = 0;
  let nEdges = 0;
  for (const c of clusters.values()) {
    nMembers += c.members.length;
    nEdges += c.pairScores.size;
  }
  const offsets = new Uint32Array(clusters.size + 1);
  const members = new Int32Array(nMembers);
  const edgesA = new Int32Array(nEdges);
  const edgesB = new Int32Array(nEdges);
  const edgesW = new Float64Array(nEdges);
  let mi = 0;
  let ei = 0;
  let ci = 0;
  let threshold = Infinity;
  for (const c of clusters.values()) {
    offsets[ci++] = mi;
    for (const m of c.members) members[mi++] = m;
    for (const [key, score] of c.pairScores) {
      const colon = key.indexOf(":");
      const a = Number(key.slice(0, colon));
      const b = Number(key.slice(colon + 1));
      edgesA[ei] = a < b ? a : b;
      edgesB[ei] = a < b ? b : a;
      edgesW[ei] = score;
      ei += 1;
      if (score < threshold) threshold = score;
    }
  }
  offsets[ci] = mi;
  return { offsets, members, edgesA, edgesB, edgesW, threshold: ei > 0 ? threshold : 0.5 };
}

/** Pure-TS evaluation of a `TransitivityInput` (the lean-core path). */
export function transitivityRateFromInput(
  input: TransitivityInput,
  maxSamples: number = DEFAULT_MAX_SAMPLES,
  seed = 0,
): number {
  const edges = new Map<number, Map<number, number>>();
  for (let i = 0; i < input.edgesA.length; i++) {
    const a = input.edgesA[i]!;
    let row = edges.get(a);
    if (!row) {
      row = new Map();
      edges.set(a, row);
    }
    row.set(input.edgesB[i]!, input.edgesW[i]!);
  }
  const clusters: number[][] = [];
  for (let c = 0; c + 1 < input.offsets.length; c++) {
    clusters.push(Array.from(input.members.subarray(input.offsets[c]!, input.offsets[c + 1]!)));
  }
  return transitivityRate(
    clusters,
    (x, y) => edges.get(x)?.get(y) ?? 0,
    input.threshold,
    maxSamples,
    seed,
  );
}

/**
 * The controller's `transitivityRate` for one dedupe result: through the
 * cluster-core wasm kernel when the batteries entry registered it, else the
 * pure-TS transcription above.
 */
export function clusterTransitivityRate(
  clusters: ReadonlyMap<number, { readonly members: readonly number[]; readonly pairScores: ReadonlyMap<string, number> }>,
  maxSamples: number = DEFAULT_MAX_SAMPLES,
  seed = 0,
): number {
  const input = transitivityInput(clusters);
  const backend = getClusterWasmBackend();
  if (backend?.transitivityRate) {
    return backend.transitivityRate(
      input.offsets,
      input.members,
      input.edgesA,
      input.edgesB,
      input.edgesW,
      input.threshold,
      maxSamples,
      seed,
    );
  }
  return transitivityRateFromInput(input, maxSamples, seed);
}
