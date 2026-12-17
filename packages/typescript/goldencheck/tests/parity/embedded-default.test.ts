/**
 * embedded-default.test.ts — the batteries `goldencheck` entry routes to
 * goldencheck-core BY DEFAULT: no enableGoldencheckWasm() call anywhere in this
 * file.
 *
 * Always on (the embedded wasm is committed, so no artifact or rust toolchain is
 * needed):
 *  - Registration: importing the entry registers the backend, and the wasm
 *    compiles lazily on the first kernel call, not at import.
 *  - Default path, counted: a zero-config `scanData` asks the kernel for
 *    freshness, sequence, age, functional dependencies (strict + approximate +
 *    violation rows), near-duplicate values and composite keys; `createBaseline`
 *    for pearson / chi2 / Benford; `discoverDenialConstraints` for the DC
 *    evidence. Each result equals the pure-TS run. A path that bypassed the
 *    kernel would count 0 and fail. (Drift's Benford call is counted by
 *    age-reference-drift-cramers.parity.test.ts.)
 * The kernel itself is held to the Python reference by
 * goldencheck-wasm.parity.test.ts and check-kernels.parity.test.ts (both replay
 * vectors through these same committed bytes).
 */
import { describe, it, expect, afterAll } from "vitest";
import {
  scanData,
  createBaseline,
  discoverDenialConstraints,
  TabularData,
  disableGoldencheckWasm,
  isGoldencheckWasmInstantiated,
} from "../../src/index.js";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { readFile } from "../../src/node/reader.js";
import {
  getGoldencheckWasmBackend,
  setGoldencheckWasmBackend,
  type GoldencheckWasmBackend,
} from "../../src/core/goldencheckWasmBackend.js";

const FIXTURES_DIR = join(dirname(fileURLToPath(import.meta.url)), "..", "fixtures");

// Captured at module load, before any test touches the slot.
const registeredAtImport = getGoldencheckWasmBackend();
const instantiatedAtImport = isGoldencheckWasmInstantiated();

type Method = keyof GoldencheckWasmBackend;

/** Wrap the backend the entry registered AT IMPORT in a call-counting proxy. */
function countingDefault(): Record<string, number> {
  const real = registeredAtImport!;
  const calls: Record<string, number> = {};
  setGoldencheckWasmBackend(
    new Proxy(real, {
      get(target, prop: string) {
        const v = target[prop as Method];
        if (typeof v !== "function") return v;
        return (...args: unknown[]) => {
          calls[prop] = (calls[prop] ?? 0) + 1;
          return (v as (...a: unknown[]) => unknown).apply(target, args);
        };
      },
    }),
  );
  return calls;
}

/**
 * Deterministic mixed table (same shape as scripts/bench_default_routing.mjs):
 * ids with a gap, dates, an age/dob pair, correlated numerics, a categorical FD
 * (region -> tier) with a few violations, near-duplicate cities, emails.
 */
export function mixedRows(n: number): Array<Record<string, string | number | null>> {
  let seed = 42;
  const rnd = () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
  const DAY = 86_400_000;
  const NOW = Date.UTC(2026, 11, 1);
  const iso = (ms: number) => new Date(ms).toISOString().slice(0, 10);
  const cities = ["Boston", "boston", "Bostn", "Austin", "Austn", "Denver", "Salem", "Dallas"];
  const regions = ["north", "south", "east", "west"];
  const tierOf: Record<string, string> = { north: "gold", south: "silver", east: "bronze", west: "gold" };
  const out: Array<Record<string, string | number | null>> = [];
  for (let i = 0; i < n; i++) {
    const age = 18 + Math.floor(rnd() * 70);
    const a = rnd() * 100;
    const region = regions[Math.floor(rnd() * 4)]!;
    out.push({
      id: i + 1 + (i > n / 2 ? 7 : 0),
      updated_at: iso(NOW - Math.floor(rnd() * 900) * DAY),
      age: rnd() < 0.02 ? age + 9 : age,
      dob: iso(NOW - Math.round(age * 365.25 + rnd() * 300) * DAY),
      a: Math.round(a * 1000) / 1000,
      b: Math.round((a * 2 + rnd() * 30) * 1000) / 1000,
      amount: Math.round(Math.exp(rnd() * 8) * 100) / 100,
      region,
      tier: rnd() < 0.97 ? tierOf[region]! : "silver",
      city: cities[Math.floor(rnd() * cities.length)]!,
      email: rnd() < 0.03 ? "not-an-email" : `user${i % 5000}@example.com`,
      status: rnd() < 0.05 ? null : rnd() < 0.5 ? "open" : "closed",
    });
  }
  return out;
}

