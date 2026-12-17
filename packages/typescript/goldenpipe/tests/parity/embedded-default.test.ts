/**
 * embedded-default.test.ts — the batteries `goldenpipe` entry routes to
 * goldenpipe-core BY DEFAULT: no enableWasm() call anywhere in this file.
 *
 * Three halves, all always-on (the embedded wasm is committed, so no artifact or
 * rust toolchain is needed):
 *  - Registration: importing the entry registers the embedded backend, and the
 *    wasm compiles lazily on the first kernel call, not at import.
 *  - Leg B on the committed bytes: every goldenpipe-core golden vector family
 *    through the embedded kernel. A stale src/core/_wasm build fails here.
 *  - Default path, counted: a zero-config runDf asks the kernel for the plan
 *    (plan_pipeline, apply_scale_hints, band_of), the wiring (resolve) and the
 *    repair plan, exactly once each, and its result equals the pure-TS run. A
 *    run that bypassed the kernel would count 0 and fail.
 */
import { describe, it, expect, afterEach } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { runDf, disableWasm, isWasmEnabled, Resolver, Router, makeDecision } from "../../src/index.js";
import {
  embeddedPipeBackend,
  isEmbeddedWasmInstantiated,
  enableEmbeddedWasm,
} from "../../src/core/wasm/embedded.js";
import {
  getPipeWasmBackend,
  setPipeWasmBackend,
  type PipeWasmBackend,
} from "../../src/core/wasm/backend.js";
import { StageRegistry } from "../../src/core/engine/registry.js";
import { makePipeContext, makePipelineConfig, makeStageSpec, stage, StageStatus } from "../../src/core/models.js";
import { severityGate, rowCountGate } from "../../src/core/decisions.js";
import { computeAutoConfig } from "../../src/core/pipeline.js";

// Captured at module load, before any test touches the slot.
const registeredAtImport = getPipeWasmBackend();
const instantiatedAtImport = isEmbeddedWasmInstantiated();

const VEC = (name: string) =>
  fileURLToPath(
    new URL(`../../../../rust/extensions/goldenpipe-core/tests/vectors/${name}.json`, import.meta.url),
  );
const FAMILIES: Record<string, keyof PipeWasmBackend> = {
  resolve: "resolveJson",
  apply_decision: "applyDecisionJson",
  evaluate_builtin: "evaluateBuiltinJson",
  auto_config: "autoConfigJson",
  skip_if: "skipIfFalsyJson",
  plan_pipeline: "planPipelineJson",
  apply_scale_hints: "applyScaleHintsJson",
  band_of: "bandOfJson",
  build_repair_plan: "buildRepairPlanJson",
};

type Counts = Record<keyof PipeWasmBackend, number>;
function counting(b: PipeWasmBackend): { backend: PipeWasmBackend; counts: Counts } {
  const counts = Object.fromEntries(Object.keys(FAMILIES).map((f) => [FAMILIES[f], 0])) as Counts;
  const backend = Object.fromEntries(
    (Object.keys(b) as Array<keyof PipeWasmBackend>).map((k) => [
      k,
      (s: string) => {
        counts[k]++;
        return b[k](s);
      },
    ]),
  ) as unknown as PipeWasmBackend;
  return { backend, counts };
}

/** Deterministic person-ish rows with real duplicates and repairable columns. */
export function sampleRows(n: number): Array<Record<string, string>> {
  const first = ["John", "Jon", "Jane", "Ana", "José", "Robert", "Bob", "Maria"];
  const last = ["Smith", "Doe", "Jones", "Garcia", "Lee", "Brown"];
  const city = ["Boston", "Austin", "Denver", "Salem"];
  const rows: Array<Record<string, string>> = [];
  for (let i = 0; i < n; i++) {
    const base = Math.floor(i / 2); // every row has a near-duplicate partner
    const f = first[base % first.length]!;
    const l = last[(base * 7) % last.length]!;
    rows.push({
      first_name: i % 2 ? f.toUpperCase() : f,
      last_name: l,
      email: `${f.toLowerCase()}.${l.toLowerCase()}${base}@Example.com${i % 3 === 0 ? " " : ""}`,
      phone: i % 2 ? `(555) ${String(1000 + base).padStart(4, "0")}` : `555-${String(1000 + base).padStart(4, "0")}`,
      city: city[base % city.length]!,
    });
  }
  return rows;
}

/** Wall-clock fields: the only part of a run allowed to differ between two runs. */
const CLOCK_KEYS = new Set(["timing", "createdAt", "created_at", "elapsed", "elapsedMs", "durationMs"]);

