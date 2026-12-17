/**
 * Whole-path wall of linearSumAssignment: pure TS vs routed to the Rust kernel
 * (infermap-core::linear_sum_assignment via infermap-wasm), including the
 * Float64Array packing and pair mapping the routed path adds. Costs are
 * 1 - score with scores on a 0.01 grid, so ties occur the way real score
 * matrices produce them.
 *
 * Not part of `pnpm test` (vitest only collects *.test.ts). Uses the committed
 * embedded build (scripts/build_embedded_wasm.mjs):
 *   pnpm --filter infermap exec vitest bench --run tests/bench/hungarian.bench.ts
 */
import { bench, describe } from "vitest";
import { linearSumAssignment } from "../../src/core/assignment/hungarian.js";
import { linearSumAssignmentPure } from "../../src/core/assignment/hungarian-pure.js";
import { enableInfermapWasm } from "../../src/core/wasm/index.js";
import { getInfermapBackend, setInfermapBackend } from "../../src/core/wasm/backend.js";

await enableInfermapWasm({ require: true });
const backend = getInfermapBackend()!;

let s = 42 >>> 0;
const rnd = () => (s = (s * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
const matrix = (rows: number, cols: number): number[][] =>
  Array.from({ length: rows }, () =>
    Array.from({ length: cols }, () => 1 - Math.round(rnd() * 100) / 100),
  );

const SHAPES: Array<[number, number, number]> = [
  // rows, cols, iterations
  [20, 20, 2000],
  [100, 100, 100],
  [100, 400, 20],
  [500, 500, 10],
];

for (const [rows, cols, iterations] of SHAPES) {
  const m = matrix(rows, cols);
  describe(`${rows}x${cols}`, () => {
    bench(
      "pure TS",
      () => {
        linearSumAssignmentPure(m);
      },
      { iterations, warmupIterations: Math.min(iterations, 20) },
    );
    bench(
      "routed to wasm kernel",
      () => {
        setInfermapBackend(backend);
        linearSumAssignment(m);
      },
      { iterations, warmupIterations: Math.min(iterations, 20) },
    );
  });
}
