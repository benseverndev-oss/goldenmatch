/**
 * Pure-TS survivorship against survivorship-core on non-finite and signed-zero
 * values and weights.
 *
 * The shared corpus (`survivorship-corpus.test.ts`) is string-valued: every
 * replay host, the Rust one included, reads its values as strings. NaN, -0 and
 * Infinity only exist in a host's value encoding, where TS codes values by
 * SameValueZero (NaN equals NaN, -0 equals +0) before survivorship-core decides
 * over the codes. So these cases live here: each runs through mergeField with
 * the kernel registered (the reference, calls counted) and again on the pure-TS
 * fallback, and the two must agree on value (by `Object.is`, so -0 is not +0),
 * confidence and winning member.
 */
import { afterEach, describe, expect, it } from "vitest";
import { mergeField, type MergeFieldResult } from "../../src/core/golden.js";
import { decideSurvivorship, survivorshipBuffers } from "../../src/core/survivorshipWasm.js";
import {
  disableSurvivorshipWasm,
  setSurvivorshipWasmBackend,
} from "../../src/core/survivorshipWasmBackend.js";
import type { GoldenFieldRule } from "../../src/core/types.js";

interface Case {
  readonly strategy: string;
  readonly values: readonly unknown[];
  readonly weights?: readonly number[];
  /** What survivorship-core answers, pinned so neither path can drift alone. */
  readonly want: { readonly value: unknown; readonly confidence: number; readonly sourceIndex: number | null };
}

const third = 2 / 3;
const CASES: readonly Case[] = [
  // NaN wins the vote: the pure path used to crash finding its first member
  // (`NaN === NaN` is false).
  { strategy: "majority_vote", values: [1, NaN, NaN], want: { value: NaN, confidence: third, sourceIndex: 1 } },
  { strategy: "majority_vote", values: [1, NaN, NaN], weights: [1, 1, 1], want: { value: NaN, confidence: third, sourceIndex: 1 } },
  { strategy: "majority_vote", values: [null, NaN, 2, NaN], want: { value: NaN, confidence: third, sourceIndex: 1 } },
  // A count tie goes to the first-seen value, NaN and -0 included.
  { strategy: "majority_vote", values: [NaN, 1, 1, NaN], want: { value: NaN, confidence: 0.5, sourceIndex: 0 } },
  { strategy: "majority_vote", values: [-0, 1, 0, 1], weights: [1, 1, 1, 1], want: { value: -0, confidence: 0.5, sourceIndex: 0 } },
  { strategy: "majority_vote", values: [NaN, 1, 1], want: { value: 1, confidence: third, sourceIndex: 1 } },
  // -0 and +0 vote together; the winner is the first member's own value, so a
  // leading -0 stays -0 (the pure path returned the Map key, normalized to +0).
  { strategy: "majority_vote", values: [-0, 0, 1], want: { value: -0, confidence: third, sourceIndex: 0 } },
  { strategy: "majority_vote", values: [1, -0, 0], weights: [1, 1, 1], want: { value: -0, confidence: third, sourceIndex: 1 } },
  { strategy: "majority_vote", values: [0, -0, 1], want: { value: 0, confidence: third, sourceIndex: 0 } },
  { strategy: "majority_vote", values: [Infinity, 1, Infinity], want: { value: Infinity, confidence: third, sourceIndex: 0 } },
  { strategy: "majority_vote", values: [-Infinity, Infinity, Infinity], want: { value: Infinity, confidence: third, sourceIndex: 1 } },
  // NaN weights: no tally beats a NaN one, so the first-seen value wins, and a
  // NaN total is not positive, so confidence is 0 (the pure path returned null).
  { strategy: "majority_vote", values: [1, 2, 2], weights: [NaN, NaN, NaN], want: { value: 1, confidence: 0, sourceIndex: 0 } },
  { strategy: "majority_vote", values: [1, NaN, NaN], weights: [NaN, 1, 1], want: { value: 1, confidence: 0, sourceIndex: 0 } },
  { strategy: "majority_vote", values: [1, 2, 2], weights: [1, NaN, 5], want: { value: 1, confidence: 0, sourceIndex: 0 } },
  // most_complete's weighted length tie: a NaN weight never displaces the first
  // heaviest, and min(1, 0.7 * NaN) is 1 in the core (Math.min gives NaN).
  { strategy: "most_complete", values: ["ab", "cd"], weights: [NaN, 2], want: { value: "ab", confidence: 1, sourceIndex: 0 } },
  { strategy: "most_complete", values: ["ab", "cd"], weights: [1, NaN], want: { value: "ab", confidence: 0.7, sourceIndex: 0 } },
  // String(NaN) and "1.5" are both 3 characters: a length tie, first member.
  { strategy: "most_complete", values: [NaN, 1.5], want: { value: NaN, confidence: 0.7, sourceIndex: 0 } },
  // A NaN weight on the first member is never beaten (2 > NaN is false).
  { strategy: "first_non_null", values: [null, NaN, 1], weights: [1, NaN, 2], want: { value: NaN, confidence: 0.6, sourceIndex: 1 } },
  { strategy: "first_non_null", values: [-0, 1], want: { value: -0, confidence: 0.6, sourceIndex: 0 } },
];

function run(c: Case): MergeFieldResult {
  return mergeField(c.values, { strategy: c.strategy } as GoldenFieldRule, {
    ...(c.weights !== undefined ? { qualityWeights: c.weights } : {}),
  });
}

function same(got: MergeFieldResult, want: Case["want"]): boolean {
  return (
    Object.is(got.value, want.value) &&
    got.sourceIndex === want.sourceIndex &&
    Math.abs(got.confidence - want.confidence) <= 1e-12
  );
}

afterEach(() => disableSurvivorshipWasm());

describe("survivorship on NaN, -0 and Infinity: pure TS == survivorship-core", () => {
  it("kernel: matches every pinned case", () => {
    let calls = 0;
    setSurvivorshipWasmBackend({
      buffers: survivorshipBuffers,
      decide: (nInts, nFloats) => {
        calls += 1;
        return decideSurvivorship(nInts, nFloats);
      },
    });
    const bad = CASES.map((c, i) => [i, run(c), c.want] as const).filter(([, g, w]) => !same(g, w));
    expect(bad).toEqual([]);
    // Every case has two or more distinct values, so none takes the early-out.
    expect(calls).toBe(CASES.length);
  });

  it("pure-ts: matches every pinned case", () => {
    disableSurvivorshipWasm();
    const bad = CASES.map((c, i) => {
      try {
        return [i, run(c), c.want] as const;
      } catch (e) {
        return [i, (e as Error).message, c.want] as const;
      }
    }).filter(([, g, w]) => typeof g === "string" || !same(g, w));
    expect(bad).toEqual([]);
  });
});
