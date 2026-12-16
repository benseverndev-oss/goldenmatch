/**
 * repair-wasm.bench.test.ts — wall of the repair path with and without the
 * goldenpipe-core kernel (plan step 5b). Opt-in: runs only with
 * GOLDENPIPE_BENCH=1 and the built wasm artifact (see the goldenpipe_wasm CI
 * lane for the build), so the normal suite never pays for it:
 *
 *   GOLDENPIPE_BENCH=1 pnpm --filter goldenpipe exec vitest run tests/bench/repair-wasm.bench.test.ts
 *
 * Two measurements, 7-run median each:
 *  1. buildRepairPlan alone at host shape (C columns x 20 samples, F findings):
 *     pure-TS vs the kernel (JSON marshal + wasm call + JSON parse).
 *  2. runDf end to end, three arms: no backend (pure-TS default); wasm on for
 *     every planner seam but the repair JSON answered by the pure-TS shim
 *     (same marshaling, isolates the kernel call); wasm on everywhere.
 */
import { describe, it, expect } from "vitest";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { enableWasm, disableWasm } from "../../src/core/wasm/index.js";
import { getPipeWasmBackend, setPipeWasmBackend, type PipeWasmBackend } from "../../src/core/wasm/backend.js";
import { buildRepairPlanJsonPure } from "../../src/core/wasm/plannerJsonPure.js";
import { buildRepairPlan, buildRepairPlanPure, type ColumnInput, type Finding } from "../../src/core/repair.js";
import { runDf } from "../../src/core/pipeline.js";

const ARTIFACT = fileURLToPath(
  new URL("../../src/core/wasm/artifacts/goldenpipe_wasm_bg.wasm", import.meta.url),
);
const run = process.env["GOLDENPIPE_BENCH"] === "1" && existsSync(ARTIFACT);

function median(xs: number[]): number {
  const s = [...xs].sort((a, b) => a - b);
  return s[Math.floor(s.length / 2)]!;
}

function timeIt(fn: () => void, reps: number, inner: number): number {
  fn(); // warm
  const out: number[] = [];
  for (let r = 0; r < reps; r++) {
    const t0 = performance.now();
    for (let i = 0; i < inner; i++) fn();
    out.push((performance.now() - t0) / inner);
  }
  return median(out);
}

async function timeAsync(fn: () => Promise<unknown>, reps: number): Promise<number> {
  await fn(); // warm
  const out: number[] = [];
  for (let r = 0; r < reps; r++) {
    const t0 = performance.now();
    await fn();
    out.push(performance.now() - t0);
  }
  return median(out);
}

const KINDS: Array<[string, string, (i: number) => string]> = [
  ["email", "email", (i) => `User${i}@Example.com`],
  ["phone", "phone", (i) => `(555) ${String(1000 + (i % 9000))}`],
  ["name", "name", (i) => (i % 3 === 0 ? `josé ${i}` : `Jose ${i}`)],
  ["iban", "string", () => "GB82WEST12345698765432"],
  ["zip", "zip", (i) => String(10000 + i)],
];
const CHECKS = ["pattern_consistency", "format_detection", "encoding_detection"];

function hostShape(nCols: number): { findings: Finding[]; columns: ColumnInput[] } {
  const columns: ColumnInput[] = [];
  const findings: Finding[] = [];
  for (let c = 0; c < nCols; c++) {
    const [stem, coarse, gen] = KINDS[c % KINDS.length]!;
    const name = `${stem}_${c}`;
    columns.push({ name, coarse_type: coarse, samples: Array.from({ length: 20 }, (_, i) => gen(i)) });
    for (const check of CHECKS) {
      findings.push({ column: name, check, message: `Inconsistent pattern detected in ${name}: 'LLLL' appears in 1 row(s)`, severity: "warning" });
    }
  }
  return { findings, columns };
}

function rows(n: number): Record<string, string>[] {
  return Array.from({ length: n }, (_, i) => ({
    name: i % 4 === 0 ? `José ${i % 97}` : `Jose ${i % 97}`,
    email: i % 3 === 0 ? `User${i % 89}@Example.com ` : `user${i % 89}@example.com`,
    phone: i % 2 === 0 ? `(555) ${1000 + (i % 83)}` : `555-${1000 + (i % 83)}`,
    city: ["Boston", "Austin", "Denver"][i % 3]!,
  }));
}

(run ? describe : describe.skip)("repair path wall: kernel vs pure-TS", () => {
  it("measures", async () => {
    await enableWasm({ require: true });
    const real = getPipeWasmBackend() as PipeWasmBackend;
    const lines: string[] = [];
    try {
      for (const nCols of [5, 20, 100]) {
        const { findings, columns } = hostShape(nCols);
        const pureMs = timeIt(() => buildRepairPlanPure(findings, columns), 7, 200);
        const kernMs = timeIt(() => buildRepairPlan(findings, columns), 7, 200);
        expect(buildRepairPlan(findings, columns)).toEqual(buildRepairPlanPure(findings, columns));
        lines.push(
          `buildRepairPlan cols=${nCols} findings=${findings.length}: pure ${(pureMs * 1000).toFixed(1)} us, kernel ${(kernMs * 1000).toFixed(1)} us (${(kernMs / pureMs).toFixed(2)}x)`,
        );
      }
      const pureRepair: PipeWasmBackend = { ...real, buildRepairPlanJson: buildRepairPlanJsonPure };
      for (const n of [1000, 5000]) {
        const data = rows(n);
        setPipeWasmBackend(null);
        const noneMs = await timeAsync(() => runDf(data), 7);
        setPipeWasmBackend(pureRepair);
        const shimMs = await timeAsync(() => runDf(data), 7);
        setPipeWasmBackend(real);
        const kernMs = await timeAsync(() => runDf(data), 7);
        lines.push(
          `runDf rows=${n}: pure-TS ${noneMs.toFixed(1)} ms, wasm w/ repair shim ${shimMs.toFixed(1)} ms, wasm w/ repair kernel ${kernMs.toFixed(1)} ms`,
        );
      }
    } finally {
      disableWasm();
    }
    process.stdout.write(`\n${lines.join("\n")}\n`);
  }, 600_000);
});
