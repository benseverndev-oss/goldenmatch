/**
 * batteries-graph-fingerprint-suggest-reached.test.ts -- D4 (2026-12-16): the
 * batteries `goldenmatch` entry registers graph-core, fingerprint-core and
 * suggest-core by default. This proves each DEFAULT path reaches its kernel,
 * not just that a slot is filled:
 *
 * - graph: zero-config `dedupe()` runs its connected components through the
 *   registered graph backend, and the clusters equal the pure-TS union-find's.
 * - fingerprint: `resolveClusters` on no-PK rows hashes every record through
 *   the registered fingerprint backend, and the record ids equal the pure-TS
 *   canonicalizer's.
 * - suggest: zero-config `dedupe()` on a workload whose postflight trigger
 *   fires asks the registered suggest backend, and `result.suggestions` is what
 *   that kernel returned. The same registered backend reproduces the golden
 *   vectors Python's native path also asserts (`test_suggest_wasm_crossparity.py`).
 *
 * Each check counts calls on a spy that wraps the backend the batteries import
 * registered, so a pipeline that registers a kernel but never consults it
 * fails. We never call enable*() ourselves: the import is the thing under test.
 * Vitest isolates modules per file, but the slots are process-wide globals, so
 * every test restores the registered backend afterwards.
 */
import { describe, it, expect, afterEach } from "vitest";
import {
  dedupe,
  recordFingerprint,
  resolveClusters,
  InMemoryIdentityStore,
} from "../../src/index.js";
import type { ClusterInfo, Row } from "../../src/core/index.js";
import {
  getGraphWasmBackend,
  setGraphWasmBackend,
  disableGraphWasm,
  type GraphWasmBackend,
} from "../../src/core/graphWasmBackend.js";
import {
  getFingerprintWasmBackend,
  setFingerprintWasmBackend,
  disableFingerprintWasm,
  type FingerprintWasmBackend,
} from "../../src/core/fingerprintWasmBackend.js";
import {
  getSuggestWasmBackend,
  setSuggestWasmBackend,
  disableSuggestWasm,
  type SuggestKernelInput,
  type SuggestWasmBackend,
} from "../../src/core/suggestWasmBackend.js";
import lowerThreshold from "../parity/fixtures/suggest/lower_threshold.json" with { type: "json" };
import raiseThreshold from "../parity/fixtures/suggest/raise_threshold.json" with { type: "json" };
import exactMatchSpike from "../parity/fixtures/suggest/exact_match_spike.json" with { type: "json" };

// Captured once, right after the batteries import registered them.
const graphReal = getGraphWasmBackend();
const fingerprintReal = getFingerprintWasmBackend();
const suggestReal = getSuggestWasmBackend();

afterEach(() => {
  if (graphReal) setGraphWasmBackend(graphReal);
  if (fingerprintReal) setFingerprintWasmBackend(fingerprintReal);
  if (suggestReal) setSuggestWasmBackend(suggestReal);
});

