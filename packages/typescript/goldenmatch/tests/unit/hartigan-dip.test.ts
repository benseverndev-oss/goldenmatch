/**
 * `hartiganDip` against Python's owned `goldenmatch.core._dip.hartigan_dip`
 * (itself byte-identical to `diptest.dipstat`). Expected values were computed
 * with the Python kernel on the same inputs; the comparison is exact.
 */
import { describe, expect, it } from "vitest";
import { hartiganDip } from "../../src/core/hartiganDip.js";

const ramp = Array.from({ length: 51 }, (_, i) => i / 50);
const bimodal = [
  ...Array.from({ length: 30 }, (_, i) => 0.1 + 0.001 * i),
  ...Array.from({ length: 30 }, (_, i) => 0.9 + 0.001 * i),
];
const skewed = Array.from({ length: 120 }, (_, i) => ((i * 7919) % 101) / 101);
const scores = [
  0.81, 0.83, 0.85, 0.9, 0.92, 0.95, 1.0, 1.0, 1.0, 0.99, 0.88, 0.87, 0.86, 0.84, 0.97, 0.98,
  0.91, 0.93, 0.94, 0.96, 0.89, 0.82, 1.0, 1.0, 0.8, 0.85, 0.86, 0.9, 0.95, 0.99, 1.0,
];

const CASES: [string, number[], number][] = [
  ["empty", [], 0.0],
  ["single", [0.9], 0.0],
  ["ties", new Array(40).fill(1.0), 0.0],
  ["two_values", [...new Array(10).fill(0.8), ...new Array(30).fill(1.0)], 0.125],
  ["ramp", ramp, 0.009803921568627503],
  ["bimodal", bimodal, 0.2409375],
  ["skewed", skewed, 0.01443089430894311],
  ["scores", scores, 0.04377880184331796],
];

describe("hartiganDip == Python _dip.hartigan_dip", () => {
  for (const [name, xs, want] of CASES) {
    it(name, () => {
      expect(hartiganDip(xs)).toBe(want);
    });
  }
});
