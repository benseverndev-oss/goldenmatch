/**
 * Two goldencheck TS checks that used to diverge from the Python reference:
 *
 * - Age validation's REFERENCE DATE: Python measures age at the latest date on or
 *   before today in the first other date column that has one
 *   (`age_validation._reference_date`), not at today.
 * - The drift detector's Cramer's V: Python's drift `_compute_correlation` reads
 *   `_cramers_v_value` (Yates for 2x2, Bergsma-Wicher bias correction,
 *   rounded; weak values included since the strong-to-weak break fix, null\n *   only when undefined); TS used an uncorrected V.
 *
 * Vectors are emitted by the Python reference
 * (`packages/python/goldencheck/scripts/gen_check_kernel_vectors_js.py`,
 * sections `ageReference` and `driftCramers`).
 */
import { describe, it, expect, afterEach, vi } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import { enableGoldencheckWasm, disableGoldencheckWasm } from "../../src/core/goldencheckWasm.js";
import {
  getGoldencheckWasmBackend,
  setGoldencheckWasmBackend,
  type GoldencheckWasmBackend,
} from "../../src/core/goldencheckWasmBackend.js";
import {
  AgeValidationProfiler,
  ageReferenceEpochDays,
} from "../../src/core/relations/age-validation.js";
import { runDriftChecks } from "../../src/core/drift/detector.js";
import type { BaselineProfile } from "../../src/core/baseline/models.js";
import { TabularData } from "../../src/core/data.js";

const here = dirname(fileURLToPath(import.meta.url));
const fx = JSON.parse(readFileSync(resolve(here, "fixtures/check_kernel_vectors.json"), "utf8"));

type Method = keyof GoldencheckWasmBackend;

/** Enable the wasm backend behind a proxy that counts calls per method. */
function countingKernel(): Record<string, number> {
  enableGoldencheckWasm();
  const real = getGoldencheckWasmBackend()!;
  const calls: Record<string, number> = {};
  const proxy = new Proxy(real, {
    get(target, prop: string) {
      const v = target[prop as Method];
      if (typeof v !== "function") return v;
      return (...args: unknown[]) => {
        calls[prop] = (calls[prop] ?? 0) + 1;
        return (v as (...a: unknown[]) => unknown).apply(target, args);
      };
    },
  });
  setGoldencheckWasmBackend(proxy);
  return calls;
}

/** Column-major vector -> row records. */
function toRows(columns: Record<string, unknown[]>): Record<string, unknown>[] {
  const names = Object.keys(columns);
  const n = columns[names[0]!]!.length;
  return Array.from({ length: n }, (_, i) =>
    Object.fromEntries(names.map((c) => [c, columns[c]![i]])),
  );
}

afterEach(() => {
  disableGoldencheckWasm();
  vi.useRealTimers();
});

describe("age validation reference date == Python _reference_date", () => {
  for (const c of fx.ageReference as {
    name: string;
    columns: Record<string, (string | null)[]>;
    dobCols: string[];
    todayEpochDays: number;
    expected: number;
  }[]) {
    it(c.name, () => {
      const data = new TabularData(toRows(c.columns));
      expect(ageReferenceEpochDays(data, c.dobCols, c.todayEpochDays)).toBe(c.expected);
    });
  }

  it("the profiler measures age at the reference date, on both paths", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 5, 15, 12));
    // Ages are right as of 2000-06-15 (the visit column), 26 years off today.
    const rows = Array.from({ length: 40 }, (_, i) => ({
      age: 30,
      dob: "1970-06-15",
      visit: i === 0 ? "2000-06-15" : "1999-01-01",
    }));
    const withVisit = new TabularData(rows);
    const noVisit = new TabularData(rows.map(({ age, dob }) => ({ age, dob })));
    for (const wasm of [true, false]) {
      const calls = wasm ? countingKernel() : {};
      expect(new AgeValidationProfiler().profile(withVisit)).toEqual([]);
      const today = new AgeValidationProfiler().profile(noVisit);
      expect(today.map((f) => f.affectedRows)).toEqual([40]);
      if (wasm) expect(calls["ageMismatch"]).toBe(2);
      disableGoldencheckWasm();
    }
  });
});

describe("drift Cramer's V == Python _compute_correlation('cramers_v')", () => {
  // A strong baseline entry far above any real V, so every computed current value
  // surfaces as a correlation_break carrying `current_value`.
  const baseline: BaselineProfile = {
    sourceFilename: null,
    rowCount: 0,
    columnCount: 2,
    stats: {},
    functionalDeps: [],
    candidateKeys: [],
    temporalOrders: [],
    correlations: [{ col1: "x", col2: "y", method: "cramers_v", value: 5, strength: "strong" }],
    patterns: {},
    confidencePriors: {},
    semanticTypes: {},
  };

  const currentValue = (data: TabularData): number | null => {
    const brk = runDriftChecks(data, baseline).filter((f) => f.check === "correlation_break");
    expect(brk.length).toBeLessThanOrEqual(1);
    return brk.length === 0 ? null : (brk[0]!.metadata!["current_value"] as number);
  };

  for (const c of fx.driftCramers as {
    name: string;
    x: (string | null)[];
    y: (string | null)[];
    expected: number | null;
  }[]) {
    it(c.name, () => {
      const data = new TabularData(toRows({ x: c.x, y: c.y }));
      const calls = countingKernel();
      const kernel = currentValue(data);
      if (c.expected !== null) expect(calls["chi2ContingencyStat"] ?? 0).toBeGreaterThanOrEqual(1);
      disableGoldencheckWasm();
      const pure = currentValue(data);
      expect(kernel).toBe(c.expected);
      expect(pure).toBe(c.expected);
    });
  }
});
