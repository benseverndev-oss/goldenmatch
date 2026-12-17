/**
 * clusterWasmBackend.ts — lean runtime registry for the OPT-IN cluster
 * (MST-split + confidence) wasm backend. Edge-safe: no `node:` imports, and
 * (unlike the heavy `clusterWasm` loader) it pulls ZERO wasm bytes into the
 * bundle — it owns only the registry singleton + the backend shape.
 *
 * The heavy `goldenmatch/core/cluster-wasm` subpath registers a backend here via
 * `enableClusterWasm()`; until then `getClusterWasmBackend()` returns null and
 * `splitOversizedCluster` / `computeClusterConfidence` run their pure-TS impls
 * (the faithful fallback). Mirrors the `graphWasmBackend` split and Python's
 * default-OFF native gate.
 */
import { kernelSlot } from "./kernelSlot.js";

/** `[min_edge, avg_edge, connectivity, bottleneck_pair, confidence]`. */
export type ClusterConfidenceTuple = [
  number | null,
  number | null,
  number,
  readonly [number, number] | null,
  number,
];

/** The shared clustering primitives the wasm core implements. */
export interface ClusterWasmBackend {
  /**
   * Max-weight spanning tree, drop the single weakest MST edge, return the
   * resulting components — one array of member ids per component. `edges` MUST
   * arrive in pair_scores iteration order (stable-sort + first-min tie-breaks
   * depend on it). Returns `[]` when the MST is empty (unsplittable). The
   * partition is deterministic, so it matches the pure-TS impl exactly.
   */
  mstSplitComponents(
    members: readonly number[],
    edges: readonly (readonly [number, number, number])[],
  ): number[][];

  /**
   * Level-cut variant of `mstSplitComponents`: drop every MST edge tied with
   * the weakest, or exactly one edge when all of them tie. The partition does not
   * depend on edge order. Same `[]` unsplittable result.
   */
  mstSplitComponentsLevel(
    members: readonly number[],
    edges: readonly (readonly [number, number, number])[],
  ): number[][];

  /**
   * Confidence metrics for one cluster of `size` members whose scored pairs are
   * `edges` (in pair_scores iteration order). Returns the
   * `[minEdge, avgEdge, connectivity, bottleneck, confidence]` tuple.
   */
  clusterConfidence(
    edges: readonly (readonly [number, number, number])[],
    size: number,
  ): ClusterConfidenceTuple;

  /**
   * In-cluster triangle agreement (cluster-core `transitivity_rate`): clusters as
   * CSR (`offsets` into `members`), in-cluster edges as parallel arrays with
   * `edgesA < edgesB`. Optional so a backend registered by an older bundle still
   * satisfies the slot; `clusterTransitivityRate` falls back to pure TS then.
   */
  transitivityRate?(
    offsets: Uint32Array,
    members: Int32Array,
    edgesA: Int32Array,
    edgesB: Int32Array,
    edgesW: Float64Array,
    threshold: number,
    maxSamples: number,
    seed: number,
  ): number;
}

const _slot = kernelSlot<ClusterWasmBackend>("cluster");

/** Register the wasm backend (called by the opt-in subpath's enable fn). */
export function setClusterWasmBackend(backend: ClusterWasmBackend): void {
  _slot.set(backend);
}

/** The registered backend, or null when wasm is not enabled (the default). */
export function getClusterWasmBackend(): ClusterWasmBackend | null {
  return _slot.get();
}

/** Clear the backend — restores the pure-TS path (test isolation / opt-out). */
export function disableClusterWasm(): void {
  _slot.set(null);
}

/** True when the opt-in wasm backend is currently registered. */
export function isClusterWasmEnabled(): boolean {
  return _slot.get() !== null;
}
