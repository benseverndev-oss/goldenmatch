/**
 * identity-wasm.test.ts — resolveClusters decides through identity-core only.
 *
 * The decisions themselves are checked against Python by the identity
 * conformance suite (tests/parity/identity-conformance.test.ts). This covers the
 * wiring: without the core, resolveClusters refuses with a clear error instead of
 * guessing, and the core rejects a bad encoding loudly.
 */
import { afterEach, describe, expect, it } from "vitest";
import {
  InMemoryIdentityStore,
  manualMerge,
  mediateConflict,
  resolveClusters,
} from "../../src/core/identity/index.js";
import { ensureIdentityCore } from "../../src/node/identity/ensure-identity-core.js";
import { decideClusters, enableIdentityWasm, manualOp } from "../../src/core/identityWasm.js";
import {
  disableIdentityWasm,
  IdentityWasmRequiredError,
  isIdentityWasmEnabled,
} from "../../src/core/identityWasmBackend.js";
import type { ClusterInfo, Row } from "../../src/core/types.js";

const rows = [
  { __row_id__: 0, __source__: "s", id: "a", name: "Ann" },
  { __row_id__: 1, __source__: "s", id: "b", name: "Ann" },
] as unknown as Row[];
const clusters = new Map<number, ClusterInfo>([
  [1, { members: [0, 1], size: 2, oversized: false, pairScores: new Map(), confidence: 0.9 } as unknown as ClusterInfo],
]);

afterEach(() => enableIdentityWasm());

describe("identity-wasm", () => {
  it("resolveClusters refuses without the decision core", async () => {
    disableIdentityWasm();
    expect(isIdentityWasmEnabled()).toBe(false);
    await expect(
      resolveClusters({ clusters, rows, store: new InMemoryIdentityStore(), sourcePkCol: "id" }),
    ).rejects.toBeInstanceOf(IdentityWasmRequiredError);
  });

  it("resolveClusters creates through the core once enabled", async () => {
    enableIdentityWasm();
    const store = new InMemoryIdentityStore();
    const summary = await resolveClusters({ clusters, rows, store, sourcePkCol: "id" });
    expect(summary.created).toBe(1);
    expect(summary.recordsUpserted).toBe(2);
  });

  it("decides merge winners by record count, then age, then first met", () => {
    // cluster 0: entity 1 holds two records, entity 0 one -> 1 wins
    // cluster 1: equal counts, entity 0 older -> 0 wins
    const d = decideClusters(
      Uint32Array.from([0, 3, 5]),
      Int32Array.from([0, 1, 1, 1, 0]),
      Int32Array.from([0, 1, 2, 3, 4]),
      Uint32Array.from([0, 5]),
      true,
    );
    expect(d.action).toEqual([3, 3]);
    expect(d.entity).toEqual([1, 0]);
    expect(d.losers).toEqual([0, 1]);
    expect(d.loserOffsets).toEqual([0, 1, 2]);
  });

  it("rejects a bad encoding", () => {
    expect(() =>
      decideClusters(Uint32Array.from([0, 2]), Int32Array.from([-1]), Int32Array.from([-1]), new Uint32Array(), true),
    ).toThrow(/member_offsets/);
  });

  it("the manual operations refuse without the decision core too", async () => {
    disableIdentityWasm();
    const store = new InMemoryIdentityStore();
    await expect(manualMerge(store, "a", "b")).rejects.toBeInstanceOf(IdentityWasmRequiredError);
    await expect(mediateConflict(store, "a", "b", "same")).rejects.toBeInstanceOf(
      IdentityWasmRequiredError,
    );
  });

  it("Node surfaces enable the core themselves", () => {
    disableIdentityWasm();
    ensureIdentityCore();
    expect(isIdentityWasmEnabled()).toBe(true);
  });

  it("an unrecognized verdict reads as no verdict", () => {
    const out = manualOp({
      op: "conflicts",
      conflicts: [["a", "b"]],
      verdicts: [["b", "a", "bogus"]],
      include_deferred: true,
    });
    expect(out["items"]).toEqual([{ index: 0, deferred: false }]);
    expect(manualOp({ op: "mediate", resolution: "maybe" })).toEqual({ error: "invalid_resolution" });
  });
});
