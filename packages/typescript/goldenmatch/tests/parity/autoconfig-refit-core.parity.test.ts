/**
 * M3, TS half: the auto-config controller's decisions reach `autoconfig-core`.
 *
 * 1. Replay: `refit_vectors.json` (copied from `autoconfig-core/golden/` by
 *    `scripts/build_autoconfig_wasm.mjs`) holds random controller signal
 *    histories and what the PURE PYTHON `HeuristicRefitPolicy` over
 *    `DEFAULT_RULES` decided for each (emitted by
 *    `packages/python/goldenmatch/scripts/emit_refit_core_vectors.py`). Every
 *    case goes through the committed wasm's `decideRefitJson`, the entry the TS
 *    controller calls, and must equal Python exactly (numbers to 1e-12, as the
 *    Rust replay `tests/refit_golden.rs` compares).
 * 2. Route: the TS controller, run on conformance datasets with the backend
 *    registered, calls all four kernel entry points (counted, never zero) and
 *    reproduces Python's controller verdict where the fixture says they agree.
 *    Without the backend it makes no kernel call.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { enableAutoconfigWasm } from "../../src/core/autoconfigWasm.js";
import {
  disableAutoconfigWasm,
  getAutoconfigWasmBackend,
} from "../../src/core/autoconfigWasmBackend.js";
import { AutoConfigController, makeControllerBudget } from "../../src/core/autoconfigController.js";
import { HeuristicRefitPolicy } from "../../src/core/autoconfigPolicy.js";
import { DEFAULT_RULES_V1_7_V1_8 } from "../../src/core/autoconfigRules.js";
import { complexityHealth } from "../../src/core/complexityProfile.js";
import { refitCoreCalls, resetRefitCoreCalls } from "../../src/core/autoconfigRefitCore.js";
import type { Row } from "../../src/core/types.js";

const here = dirname(fileURLToPath(import.meta.url));

afterEach(() => disableAutoconfigWasm());

// ---------------------------------------------------------------------------
// 1. Replay the core's committed vectors through the wasm entry point
// ---------------------------------------------------------------------------

function approxEq(a: unknown, b: unknown): boolean {
  if (typeof a === "number" && typeof b === "number") return Math.abs(a - b) <= 1e-12;
  if (Array.isArray(a) && Array.isArray(b)) {
    return a.length === b.length && a.every((x, i) => approxEq(x, b[i]));
  }
  if (a && b && typeof a === "object" && typeof b === "object" && !Array.isArray(a) && !Array.isArray(b)) {
    const ka = Object.keys(a);
    const kb = Object.keys(b);
    return (
      ka.length === kb.length &&
      ka.every((k) => k in b && approxEq((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k]))
    );
  }
  return a === b;
}

/** The fields the Rust replay compares (`refit_golden.rs::observed`). */
function observed(out: Record<string, unknown>): Record<string, unknown> {
  const marks = [...((out.mark_fired as string[] | undefined) ?? [])].sort();
  if (out.kind === "satisfied") return { kind: "satisfied", mark_fired: marks };
  if (out.kind === "need") return { kind: "need", indicator: out.indicator, args: out.args };
  return {
    kind: "propose",
    rule_name: out.rule_name,
    rationale: out.rationale,
    config_diff: out.config_diff,
    expand_sample: out.expand_sample,
    targets: out.targets,
    predicts: out.predicts,
    predicts_direction: out.predicts_direction,
    mark_fired: marks,
  };
}

