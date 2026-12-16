/**
 * Check kernels: kernel == Python reference, and the TS checks really reach it.
 *
 * Five TS checks route to goldencheck-core through goldencheck-wasm when
 * `enableGoldencheckWasm()` is on: freshness (`date_freshness`), sequence
 * detection (`sequence_analysis`), age validation (`age_mismatch`), correlation
 * (`pearson_r` + `chi2_contingency_stat`) and denial-constraint evidence
 * (`dc_row_evidence` / `dc_pair_evidence`).
 *
 * `fixtures/check_kernel_vectors.json` is emitted by the PYTHON reference with
 * native kernels off (`packages/python/goldencheck/scripts/
 * gen_check_kernel_vectors_js.py`). Each test replays the vectors through the
 * wasm kernel (calls counted, so a bypassed kernel fails) and through the pure-TS
 * fallback; both must equal the Python output.
 */
import { describe, it, expect, afterEach } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join, resolve } from "node:path";
import { enableGoldencheckWasm, disableGoldencheckWasm } from "../../src/core/goldencheckWasm.js";
import {
  getGoldencheckWasmBackend,
  setGoldencheckWasmBackend,
  type GoldencheckWasmBackend,
} from "../../src/core/goldencheckWasmBackend.js";
import {
  ageMismatch,
  chi2ContingencyStat,
  dateFreshness,
  pearsonR,
  sequenceAnalysis,
} from "../../src/core/checkKernels.js";
import { toDcKernelArgs, type PredSpec } from "../../src/core/denial/evidence.js";
import { analyzeCorrelations } from "../../src/core/baseline/correlation.js";
import { discoverDenialConstraints } from "../../src/core/denial/mine.js";
import { FreshnessProfiler } from "../../src/core/profilers/freshness.js";
import { SequenceDetectionProfiler } from "../../src/core/profilers/sequence-detection.js";
import { AgeValidationProfiler } from "../../src/core/relations/age-validation.js";
import { TabularData } from "../../src/core/data.js";
import { readFile } from "../../src/node/reader.js";

const here = dirname(fileURLToPath(import.meta.url));
const fx = JSON.parse(readFileSync(resolve(here, "fixtures/check_kernel_vectors.json"), "utf8"));
const FIXTURES_DIR = join(here, "..", "fixtures");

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

/** Run `fn` on the wasm kernel (asserting it was called) and on the pure-TS path. */
function bothPaths<T>(fn: () => T, method: Method, minCalls = 1): { kernel: T; pure: T } {
  const calls = countingKernel();
  const kernel = fn();
  expect(calls[method] ?? 0).toBeGreaterThanOrEqual(minCalls);
  disableGoldencheckWasm();
  const pure = fn();
  return { kernel, pure };
}

const f64 = (xs: readonly (number | null)[]) => Float64Array.from(xs, (v) => (v === null ? NaN : v));

