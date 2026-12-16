import { describe, it, expect, afterEach } from "vitest";
import {
  linearSumAssignment,
  optimalAssign,
} from "../../src/core/assignment/hungarian.js";
import { linearSumAssignmentPure } from "../../src/core/assignment/hungarian-pure.js";
import {
  setInfermapBackend,
  type InfermapBackend,
} from "../../src/core/wasm/backend.js";

const totalCost = (
  matrix: number[][],
  pairs: Array<{ row: number; col: number }>
): number => pairs.reduce((sum, p) => sum + matrix[p.row]![p.col]!, 0);

describe("linearSumAssignment", () => {
  it("handles empty matrix", () => {
    expect(linearSumAssignment([])).toEqual([]);
    expect(linearSumAssignment([[]])).toEqual([]);
  });

  it("solves a 2x2 min-cost assignment", () => {
    // Optimal: (0,1)+(1,0) = 1 + 2 = 3; alternative (0,0)+(1,1) = 4 + 3 = 7
    const cost = [
      [4, 1],
      [2, 3],
    ];
    const pairs = linearSumAssignment(cost);
    expect(pairs).toHaveLength(2);
    expect(totalCost(cost, pairs)).toBe(3);
  });

  it("solves a 3x3 known case", () => {
    // Optimal: (0,0)=10 + (1,2)=7 + (2,1)=16 = 33
    const cost = [
      [10, 19, 8],
      [10, 18, 7],
      [13, 16, 9],
    ];
    const pairs = linearSumAssignment(cost);
    expect(pairs).toHaveLength(3);
    expect(totalCost(cost, pairs)).toBe(33);
  });

  it("handles rectangular wide matrix (more cols than rows)", () => {
    // 2 rows, 3 cols — pick the 2 cheapest disjoint assignments
    const cost = [
      [5, 1, 9],
      [9, 9, 2],
    ];
    const pairs = linearSumAssignment(cost);
    expect(pairs).toHaveLength(2);
    // Best: (0,1)=1 + (1,2)=2 = 3
    expect(totalCost(cost, pairs)).toBe(3);
  });

  it("handles rectangular tall matrix (more rows than cols)", () => {
    const cost = [
      [5, 1],
      [9, 9],
      [2, 4],
    ];
    const pairs = linearSumAssignment(cost);
    expect(pairs).toHaveLength(2);
    // Best: (0,1)=1 + (2,0)=2 = 3
    expect(totalCost(cost, pairs)).toBe(3);
    // Row 1 should be dropped (padded)
    expect(pairs.find((p) => p.row === 1)).toBeUndefined();
  });

  it("returns pairs sorted by (row, col)", () => {
    const cost = [
      [0, 1, 2],
      [1, 0, 2],
      [2, 1, 0],
    ];
    const pairs = linearSumAssignment(cost);
    for (let i = 1; i < pairs.length; i++) {
      expect(pairs[i]!.row).toBeGreaterThanOrEqual(pairs[i - 1]!.row);
    }
  });
});

describe("optimalAssign (score-matrix wrapper)", () => {
  it("returns empty on empty input", () => {
    expect(optimalAssign([])).toEqual([]);
    expect(optimalAssign([[]])).toEqual([]);
  });

  it("filters by minConfidence", () => {
    // Scores so low that all pairs fall below threshold
    const scores = [
      [0.1, 0.2],
      [0.15, 0.05],
    ];
    expect(optimalAssign(scores, 0.3)).toEqual([]);
  });

  it("keeps pairs above threshold and rounds score", () => {
    const scores = [
      [0.9, 0.1],
      [0.1, 0.85],
    ];
    const out = optimalAssign(scores, 0.3);
    expect(out).toEqual([
      { sourceIdx: 0, targetIdx: 0, score: 0.9 },
      { sourceIdx: 1, targetIdx: 1, score: 0.85 },
    ]);
  });

  it("prefers higher-score pairings", () => {
    const scores = [
      [0.3, 0.9],
      [0.95, 0.4],
    ];
    const out = optimalAssign(scores, 0.3);
    // Optimal: (0,1)=0.9 + (1,0)=0.95 = 1.85 > (0,0)+(1,1)=0.7
    expect(out).toHaveLength(2);
    const sum = out.reduce((s, p) => s + p.score, 0);
    expect(sum).toBeCloseTo(1.85, 4);
  });
});

// Routing seam (no wasm artifact needed): a stub backend that unpacks the flat
// matrix and answers with the pure port proves linearSumAssignment packs the
// matrix row-major, sends NaN for ragged holes, and maps the flat pair buffer
// back, and that it crosses exactly once per non-empty call.
describe("linearSumAssignment backend routing", () => {
  afterEach(() => setInfermapBackend(null));

  function stub(): { calls: Array<{ flat: number[]; rows: number; cols: number }> } {
    const calls: Array<{ flat: number[]; rows: number; cols: number }> = [];
    const be = {
      linearSumAssignment(cost: Float64Array, rows: number, cols: number): Uint32Array {
        const flat = Array.from(cost);
        calls.push({ flat, rows, cols });
        const m = Array.from({ length: rows }, (_, i) => flat.slice(i * cols, (i + 1) * cols));
        const ps = linearSumAssignmentPure(m);
        return Uint32Array.from(ps.flatMap((p) => [p.row, p.col]));
      },
    } as unknown as InfermapBackend;
    setInfermapBackend(be);
    return { calls };
  }

  it("routes through the backend and matches the pure answer", () => {
    const { calls } = stub();
    const cost = [
      [10, 19, 8],
      [10, 18, 7],
      [13, 16, 9],
    ];
    const got = linearSumAssignment(cost);
    expect(calls).toHaveLength(1);
    expect(calls[0]).toMatchObject({ rows: 3, cols: 3, flat: cost.flat() });
    setInfermapBackend(null);
    expect(got).toEqual(linearSumAssignment(cost));
  });

  it("packs ragged rows as NaN and keeps the pure result", () => {
    const { calls } = stub();
    const cost = [[0.1, 0.5], [0.3], [0.2, 0.2]];
    const got = linearSumAssignment(cost);
    expect(calls[0]!.flat.slice(2, 4)).toEqual([0.3, Number.NaN]);
    expect(got).toEqual(linearSumAssignmentPure(cost));
  });

  it("does not cross for empty input, and optimalAssign crosses once", () => {
    const { calls } = stub();
    expect(linearSumAssignment([])).toEqual([]);
    expect(linearSumAssignment([[]])).toEqual([]);
    expect(calls).toHaveLength(0);
    optimalAssign([[0.9, 0.1], [0.1, 0.9]]);
    expect(calls).toHaveLength(1);
  });
});
