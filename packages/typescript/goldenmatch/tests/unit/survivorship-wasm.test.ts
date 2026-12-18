/**
 * mergeField with and without survivorship-core registered: the routing seams
 * the conformance corpus does not reach (missing inputs, unknown strategies,
 * inputs the kernel cannot take, the lean-core message).
 */
import { afterEach, describe, expect, it } from "vitest";
import { mergeField } from "../../src/core/golden.js";
import {
  disableSurvivorshipWasm,
  enableSurvivorshipWasm,
} from "../../src/core/survivorshipWasm.js";
import {
  getSurvivorshipWasmBackend,
  setSurvivorshipWasmBackend,
} from "../../src/core/survivorshipWasmBackend.js";
import type { GoldenFieldRule } from "../../src/core/types.js";

afterEach(() => disableSurvivorshipWasm());

/** Register the real kernel behind a call counter. */
function countedKernel(): { calls: number } {
  enableSurvivorshipWasm();
  const real = getSurvivorshipWasmBackend()!;
  const counter = { calls: 0 };
  setSurvivorshipWasmBackend({
    buffers: real.buffers,
    decide: (nInts, nFloats) => {
      counter.calls += 1;
      return real.decide(nInts, nFloats);
    },
  });
  return counter;
}

describe("mergeField through survivorship-core", () => {
  it("decides the strategies pure TS has no copy of", () => {
    const k = countedKernel();
    const r = mergeField(["Ann", "Annabel", "Bo"], { strategy: "longest_value" });
    expect(r.value).toBe("Annabel");
    expect(r.sourceIndex).toBe(1);
    const u = mergeField(["Ann", "Bo"], { strategy: "unanimous_or_null" });
    expect(u.value).toBeNull();
    expect(k.calls).toBe(2);
  });

  it("without the kernel, those strategies say how to get it", () => {
    expect(() => mergeField(["a", "bb"], { strategy: "longest_value" })).toThrow(
      /enableSurvivorshipWasm/,
    );
  });

  it("keeps the missing-input errors on both paths", () => {
    for (const on of [true, false]) {
      if (on) enableSurvivorshipWasm();
      else disableSurvivorshipWasm();
      expect(() =>
        mergeField(["a", "b"], { strategy: "source_priority", sourcePriority: ["x"] }),
      ).toThrow(/requires sources/);
      expect(() =>
        mergeField(["a", "b"], { strategy: "most_recent", dateColumn: "d" }),
      ).toThrow(/requires dates/);
    }
  });

  it("counts length in code points, as Python len() does", () => {
    // "😀😀" is 2 code points but 4 UTF-16 units; "abc" is 3 of each.
    for (const on of [true, false]) {
      if (on) enableSurvivorshipWasm();
      else disableSurvivorshipWasm();
      const r = mergeField(["😀😀", "abc"], { strategy: "most_complete" });
      expect(r.value).toBe("abc");
    }
  });

  it("ranks Date dates and falls back to pure TS on mixed date types", () => {
    const k = countedKernel();
    const rule: GoldenFieldRule = { strategy: "most_recent", dateColumn: "d" };
    const r = mergeField(["old", "new"], rule, {
      dates: [new Date("2020-01-01"), new Date("2024-01-01")],
    });
    expect(r.value).toBe("new");
    expect(k.calls).toBe(1);
    mergeField(["a", "b"], rule, { dates: ["2020-01-01", 5] });
    expect(k.calls).toBe(1);
  });

  it("source_priority reads sources and the priority list", () => {
    const k = countedKernel();
    const r = mergeField(
      ["from-web", "from-crm"],
      { strategy: "source_priority", sourcePriority: ["crm", "web"] },
      { sources: ["web", "crm"] },
    );
    expect(r).toEqual({ value: "from-crm", confidence: 1, sourceIndex: 1 });
    expect(k.calls).toBe(1);
  });

  it("codes values the same way on the small-cluster scan and the large-cluster map", () => {
    // packField codes up to 32 members by a linear scan and larger clusters
    // through a Map; both compare as a Set does (1 is not "1").
    const small: unknown[] = ["1", 1, "x", "1", null, 1, "1", "xy"];
    const large: unknown[] = [];
    for (let i = 0; i < 40; i++) large.push(small[i % small.length]);
    for (const values of [small, large]) {
      for (const strategy of ["majority_vote", "most_complete", "first_non_null"] as const) {
        disableSurvivorshipWasm();
        const want = mergeField(values, { strategy });
        const k = countedKernel();
        const got = mergeField(values, { strategy });
        expect(k.calls).toBe(1);
        expect(got).toEqual(want);
      }
    }
  });

  it("weighs edges and weights in the order Python passes them", () => {
    const k = countedKernel();
    const r = mergeField(
      ["a", "b", "b", "a"],
      { strategy: "confidence_majority" },
      {
        qualityWeights: [1, 1, 1, 1],
        // the out-of-range edge is skipped; a-a outweighs b-b
        pairScores: [
          [1, 2, 0.4],
          [0, 9, 5.0],
          [0, 3, 0.9],
        ],
      },
    );
    expect(r).toEqual({ value: "a", confidence: 0.9 / 1.3, sourceIndex: 0 });
    expect(k.calls).toBe(1);
  });

  it("survives wasm memory growing between fields and inside a decision", () => {
    // A field this large grows the kernel's input buffers (memory.grow), and its
    // widening / tally buffers grow memory again during the decision, after the
    // views were made. Both detach the cached views; the fields before and after
    // must still decide exactly as pure TS does.
    const rule: GoldenFieldRule = { strategy: "majority_vote" };
    const big: string[] = [];
    for (let i = 0; i < 300_000; i++) big.push(`v${i % 1000}`);
    const fields: unknown[][] = [["a", "b", "b"], big, ["x", "y", "y", "x", "x"], big, ["p", "q"]];
    disableSurvivorshipWasm();
    const want = fields.map((f) => mergeField(f, rule));
    const k = countedKernel();
    const got = fields.map((f) => mergeField(f, rule));
    expect(k.calls).toBe(fields.length);
    expect(got).toEqual(want);
  });
});