/** The run, minus wall-clock fields. */
function comparable(r: Awaited<ReturnType<typeof runDf>>): unknown {
  return JSON.parse(JSON.stringify(r, (k, v) => (CLOCK_KEYS.has(k) ? undefined : v)));
}

afterEach(() => enableEmbeddedWasm());

describe("batteries entry registers goldenpipe-core by default", () => {
  it("the import registered the embedded backend; nothing compiled yet", () => {
    expect(registeredAtImport).toBe(embeddedPipeBackend);
    expect(instantiatedAtImport).toBe(false);
    expect(isWasmEnabled()).toBe(true);
  });

  it("disableWasm() returns to pure TS", () => {
    disableWasm();
    expect(getPipeWasmBackend()).toBeNull();
    expect(isWasmEnabled()).toBe(false);
  });
});

describe("Leg B on the committed embedded wasm == goldenpipe-core golden vectors", () => {
  for (const [family, method] of Object.entries(FAMILIES)) {
    it(`${family} vectors`, () => {
      const cases = JSON.parse(readFileSync(VEC(family), "utf8")) as Array<{ input: unknown; expected: unknown }>;
      expect(cases.length).toBeGreaterThan(0);
      for (const { input, expected } of cases) {
        expect(JSON.parse(embeddedPipeBackend[method](JSON.stringify(input)))).toEqual(expected);
      }
    });
  }
});

describe("default runDf reaches the kernel (counted) and matches pure TS", () => {
  for (const n of [40, 500]) {
    it(`zero-config runDf at ${n} rows`, async () => {
      const rows = sampleRows(n);
      const c = counting(getPipeWasmBackend()!);
      setPipeWasmBackend(c.backend);
      const viaKernel = await runDf(rows);

      disableWasm();
      const viaPure = await runDf(rows);

      expect(viaKernel.status).toBe("success");
      expect(comparable(viaKernel)).toEqual(comparable(viaPure));
      const plan = viaPure.artifacts["repair_plan"] as { repairs: unknown[] } | undefined;
      expect(plan?.repairs.length ?? 0).toBeGreaterThan(0); // the repair call is not vacuous
      expect(c.counts).toMatchObject({
        planPipelineJson: 1,
        applyScaleHintsJson: 1,
        bandOfJson: 1,
        resolveJson: 1,
        buildRepairPlanJson: 1,
      });
    });
  }

  it("the other planner seams (router, gates, auto-config, skip_if) reach the kernel too", async () => {
    const c = counting(embeddedPipeBackend);
    setPipeWasmBackend(c.backend);

    const reg = new StageRegistry();
    reg.register(stage({ name: "a", produces: ["x"], consumes: [] }, async () => ({ status: StageStatus.SUCCESS })));
    reg.register(stage({ name: "b", produces: [], consumes: [] }, async () => ({ status: StageStatus.SUCCESS })));
    const plan = Resolver.resolve(
      makePipelineConfig({ pipeline: "t", stages: [makeStageSpec("a"), makeStageSpec({ use: "b", skipIf: "x" })] }),
      reg,
    );
    const ctx = makePipeContext({ metadata: { input_rows: 1 } });
    const next = Router.apply(makeDecision({ skip: ["b"], reason: "r" }), plan.stages, ctx, reg);
    expect(next.map((p) => p.name)).toEqual(["a"]);
    expect(rowCountGate(ctx)?.skip).toEqual(["goldenmatch.dedupe"]);
    expect(severityGate(ctx)).toBeNull();
    expect(computeAutoConfig(reg, {}).stages).toEqual([]);
    // skip_if goes through the runner
    const { Runner } = await import("../../src/core/engine/runner.js");
    const res = await new Runner(reg).run(plan, makePipeContext());
    expect(res["b"]?.status).toBe(StageStatus.SKIPPED); // missing artifact goes to the kernel as null
    // a non-empty Map is truthy; JSON would flatten it to {} (falsy), so pure TS judges it
    const withMap = await new Runner(reg).run(plan, makePipeContext({ artifacts: { x: new Map([[1, 1]]) } }));
    expect(withMap["b"]?.status).toBe(StageStatus.SUCCESS);

    // the spec's camelCase skipIf / onError survive the kernel round trip
    expect(plan.stages[1]!.spec.skipIf).toBe("x");
    const abortPlan = Resolver.resolve(
      makePipelineConfig({ pipeline: "t", stages: [makeStageSpec({ use: "a", onError: "abort" })] }),
      reg,
    );
    expect(abortPlan.stages[0]!.spec.onError).toBe("abort");

    expect(c.counts).toMatchObject({
      resolveJson: 2,
      applyDecisionJson: 1,
      evaluateBuiltinJson: 2,
      autoConfigJson: 1,
      skipIfFalsyJson: 1,
    });
  });
});