describe("check kernels: wasm == Python reference == pure-TS", () => {
  afterEach(() => disableGoldencheckWasm());

  it("date_freshness", () => {
    const run = () => fx.freshness.map((c: any) => dateFreshness(f64(c.epochMs), c.nowMs));
    const { kernel, pure } = bothPaths(run, "dateFreshness", fx.freshness.length);
    const want = fx.freshness.map((c: any) => c.expected);
    expect(kernel).toEqual(want);
    expect(pure).toEqual(want);
  });

  it("sequence_analysis", () => {
    const run = () => fx.sequence.map((c: any) => sequenceAnalysis(Float64Array.from(c.values)));
    const { kernel, pure } = bothPaths(run, "sequenceAnalysis", fx.sequence.length);
    const want = fx.sequence.map((c: any) => c.expected);
    expect(kernel).toEqual(want);
    expect(pure).toEqual(want);
  });

  it("age_mismatch", () => {
    const run = () =>
      fx.age.map((c: any) => {
        const n = c.actual.length;
        const actual = new Float64Array(n);
        const dob = new Int32Array(n);
        const valid = new Uint8Array(n);
        for (let i = 0; i < n; i++) {
          if (c.actual[i] === null || c.dobDays[i] === null) continue;
          actual[i] = c.actual[i];
          dob[i] = c.dobDays[i];
          valid[i] = 1;
        }
        return ageMismatch(actual, dob, valid, c.refEpochDays);
      });
    const { kernel, pure } = bothPaths(run, "ageMismatch", fx.age.length);
    const want = fx.age.map((c: any) => c.expected);
    expect(kernel).toEqual(want);
    expect(pure).toEqual(want);
  });

  it("pearson_r", () => {
    const run = () => fx.pearson.map((c: any) => pearsonR(f64(c.x), f64(c.y)));
    const { kernel, pure } = bothPaths(run, "pearsonR", fx.pearson.length);
    const want: number[] = fx.pearson.map((c: any) => c.expected);
    // Numerically equivalent, not bit-exact: Python 3.12+ `sum()` compensates
    // (Neumaier), the kernel sums plainly, so r can differ in the last ulps. The
    // emitted value is round(r, 6), which the analyzer test below checks exactly.
    // The pure-TS mirror is bit-identical to the kernel.
    kernel.forEach((r: number, i: number) => expect(Math.abs(r - want[i]!)).toBeLessThan(1e-12));
    expect(pure).toEqual(kernel);
  });

  it("chi2_contingency_stat", () => {
    const run = () =>
      fx.chi2.map((c: any) => chi2ContingencyStat(f64(c.values), c.nrows, c.ncols));
    const { kernel, pure } = bothPaths(run, "chi2ContingencyStat", fx.chi2.length);
    const want = fx.chi2.map((c: any) => c.expected);
    expect(kernel).toEqual(want);
    expect(pure).toEqual(want);
  });

  it("denial-constraint evidence (both passes)", () => {
    const d = fx.denial;
    const args = toDcKernelArgs(d.cols, d.nulls, d.predSpec as PredSpec[], d.n);
    const asPairs = (m: Map<bigint, number>) =>
      [...m.entries()].sort((a, b) => (a[0] < b[0] ? -1 : 1)).map(([k, v]) => [String(k), v]);

    const calls = countingKernel();
    const backend = getGoldencheckWasmBackend()!;
    expect(asPairs(backend.dcRowEvidence(args, d.n))).toEqual(d.rowExpected);
    expect(asPairs(backend.dcPairEvidence(args, d.sampleIdx))).toEqual(d.pairExpected);
    expect(calls["dcRowEvidence"]).toBe(1);
    expect(calls["dcPairEvidence"]).toBe(1);
  });
});

describe("the TS checks reach the kernel when wasm is enabled", () => {
  afterEach(() => disableGoldencheckWasm());

  it("correlation analyzer == Python analyze_correlations, through the kernels", () => {
    const data = new TabularData(fx.correlation.records);
    const sorted = (es: any[]) =>
      [...es].sort((a, b) =>
        `${a.method}|${a.col1}|${a.col2}`.localeCompare(`${b.method}|${b.col1}|${b.col2}`),
      );
    const calls = countingKernel();
    const kernel = sorted(analyzeCorrelations(data));
    expect(calls["pearsonR"]).toBeGreaterThan(0);
    expect(calls["chi2ContingencyStat"]).toBeGreaterThan(0);
    disableGoldencheckWasm();
    const pure = sorted(analyzeCorrelations(data));
    expect(kernel).toEqual(fx.correlation.expected);
    expect(pure).toEqual(fx.correlation.expected);
  });

  it("denial-constraint discovery renders the Python DCs through the kernel", () => {
    const expected = JSON.parse(
      readFileSync(join(FIXTURES_DIR, "denial_constraints.expected.json"), "utf-8"),
    );
    const data = readFile(join(FIXTURES_DIR, "denial_constraints.csv"));
    const calls = countingKernel();
    const rendered = discoverDenialConstraints(data).map((dc) => dc.render());
    expect(calls["dcRowEvidence"]).toBeGreaterThan(0);
    expect(calls["dcPairEvidence"]).toBeGreaterThan(0);
    expect(rendered).toEqual(expected);
  });

  it("freshness, sequence and age profilers: same findings on both paths", () => {
    const iso = (d: number) => new Date(Date.now() + d * 86_400_000).toISOString().slice(0, 10);
    const rows = Array.from({ length: 80 }, (_, i) => ({
      id: i < 40 ? i + 1 : i + 6, // gap 41..45
      updated_at: i === 3 ? iso(30) : iso(-400 - i),
      age: i % 7 === 0 ? 99 : 30,
      dob: iso(-Math.round(30 * 365.25)),
    }));
    const data = new TabularData(rows);
    const run = () => [
      new FreshnessProfiler().profile(data, "updated_at"),
      new SequenceDetectionProfiler().profile(data, "id"),
      new AgeValidationProfiler().profile(data),
    ];
    const calls = countingKernel();
    const kernel = run();
    expect(calls["dateFreshness"]).toBe(1);
    expect(calls["sequenceAnalysis"]).toBeGreaterThanOrEqual(1);
    expect(calls["ageMismatch"]).toBe(1);
    disableGoldencheckWasm();
    const pure = run();
    expect(kernel).toEqual(pure);
    expect(kernel.map((fs) => fs.map((f) => f.check))).toEqual([
      ["future_dated"],
      ["sequence_detection"],
      ["cross_column"],
    ]);
  });
});