/** No single-column key, so the composite-key search runs: (order, line) is. */
function keylessRows(n: number): Array<Record<string, number | string>> {
  return Array.from({ length: n }, (_, i) => ({
    order: Math.floor(i / 4),
    line: i % 4,
    sku: ["a", "b", "c", "d", "e"][(i * 3) % 5]!,
  }));
}

/** Run `fn` on the default (kernel) path, counting calls, then on pure TS. */
function bothPaths<T>(fn: () => T): { kernel: T; pure: T; calls: Record<string, number> } {
  const calls = countingDefault();
  const kernel = fn();
  disableGoldencheckWasm();
  const pure = fn();
  setGoldencheckWasmBackend(registeredAtImport!); // back to the import-time default
  return { kernel, pure, calls };
}

const expectReached = (calls: Record<string, number>, methods: Method[]) => {
  for (const m of methods) expect(calls[m] ?? 0, `${m} not reached`).toBeGreaterThan(0);
};

describe("batteries goldencheck entry: goldencheck-core by default", () => {
  afterAll(() => disableGoldencheckWasm());

  it("importing the entry registers the kernel and compiles nothing yet", () => {
    expect(registeredAtImport).not.toBeNull();
    expect(instantiatedAtImport).toBe(false);
  });

  for (const n of [400, 2000]) {
    it(`zero-config scanData (${n} rows) reaches the check kernels; output == pure TS`, { timeout: 30_000 }, () => {
      const data = new TabularData(mixedRows(n));
      const { kernel, pure, calls } = bothPaths(() => scanData(data));
      expect(isGoldencheckWasmInstantiated()).toBe(true);
      expectReached(calls, [
        "dateFreshness",
        "sequenceAnalysis",
        "ageMismatch",
        "discoverFunctionalDependencies",
        "discoverApproximateFds",
        "fdViolationRows",
        "nearDuplicateClusters",
      ]);
      expect(kernel.findings.length).toBeGreaterThan(0);
      expect(JSON.stringify(kernel)).toBe(JSON.stringify(pure));
    });
  }

  it("zero-config scanData on a keyless table reaches compositeKeySearch; output == pure TS", () => {
    const data = new TabularData(keylessRows(400));
    const { kernel, pure, calls } = bothPaths(() => scanData(data));
    expectReached(calls, ["compositeKeySearch"]);
    expect(JSON.stringify(kernel)).toBe(JSON.stringify(pure));
  });

  it("createBaseline reaches pearson / chi2 / Benford; output == pure TS", () => {
    const data = new TabularData(mixedRows(2000));
    const { kernel, pure, calls } = bothPaths(() => createBaseline(data));
    expectReached(calls, ["pearsonR", "chi2ContingencyStat", "benfordLeadingDigits"]);
    expect(JSON.stringify(kernel)).toBe(JSON.stringify(pure));
  });

  it("discoverDenialConstraints reaches the DC evidence kernels; output == pure TS", () => {
    // The committed DC fixture (180 rows, clear DCs; denial.parity.test.ts pins
    // its rendered output to Python's), so the comparison is not vacuous.
    const data = readFile(join(FIXTURES_DIR, "denial_constraints.csv"));
    const { kernel, pure, calls } = bothPaths(() => discoverDenialConstraints(data));
    expectReached(calls, ["dcRowEvidence", "dcPairEvidence"]);
    expect(kernel.length).toBeGreaterThan(0);
    expect(JSON.stringify(kernel.map((d) => d.render()))).toBe(
      JSON.stringify(pure.map((d) => d.render())),
    );
  }, 30_000);
});
