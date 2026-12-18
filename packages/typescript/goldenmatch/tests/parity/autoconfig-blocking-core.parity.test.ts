/**
 * M7: the auto-config blocking builder (`decide_blocking`) and its promotions
 * (`decide_blocking_promotion`) on the TS host.
 *
 * `fixtures/autoconfig/blocking_vectors.json` is copied from
 * `autoconfig-core/golden/` by `scripts/build_autoconfig_wasm.mjs`: real
 * `build_blocking` calls on the conformance frames, seeded random frames and
 * frames built to land on every threshold, with what the PURE PYTHON builder
 * returned (`packages/python/goldenmatch/scripts/emit_blocking_core_vectors.py`).
 *
 * Each case is replayed as `tests/blocking_golden.rs` replays it: from no
 * measurements, answering each `need` from the recorded host measurements and
 * checking the core asked for exactly the recorded keys in each round. Both TS
 * paths run: the wasm backend (the shared Rust core; kernel calls counted) and
 * the pure-TS port the lean core runs by default.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import {
  blockingCoreCallCount,
  BlockingMeasurer,
  blockingColumnInputs,
  decideBlocking,
  decideBlockingPromotion,
  type BlockingInputJson,
  type PromotionInputJson,
} from "../../src/core/autoconfigBlockingCore.js";
import { autoConfigureRows } from "../../src/core/autoconfig.js";
import { profileRows } from "../../src/core/profiler.js";
import { enableAutoconfigWasm } from "../../src/core/autoconfigWasm.js";
import { disableAutoconfigWasm } from "../../src/core/autoconfigWasmBackend.js";
import type { Row } from "../../src/core/types.js";

const here = dirname(fileURLToPath(import.meta.url));
interface Case {
  source: string;
  input: BlockingInputJson;
  rounds: string[][];
  expected: unknown;
}
const DOC = JSON.parse(
  readFileSync(join(here, "fixtures/autoconfig/blocking_vectors.json"), "utf8"),
) as { cases: Case[]; promotion: { input: PromotionInputJson; expected: unknown }[] };

/** Deep equality with a 1e-12 tolerance on numbers (JSON round-trip). */
function approxEqual(a: unknown, b: unknown): boolean {
  if (typeof a === "number" && typeof b === "number") return Math.abs(a - b) <= 1e-12;
  if (Array.isArray(a) && Array.isArray(b)) {
    return a.length === b.length && a.every((x, i) => approxEqual(x, b[i]));
  }
  if (a !== null && b !== null && typeof a === "object" && typeof b === "object") {
    const ka = Object.keys(a as object).filter((k) => (a as Record<string, unknown>)[k] !== undefined);
    const kb = Object.keys(b as object).filter((k) => (b as Record<string, unknown>)[k] !== undefined);
    return (
      ka.length === kb.length &&
      ka.every((k) => approxEqual((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k]))
    );
  }
  return a === b;
}

const clone = <T>(x: T): T => JSON.parse(JSON.stringify(x)) as T;

/** Replay one case; returns the decision, or a string describing the mismatch. */
function replay(c: Case): { got: unknown; calls: number } | string {
  const answers = c.input.measured;
  const inp = clone(c.input);
  inp.measured = {};
  let calls = 0;
  for (const [round, want] of c.rounds.entries()) {
    calls += 1;
    const out = decideBlocking(clone(inp));
    if (out.kind !== "need") return `round ${round}: decided early: ${JSON.stringify(out)}`;
    const keys = out.measure.map((r) => r.key);
    if (JSON.stringify(keys) !== JSON.stringify(want)) {
      return `round ${round}: asked ${JSON.stringify(keys)}, python measured ${JSON.stringify(want)}`;
    }
    for (const k of keys) {
      if (!(k in answers)) return `no recorded answer for ${k}`;
      inp.measured[k] = answers[k];
    }
  }
  calls += 1;
  return { got: decideBlocking(clone(inp)), calls };
}

function replayAll(): number {
  let calls = 0;
  for (const [i, c] of DOC.cases.entries()) {
    const r = replay(c);
    if (typeof r === "string") throw new Error(`case ${i} (${c.source}): ${r}`);
    expect(approxEqual(r.got, c.expected), `case ${i} (${c.source}): ${JSON.stringify(r.got)}`).toBe(
      true,
    );
    calls += r.calls;
  }
  for (const [i, p] of DOC.promotion.entries()) {
    const got = decideBlockingPromotion(clone(p.input));
    expect(approxEqual(got, p.expected), `promotion ${i}: ${JSON.stringify(got)}`).toBe(true);
    calls += 1;
  }
  return calls;
}

