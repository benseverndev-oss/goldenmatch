/**
 * repair-wasm-routing.test.ts — plan step 5b: repair.ts asks goldenpipe-core.
 *
 * `buildRepairPlan` (the guarded entry the check stage reaches through
 * `attachRepairPlan`) must call the registered backend's `buildRepairPlanJson`
 * and return ITS answer; with no backend it runs the pure-TS fallback.
 *
 * Two halves:
 *  - Wiring (always runs, fake backend): the kernel's answer is what comes back
 *    (sentinel), the call count is exact, and a `parse` error falls back to pure.
 *  - Real kernel (skips without the built artifact; the CI `goldenpipe_wasm`
 *    lane builds it): over the goldenpipe-core golden vectors, a host-shaped
 *    corpus and a full `runDf`, kernel == pure-TS == vector, and every case
 *    counts exactly one kernel call. A test that passes with the kernel
 *    bypassed would read 0 calls and fail.
 */
import { describe, it, expect, beforeAll, afterAll, afterEach } from "vitest";
import { readFileSync, existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { enableWasm, disableWasm } from "../../src/core/wasm/index.js";
import {
  getPipeWasmBackend,
  setPipeWasmBackend,
  type PipeWasmBackend,
} from "../../src/core/wasm/backend.js";
import * as pure from "../../src/core/wasm/plannerJsonPure.js";
import {
  buildRepairPlan,
  buildRepairPlanPure,
  type ColumnInput,
  type Finding,
} from "../../src/core/repair.js";
import { attachRepairPlan } from "../../src/core/repairHost.js";
import { makeColumnContext } from "../../src/core/columnContext.js";
import { makePipeContext } from "../../src/core/models.js";
import { runDf } from "../../src/core/pipeline.js";

const ARTIFACT = fileURLToPath(
  new URL("../../src/core/wasm/artifacts/goldenpipe_wasm_bg.wasm", import.meta.url),
);
const VECTORS = fileURLToPath(
  new URL(
    "../../../../rust/extensions/goldenpipe-core/tests/vectors/build_repair_plan.json",
    import.meta.url,
  ),
);
type Case = { input: { findings: Finding[]; columns: ColumnInput[] }; expected: unknown };
const vectors = JSON.parse(readFileSync(VECTORS, "utf8")) as Case[];

const fakeBase: PipeWasmBackend = {
  resolveJson: pure.resolveJsonPure,
  applyDecisionJson: pure.applyDecisionJsonPure,
  evaluateBuiltinJson: pure.evaluateBuiltinJsonPure,
  autoConfigJson: pure.autoConfigJsonPure,
  skipIfFalsyJson: pure.skipIfFalsyJsonPure,
  planPipelineJson: pure.planPipelineJsonPure,
  applyScaleHintsJson: pure.applyScaleHintsJsonPure,
  bandOfJson: pure.bandOfJsonPure,
  buildRepairPlanJson: pure.buildRepairPlanJsonPure,
};

/** Wrap a backend so every buildRepairPlanJson call is counted. */
function counting(b: PipeWasmBackend): { backend: PipeWasmBackend; calls: () => number } {
  let n = 0;
  return {
    backend: {
      ...b,
      buildRepairPlanJson: (s: string) => {
        n++;
        return b.buildRepairPlanJson(s);
      },
    },
    calls: () => n,
  };
}

// Host-shaped corpus: the projections attachRepairPlan builds, plus loose
// findings (missing check/message, absent column, non-ASCII, >80-char reason).
const HOST_CASES: Array<{ findings: Finding[]; columns: ColumnInput[] }> = [
  {
    findings: [
      { column: "email", check: "format_detection", message: "mixed case", severity: "warning" },
      { column: "email", check: "pattern_consistency", message: "x".repeat(120), severity: "info" },
      { column: "phone", check: "format_detection", message: "bad phone" },
      { column: "phone", check: "pattern_consistency", message: "mixed phone shapes" },
      { column: "card", check: "pattern_consistency", message: "luhn" },
      { column: "name", check: "encoding_detection", message: "Ã© mojibake — 名前" },
      { check: "format_detection", message: "no column" },
      { column: "ghost", check: "format_detection", message: "column not profiled" },
      { column: "zip" },
    ],
    columns: [
      { name: "email", coarse_type: "email", samples: ["A@B.com", "c@d.org"] },
      { name: "phone", coarse_type: "phone", samples: ["555-1212"] },
      { name: "card", coarse_type: "string", samples: ["4111 1111 1111 1111", "5500-0000-0000-0004"] },
      { name: "name", samples: ["José", "名前"] },
      { name: "zip", coarse_type: "zip", samples: ["02134"] },
    ],
  },
  { findings: [], columns: [] },
];

describe("repair.ts routing wiring (fake backend)", () => {
  afterEach(() => setPipeWasmBackend(null));

  it("no backend: pure-TS answers, the kernel is not consulted", () => {
    expect(getPipeWasmBackend()).toBeNull();
    const c = counting(fakeBase);
    const plan = buildRepairPlan(vectors[0]!.input.findings, vectors[0]!.input.columns);
    expect(plan).toEqual(vectors[0]!.expected);
    expect(c.calls()).toBe(0);
  });

  it("with a backend, the kernel's answer is what buildRepairPlan returns", () => {
    const sentinel = { repairs: [{ column: "K", check: "k", type_tag: "*", suggested_transforms: ["kernel"], reason: "from kernel" }] };
    const c = counting({ ...fakeBase, buildRepairPlanJson: () => JSON.stringify(sentinel) });
    setPipeWasmBackend(c.backend);
    expect(buildRepairPlan(vectors[0]!.input.findings, vectors[0]!.input.columns)).toEqual(sentinel);
    expect(c.calls()).toBe(1);
  });

  it("a kernel parse error falls back to pure-TS (a lone surrogate)", () => {
    const findings: Finding[] = [{ column: "e", check: "encoding_detection", message: "bad \ud800 char" }];
    const columns: ColumnInput[] = [{ name: "e", samples: ["x"] }];
    const c = counting({ ...fakeBase, buildRepairPlanJson: () => '{"err":{"kind":"parse","msg":"x"}}' });
    setPipeWasmBackend(c.backend);
    expect(buildRepairPlan(findings, columns)).toEqual(buildRepairPlanPure(findings, columns));
    expect(c.calls()).toBe(1);
  });

  it("any other kernel error is raised, not silently replaced", () => {
    setPipeWasmBackend({ ...fakeBase, buildRepairPlanJson: () => '{"err":{"kind":"boom"}}' });
    expect(() => buildRepairPlan([], [])).toThrow(/build_repair_plan error/);
  });
});

const suite = existsSync(ARTIFACT) ? describe : describe.skip;

suite("repair.ts == goldenpipe-core (real wasm kernel)", () => {
  let c: { backend: PipeWasmBackend; calls: () => number };

  beforeAll(async () => {
    await enableWasm({ require: true });
    c = counting(getPipeWasmBackend() as PipeWasmBackend);
    setPipeWasmBackend(c.backend);
  });
  afterAll(() => disableWasm());

  it("golden vectors: kernel == vector == pure-TS, one kernel call each", () => {
    const before = c.calls();
    for (const { input, expected } of vectors) {
      const got = buildRepairPlan(input.findings, input.columns);
      expect(got).toEqual(expected);
      expect(got).toEqual(buildRepairPlanPure(input.findings, input.columns));
    }
    expect(c.calls() - before).toBe(vectors.length);
  });

  it("host-shaped corpus: kernel == pure-TS, one kernel call each", () => {
    const before = c.calls();
    for (const { findings, columns } of HOST_CASES) {
      expect(buildRepairPlan(findings, columns)).toEqual(buildRepairPlanPure(findings, columns));
    }
    expect(c.calls() - before).toBe(HOST_CASES.length);
    // the corpus is not vacuous: it yields repairs on both sides
    expect(buildRepairPlanPure(HOST_CASES[0]!.findings, HOST_CASES[0]!.columns).repairs.length).toBeGreaterThan(3);
  });

  it("attachRepairPlan (the check stage's call site) routes through the kernel", () => {
    const rows = [
      { email: "A@B.com", iban: "GB82WEST12345698765432" },
      { email: "c@d.org", iban: "DE89370400440532013000" },
    ];
    const contexts = [
      makeColumnContext({ name: "email", inferredType: "email" }),
      makeColumnContext({ name: "iban", inferredType: "string" }),
    ];
    const findings: Finding[] = [
      { column: "email", check: "format_detection", message: "case", severity: "warning" },
      { column: "iban", check: "pattern_consistency", message: "check digit", severity: "warning" },
    ];
    const before = c.calls();
    const ctx = makePipeContext();
    const plan = attachRepairPlan(ctx, findings, contexts, rows);
    expect(c.calls() - before).toBe(1);
    expect(plan.repairs.map((r) => r.type_tag)).toEqual(["email", "iban"]);
    expect(ctx.artifacts["repair_plan"]).toEqual(plan);
  });

  it("runDf: the repair plan artifact equals the pure-TS run", async () => {
    const rows = [
      { name: "José", email: "John@Example.com", phone: "555-1212" },
      { name: "Jose", email: "john@example.com ", phone: "(555) 1212" },
      { name: "Ana", email: "ana@example", phone: "5551213" },
      { name: "Ana", email: "ANA@EXAMPLE.COM", phone: "555 1213" },
    ];
    const before = c.calls();
    const viaKernel = await runDf(rows);
    const kernelCalls = c.calls() - before;

    setPipeWasmBackend(null);
    try {
      const viaPure = await runDf(rows);
      const purePlan = viaPure.artifacts["repair_plan"] as { repairs: unknown[] } | undefined;
      expect(purePlan?.repairs.length ?? 0).toBeGreaterThan(3); // not vacuous
      expect(viaKernel.artifacts["repair_plan"]).toEqual(purePlan);
      expect(kernelCalls).toBe(1); // the check stage's one repair call went to the kernel
    } finally {
      setPipeWasmBackend(c.backend);
    }
  });
});
