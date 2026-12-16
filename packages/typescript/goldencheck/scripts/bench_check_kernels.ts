/**
 * Whole-path wall time of the five kernel-routed checks, pure-TS vs the
 * goldencheck-core wasm kernel: freshness, sequence detection, age validation,
 * the correlation analyzer and denial-constraint discovery. Each row times the
 * real check (profiler / analyzer / miner, including the TS-side marshaling
 * into typed arrays), 7-run median after a warm-up, on synthetic columns.
 *
 * Usage (from packages/typescript/goldencheck):
 *   pnpm exec esbuild scripts/bench_check_kernels.ts --bundle --platform=node \
 *     --format=esm --outfile=/tmp/bench_check_kernels.mjs \
 *   && node /tmp/bench_check_kernels.mjs [rows]
 */
import { TabularData } from "../src/core/data.js";
import { FreshnessProfiler } from "../src/core/profilers/freshness.js";
import { SequenceDetectionProfiler } from "../src/core/profilers/sequence-detection.js";
import { AgeValidationProfiler } from "../src/core/relations/age-validation.js";
import { analyzeCorrelations } from "../src/core/baseline/correlation.js";
import { discoverDenialConstraints } from "../src/core/denial/mine.js";
import { enableGoldencheckWasm, disableGoldencheckWasm } from "../src/core/goldencheckWasm.js";

const N = Number(process.argv[2] ?? 100_000);
let seed = 42;
const rnd = () => ((seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff);
const DAY = 86_400_000;
const iso = (ms: number) => new Date(ms).toISOString().slice(0, 10);
const now = Date.now();

const rows = Array.from({ length: N }, (_, i) => {
  const age = 18 + Math.floor(rnd() * 70);
  const a = rnd() * 100;
  const region = ["north", "south", "east", "west"][Math.floor(rnd() * 4)]!;
  return {
    id: i + 1 + (i > N / 2 ? 7 : 0),
    updated_at: iso(now - Math.floor(rnd() * 900) * DAY),
    age: rnd() < 0.02 ? age + 9 : age,
    dob: iso(now - Math.round(age * 365.25 + rnd() * 300) * DAY),
    a,
    b: a * 2 + rnd() * 30,
    c: rnd(),
    region,
    tier: rnd() < 0.8 ? { north: "gold", south: "silver", east: "bronze", west: "gold" }[region] : "silver",
    flag: rnd() < 0.5 ? "y" : "n",
  };
});
const data = new TabularData(rows);
// Denial-constraint discovery: a smaller table with an order invariant.
const dcRows = Array.from({ length: Math.min(N, 5000) }, (_, i) => {
  const start = Math.floor(rnd() * 1000);
  return {
    status: rnd() < 0.5 ? "shipped" : "open",
    order_day: start,
    ship_day: start + Math.floor(rnd() * 20),
    qty: 1 + Math.floor(rnd() * 9),
    k: i % 13,
  };
});
const dcData = new TabularData(dcRows);

const checks: Array<[string, () => unknown]> = [
  ["freshness (1 col)", () => new FreshnessProfiler().profile(data, "updated_at")],
  ["sequence (1 col)", () => new SequenceDetectionProfiler().profile(data, "id")],
  ["age validation (1 pair)", () => new AgeValidationProfiler().profile(data)],
  ["correlation analyzer", () => analyzeCorrelations(data)],
  [`denial constraints (${dcRows.length} rows)`, () => discoverDenialConstraints(dcData)],
];

const median = (xs: number[]) => xs.slice().sort((x, y) => x - y)[Math.floor(xs.length / 2)]!;
function time(fn: () => unknown): number {
  fn(); // warm-up
  const runs: number[] = [];
  for (let k = 0; k < 7; k++) {
    const t0 = performance.now();
    fn();
    runs.push(performance.now() - t0);
  }
  return median(runs);
}

console.log(`rows=${N}`);
console.log("check                              pure-TS ms   wasm ms   wasm/pure");
for (const [name, fn] of checks) {
  disableGoldencheckWasm();
  const pure = time(fn);
  enableGoldencheckWasm();
  const wasm = time(fn);
  disableGoldencheckWasm();
  console.log(
    `${name.padEnd(34)} ${pure.toFixed(2).padStart(10)} ${wasm.toFixed(2).padStart(9)} ${(wasm / pure).toFixed(2).padStart(10)}`,
  );
}