describe("refit vectors: TS wasm route == Python DEFAULT_RULES", () => {
  it("replays every committed case exactly", () => {
    enableAutoconfigWasm();
    const backend = getAutoconfigWasmBackend()!;
    expect(backend.decideRefitJson).toBeTypeOf("function");
    // JSON.parse / stringify keep the profile maps in Python's insertion order
    // (several rules take "the first column that qualifies"); no column name
    // in the vectors is integer-like, the one case JS would reorder.
    const raw = readFileSync(join(here, "fixtures/autoconfig/refit_vectors.json"), "utf8");
    const doc = JSON.parse(raw) as { cases: { input: unknown; expected: Record<string, unknown> }[] };
    expect(doc.cases.length).toBeGreaterThanOrEqual(80);
    let calls = 0;
    const fired = new Set<string>();
    const failures: string[] = [];
    doc.cases.forEach((c, i) => {
      calls += 1;
      const got = observed(JSON.parse(backend.decideRefitJson!(JSON.stringify(c.input))));
      if (!approxEq(got, c.expected)) {
        failures.push(`case ${i}:\n  python: ${JSON.stringify(c.expected)}\n  wasm:   ${JSON.stringify(got)}`);
      }
      if (typeof c.expected.rule_name === "string") fired.add(c.expected.rule_name);
    });
    expect(failures, failures.slice(0, 3).join("\n")).toEqual([]);
    expect(calls).toBe(doc.cases.length);
    // The vectors exercise most of the table (same floor as the Rust replay).
    expect(fired.size).toBeGreaterThanOrEqual(12);
  });
});

// ---------------------------------------------------------------------------
// 2. The TS controller reaches the kernel (counted) and matches Python
// ---------------------------------------------------------------------------

interface Fixture {
  id: string;
  n_rows: number;
  columns: Record<string, (string | null)[]>;
  expected: {
    committed: { controller: { health: string; stop_reason: string; decisions: string[] } | null };
  };
}

function load(id: string): { ds: Fixture; rows: Row[] } {
  const ds = JSON.parse(
    readFileSync(join(here, "fixtures/autoconfig-conformance", `${id}.json`), "utf8"),
  ) as Fixture;
  const cols = Object.keys(ds.columns);
  const rows: Row[] = [];
  for (let i = 0; i < ds.n_rows; i++) {
    rows.push(Object.fromEntries(cols.map((c) => [c, ds.columns[c]![i] ?? null])) as Row);
  }
  return { ds, rows };
}

async function runController(rows: Row[]) {
  const controller = new AutoConfigController({
    policy: new HeuristicRefitPolicy(DEFAULT_RULES_V1_7_V1_8),
    budget: makeControllerBudget({ maxSeconds: Number.POSITIVE_INFINITY }),
  });
  return controller.run(rows);
}

describe("TS controller routes through autoconfig-core when the backend is registered", () => {
  // Datasets whose controller families converge with the wasm route on
  // (autoconfig-conformance.parity.test.ts, KNOWN_WASM): company exercises
  // blocking_too_coarse -> blocking_key_swap, person_small low_transitivity.
  for (const id of ["company_small", "person_small", "id_heavy_small"]) {
    it(`${id}: kernel calls counted, verdict == Python`, async () => {
      enableAutoconfigWasm();
      const { ds, rows } = load(id);
      resetRefitCoreCalls();
      const run = await runController(rows);
      const health = complexityHealth(run.profile); // the rollup, through the core
      const calls = { ...refitCoreCalls };
      const py = ds.expected.committed.controller!;
      expect({
        health,
        stop_reason: run.history.stopReason,
        decisions: run.history.decisions.map((d) => d.ruleName),
      }).toEqual({ health: py.health, stop_reason: py.stop_reason, decisions: py.decisions });
      // One stop check per real iteration, one commit pick, health through the core.
      const realIterations = run.history.entries.filter((e) => e.iteration >= 0).length;
      expect(calls.decideStop).toBe(realIterations);
      expect(calls.pickCommitted).toBe(1);
      expect(calls.profileHealth).toBe(1);
      // The policy is asked on every iteration that did not stop on the check.
      if (py.decisions.length > 0) expect(calls.decideRefit).toBeGreaterThanOrEqual(py.decisions.length);
    }, 120_000);
  }

  it("makes no kernel call without the backend (pure-TS fallback)", async () => {
    disableAutoconfigWasm();
    const { rows } = load("company_small");
    resetRefitCoreCalls();
    await runController(rows);
    expect(refitCoreCalls).toEqual({ decideRefit: 0, decideStop: 0, pickCommitted: 0, profileHealth: 0 });
  }, 120_000);
});
