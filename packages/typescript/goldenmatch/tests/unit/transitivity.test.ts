/**
 * `transitivityRate` against Python `_profile_helpers.transitivity_rate` on the
 * exhaustive branch (clusters of 20 or fewer, triples <= maxSamples), where the
 * two are identical. Expected values computed with the Python function.
 */
import { describe, expect, it } from "vitest";
import { transitivityRate } from "../../src/core/transitivity.js";

const A = [0, 1, 2, 3, 4, 5];
const B = [10, 11, 12, 13, 14, 15, 16];
const scores = new Map<string, number>();
for (const m of [A, B]) {
  for (const i of m) for (const j of m) if (i < j) scores.set(`${i}:${j}`, 0.9);
}
scores.set("0:5", 0.6);
scores.delete("1:4");
scores.set("10:16", 0.7);
scores.set("12:13", 0.75);
const edge = (x: number, y: number) => scores.get(`${x}:${y}`) ?? 0;

describe("transitivityRate == Python _profile_helpers.transitivity_rate", () => {
  it("55 in-cluster triples", () => {
    expect(transitivityRate([A, B], edge, 0.8)).toBe(0.6727272727272727);
  });
  it("is vacuously 1.0 below the 30-triple support floor", () => {
    expect(transitivityRate([A], edge, 0.8)).toBe(1.0);
  });
});
