/**
 * M5, TS half: the composite identity matchkeys reach `autoconfig-core`.
 *
 * 1. Replay: `composite_vectors.json` (copied from `autoconfig-core/golden/` by
 *    `scripts/build_autoconfig_wasm.mjs`) holds random column-profile sets and
 *    the composite matchkeys the PURE PYTHON reference built for each (emitted by
 *    `packages/python/goldenmatch/scripts/emit_composite_core_vectors.py`). Every
 *    case goes through `decideCompositeMatchkeys`, the entry `autoConfigureRows`
 *    calls, once with the wasm backend registered (the core) and once without
 *    (the pure-TS port, the npm default), and both must equal Python exactly.
 * 2. Route: `autoConfigureRows` on the person and biblio conformance datasets
 *    calls the kernel with the backend registered (counted, never zero) and
 *    emits Python's composites; without the backend it makes no kernel call
 *    and the pure port emits the same ones.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { enableAutoconfigWasm } from "../../src/core/autoconfigWasm.js";
import { disableAutoconfigWasm } from "../../src/core/autoconfigWasmBackend.js";
import {
  buildCompositeMatchkeys,
  compositeCoreCalls,
  decideCompositeMatchkeys,
  resetCompositeCoreCalls,
  type CompositeColumn,
  type CompositeMatchkeyOut,
} from "../../src/core/autoconfigCompositeCore.js";
import { autoConfigureRows } from "../../src/core/autoconfig.js";
import type { Row } from "../../src/core/types.js";

const here = dirname(fileURLToPath(import.meta.url));

interface Case {
  input: { columns: CompositeColumn[] };
  expected: CompositeMatchkeyOut[];
}
const VECTORS = JSON.parse(
  readFileSync(join(here, "fixtures/autoconfig/composite_vectors.json"), "utf8"),
) as { cases: Case[] };

afterEach(() => {
  disableAutoconfigWasm();
  resetCompositeCoreCalls();
});

describe("composite vectors: TS == Python reference", () => {
  it("has the full vector set", () => {
    expect(VECTORS.cases.length).toBeGreaterThanOrEqual(200);
    const fired = new Set(VECTORS.cases.flatMap((c) => c.expected.map((m) => m.name)));
    expect([...fired].sort()).toEqual(["exact_identity", "exact_identity_name", "phonetic_identity"]);
  });

  it("wasm core replays every case exactly", () => {
    enableAutoconfigWasm();
    VECTORS.cases.forEach((c, i) => {
      expect(decideCompositeMatchkeys(c.input.columns), `case ${i}`).toEqual(c.expected);
    });
    expect(compositeCoreCalls.decideCompositeMatchkeys).toBe(VECTORS.cases.length);
  });

  it("pure-TS fallback replays every case exactly, with no kernel call", () => {
    VECTORS.cases.forEach((c, i) => {
      expect(decideCompositeMatchkeys(c.input.columns), `case ${i}`).toEqual(c.expected);
    });
    expect(compositeCoreCalls.decideCompositeMatchkeys).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// 2. Route: autoConfigureRows reaches the kernel on conformance datasets
// ---------------------------------------------------------------------------

interface Dataset {
  id: string;
  n_rows: number;
  columns: Record<string, (string | null)[]>;
  expected: { v0: { config: { matchkeys: { name: string; type: string }[] } | null } };
}

function load(id: string): { rows: Row[]; pythonComposites: string[] } {
  const ds = JSON.parse(
    readFileSync(join(here, "fixtures/autoconfig-conformance", `${id}.json`), "utf8"),
  ) as Dataset;
  const cols = Object.keys(ds.columns);
  const rows: Row[] = [];
  for (let i = 0; i < ds.n_rows; i++) {
    const r: Record<string, string | null> = {};
    for (const c of cols) r[c] = ds.columns[c]![i] ?? null;
    rows.push(r as Row);
  }
  const pythonComposites = (ds.expected.v0.config?.matchkeys ?? [])
    .map((m) => m.name)
    .filter((n) => n.includes("identity"));
  return { rows, pythonComposites };
}

const composites = (rows: Row[]) =>
  (autoConfigureRows(rows).matchkeys ?? []).map((m) => m.name).filter((n) => n.includes("identity"));

describe("autoConfigureRows routes the composite decision", () => {
  for (const id of ["person_small", "person_medium", "biblio_small", "company_small"]) {
    it(`${id}: wasm and pure both emit Python's composites`, () => {
      const { rows, pythonComposites } = load(id);
      enableAutoconfigWasm();
      expect(composites(rows)).toEqual(pythonComposites);
      expect(compositeCoreCalls.decideCompositeMatchkeys).toBeGreaterThan(0);
      disableAutoconfigWasm();
      resetCompositeCoreCalls();
      expect(composites(rows)).toEqual(pythonComposites);
      expect(compositeCoreCalls.decideCompositeMatchkeys).toBe(0);
    }, 60_000);
  }
});

// The host measures the anchor on the rows it has, as Python now does on a
// Polars frame AND an Arrow table (tests/test_autoconfig_anchor_arrow.py, same
// two cases): the cardinality ratio is the fallback only when there are no rows.
// Python's Arrow path once took the ratio for every frame, which is what these
// cases tell apart: the ratio and the distinct count disagree on both.
describe("the phonetic anchor is measured on the rows, not the ratio", () => {
  const cases: [number, number, number, boolean][] = [
    // rows, distinct dob values, profile ratio, phonetic_identity expected
    [10_000, 600, 0.06, true],
    [200, 60, 0.3, false],
  ];
  for (const [n, nDob, ratio, phonetic] of cases) {
    it(`${n} rows, ${nDob} distinct DOBs, ratio ${ratio}`, () => {
      const rows: Row[] = Array.from({ length: n }, (_, i) => ({
        first_name: `f${i % 120}`,
        last_name: `l${i % 180}`,
        dob: i === 0 ? null : `19${String(Math.floor((i % nDob) / 12)).padStart(2, "0")}-${String((i % 12) + 1).padStart(2, "0")}-01`,
      }));
      const cols = [
        { name: "first_name", col_type: "name", null_rate: 0, cardinality_ratio: 0.4 },
        { name: "last_name", col_type: "name", null_rate: 0, cardinality_ratio: 0.6 },
        { name: "dob", col_type: "date", null_rate: 0, cardinality_ratio: ratio },
      ];
      const names = () => buildCompositeMatchkeys(cols, rows).map((m) => m.name);
      enableAutoconfigWasm();
      const core = names();
      expect(compositeCoreCalls.decideCompositeMatchkeys).toBe(1);
      disableAutoconfigWasm();
      expect(names()).toEqual(core);
      expect(core.includes("phonetic_identity")).toBe(phonetic);
      // With no rows the ratio decides, so the answer flips.
      expect(buildCompositeMatchkeys(cols, null).map((m) => m.name).includes("phonetic_identity")).toBe(!phonetic);
    });
  }
});