/** Deterministic rows: pairs of near-duplicates, two edit strengths. */
function rowsFor(n: number, editA: number, editB: number): Row[] {
  let seed = 5;
  const rand = (): number => (seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
  const ch = "abcdefghijklmnopqrstuvwxyz";
  const word = (len: number): string =>
    Array.from({ length: len }, () => ch[(rand() * 26) | 0]).join("");
  const tail = (s: string, k: number): string => s.slice(0, s.length - k) + "q".repeat(k);
  const base = Array.from({ length: n / 2 }, () => ({
    name: `${word(8)} ${word(8)}`,
    email: `${word(10)}@x.com`,
    zip: String(10000 + ((rand() * 5) | 0)),
  }));
  const rows: Row[] = [...base];
  base.forEach((b, i) => {
    const k = i % 2 ? editA : editB;
    rows.push({ ...b, name: tail(b.name, k), email: `${tail(b.email.split("@")[0]!, k)}@x.com` });
  });
  return rows;
}

/** Cluster partition as a canonical string (member lists sorted). */
function partition(clusters: ReadonlyMap<number, ClusterInfo>): string {
  return [...clusters.values()]
    .map((c) => [...c.members].sort((a, b) => a - b).join(","))
    .sort()
    .join("|");
}

describe("batteries default registers graph / fingerprint / suggest", () => {
  it("all three backends are registered by the import alone", () => {
    expect(graphReal).not.toBeNull();
    expect(fingerprintReal).not.toBeNull();
    expect(suggestReal).not.toBeNull();
  });
});

describe("graph-core: dedupe() components go through the kernel", () => {
  it("counts kernel calls and matches the pure-TS union-find", async () => {
    const rows = rowsFor(40, 1, 5);
    let calls = 0;
    const spy: GraphWasmBackend = {
      connectedComponents: (pairs, ids) => {
        calls += 1;
        return graphReal!.connectedComponents(pairs, ids);
      },
    };
    setGraphWasmBackend(spy);
    const viaKernel = await dedupe(rows);
    expect(calls).toBeGreaterThan(0);

    disableGraphWasm();
    const viaTs = await dedupe(rows);
    expect(viaTs.clusters.size).toBeGreaterThan(0);
    expect(partition(viaKernel.clusters)).toBe(partition(viaTs.clusters));
    // Some real merging happened, so the comparison is not trivially all-singletons.
    expect(viaKernel.clusters.size).toBeLessThan(rows.length);
  });
});

describe("fingerprint-core: resolveClusters hashes through the kernel", () => {
  const rows = [
    { name: "Ann Lee", email: "ann@x.com", age: 41, member: true },
    { name: "Ann  Lee", email: "ann@x.com", age: 41.5, member: false },
    { name: "Bo Diaz", email: null, age: 0, member: true },
    { name: "Zoë Ünal", email: "zoe@x.com", age: -3, member: null },
  ].map((r, i) => ({ ...r, __row_id__: i, __source__: "crm" })) as Row[];
  const cluster = (members: number[]): ClusterInfo => ({
    members,
    size: members.length,
    oversized: false,
    pairScores: new Map(),
    confidence: 0.9,
    bottleneckPair: null,
    clusterQuality: "strong",
  });
  const clusters = new Map<number, ClusterInfo>([
    [1, cluster([0, 1])],
    [2, cluster([2])],
    [3, cluster([3])],
  ]);

  it("counts one kernel call per no-PK record and yields the pure-TS record ids", async () => {
    const seen: string[] = [];
    const spy: FingerprintWasmBackend = {
      fingerprintJson: (json) => {
        const h = fingerprintReal!.fingerprintJson(json);
        seen.push(h);
        return h;
      },
    };
    setFingerprintWasmBackend(spy);
    const store = new InMemoryIdentityStore();
    const summary = await resolveClusters({ clusters, rows, store, emitSingletons: true });
    expect(seen).toHaveLength(rows.length);
    expect(summary.recordsUpserted).toBe(rows.length);

    // The pure-TS canonicalizer on the same payloads gives the same hashes,
    // and the store holds exactly those record ids.
    disableFingerprintWasm();
    const pure: string[] = [];
    for (const r of rows) {
      const { __row_id__: _rid, ...payload } = r as Record<string, unknown>;
      pure.push(await recordFingerprint(payload));
    }
    expect(seen).toEqual(pure);
    const ids = pure.map((h) => `crm:h1:${h.slice(0, 12)}`);
    const owned = await store.lookupEntityIds(ids);
    expect(owned.size).toBe(rows.length);
  });
});

describe("suggest-core: dedupe()'s default hint asks the kernel", () => {
  it("the trigger fires, the kernel is called, and its answer is the hint", async () => {
    // Two edit strengths give a bimodal score histogram, so postflight moves
    // the threshold and the free hint fires.
    const rows = rowsFor(24, 1, 6);
    const outputs: string[] = [];
    const spy: SuggestWasmBackend = {
      suggestReview: (input: SuggestKernelInput) => {
        const raw = suggestReal!.suggestReview(input);
        outputs.push(raw);
        return raw;
      },
    };
    setSuggestWasmBackend(spy);
    const result = await dedupe(rows);
    expect(outputs).toHaveLength(1);
    expect(result.suggestions.length).toBeGreaterThan(0);

    // What reached the caller is exactly what the kernel returned.
    const fromKernel = (JSON.parse(outputs[0]!) as Record<string, unknown>[]).map((s) => ({
      id: s.id,
      kind: s.kind,
      target: s.target,
      rationale: s.rationale,
      verified: false,
      patch: s.patch,
    }));
    expect(result.suggestions).toEqual(fromKernel);
  });

  it("the registered backend reproduces the cross-language golden vectors", () => {
    for (const fx of [lowerThreshold, raiseThreshold, exactMatchSpike] as unknown as {
      input: SuggestKernelInput;
      expected: unknown[];
    }[]) {
      expect(JSON.parse(suggestReal!.suggestReview(fx.input))).toEqual(fx.expected);
    }
  });

  it("negative control: without the kernel the same workload has no hint", async () => {
    disableSuggestWasm();
    const result = await dedupe(rowsFor(24, 1, 6));
    expect(result.suggestions).toEqual([]);
  });
});