function datasetRows(id: string): Row[] {
  const ds = JSON.parse(
    readFileSync(join(here, `fixtures/autoconfig-conformance/${id}.json`), "utf8"),
  ) as { n_rows: number; columns: Record<string, (string | null)[]> };
  const cols = Object.keys(ds.columns);
  const rows: Row[] = [];
  for (let i = 0; i < ds.n_rows; i++) {
    const r: Record<string, string | null> = {};
    for (const c of cols) r[c] = ds.columns[c]![i] ?? null;
    rows.push(r);
  }
  return rows;
}

afterEach(() => disableAutoconfigWasm());

describe("decide_blocking: TS == Python builder", () => {
  it("covers real, random and boundary cases", () => {
    expect(DOC.cases.length).toBeGreaterThanOrEqual(400);
    expect(DOC.cases.filter((c) => c.source === "real").length).toBeGreaterThanOrEqual(10);
    expect(DOC.cases.filter((c) => c.source === "boundary").length).toBeGreaterThanOrEqual(10);
    expect(DOC.promotion.length).toBeGreaterThanOrEqual(100);
  });

  it("wasm core replays every vector, one kernel call per round", () => {
    enableAutoconfigWasm();
    const before = blockingCoreCallCount();
    const calls = replayAll();
    expect(blockingCoreCallCount() - before).toBe(calls);
  });

  it("pure-TS port replays every vector without the kernel", () => {
    disableAutoconfigWasm();
    const before = blockingCoreCallCount();
    replayAll();
    expect(blockingCoreCallCount()).toBe(before);
  });

  it("the TS host answers the core's asks as Python's host does", () => {
    // The real-frame vectors carry Python's measurements on the conformance
    // frames. Under 1,000 rows the profile sample is the whole frame, so the
    // TS inputs and answers must match exactly.
    const real = DOC.cases.filter((c) => c.source === "real");
    let checked = 0;
    for (const id of ["person_small", "company_small", "id_heavy_small", "sparse_person"]) {
      let rows: Row[];
      try {
        rows = datasetRows(id);
      } catch {
        continue;
      }
      if (rows.length > 1000) continue;
      const names = Object.keys(rows[0]!);
      const profiles = profileRows(rows).columns;
      const cols = blockingColumnInputs(rows, profiles);
      const pyCase = real.find(
        (c) =>
          c.input.sample_n === rows.length &&
          JSON.stringify(c.input.columns.map((x) => x.name)) === JSON.stringify(cols.map((x) => x.name)),
      );
      if (pyCase === undefined) continue;
      for (const [i, c] of cols.entries()) {
        const py = pyCase.input.columns[i]!;
        expect(c.cardinality_ratio, `${id}.${c.name} card`).toBeCloseTo(py.cardinality_ratio, 12);
        expect(c.avg_len, `${id}.${c.name} avg_len`).toBeCloseTo(py.avg_len, 12);
      }
      const m = new BlockingMeasurer(rows, names);
      for (const [key, want] of Object.entries(pyCase.input.measured)) {
        const kind = key.includes(":") ? key.slice(0, key.indexOf(":")) : key;
        const rest = key.includes(":") ? key.slice(key.indexOf(":") + 1) : "";
        const req =
          kind === "coverage"
            ? { key, kind, fields: [], passes: rest.split("\x1e").map((p) => p.split("\x1f")) }
            : { key, kind, fields: rest === "" ? [] : rest.split("\x1f") };
        if (kind === "embedder" || kind === "llm") continue;
        expect(approxEqual(m.measure(req), want), `${id} ${JSON.stringify(key)}`).toBe(true);
        checked += 1;
      }
    }
    expect(checked).toBeGreaterThan(0);
  });

  it("autoConfigureRows reaches the core once wasm is enabled", () => {
    enableAutoconfigWasm();
    const rows = datasetRows("person_small");
    const before = blockingCoreCallCount();
    const cfg = autoConfigureRows(rows);
    expect(blockingCoreCallCount()).toBeGreaterThan(before);
    expect(cfg.blocking?.keys.length ?? 0).toBeGreaterThan(0);
  });
});
