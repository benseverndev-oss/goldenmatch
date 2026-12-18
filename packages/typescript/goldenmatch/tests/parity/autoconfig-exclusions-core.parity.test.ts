/**
 * M6: the auto-config column-exclusion decision (`decide_exclusions`) on the TS host.
 *
 * `fixtures/autoconfig/exclusions_vectors.json` is copied from
 * `autoconfig-core/golden/` by `scripts/build_autoconfig_wasm.mjs`: the core's
 * JSON input and what the PURE PYTHON reference decided, from every call the
 * exclusion block of `auto_configure_df` makes on the conformance datasets plus
 * seeded random cases (`packages/python/goldenmatch/scripts/emit_exclusions_core_vectors.py`).
 *
 * Both TS paths replay them through `decideExclusions`, the entry the host
 * calls: with the wasm backend registered (the shared Rust core; kernel calls
 * are counted) and without it (the pure-TS port the lean core runs by default).
 * `autoConfigureRowsIterate` is then checked to reach the core once wasm is
 * enabled, and the TS host measurement is checked against Python's on a
 * conformance dataset.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { autoConfigureRowsIterate } from "../../src/core/autoconfig.js";
import {
  decideExclusions,
  decideExclusionsPure,
  exclusionsCoreCallCount,
  measureColumn,
  resolveExclusions,
  type ExclusionColumnJson,
  type ExclusionsInputJson,
} from "../../src/core/autoconfigExclusionsCore.js";
import { enableAutoconfigWasm } from "../../src/core/autoconfigWasm.js";
import { disableAutoconfigWasm } from "../../src/core/autoconfigWasmBackend.js";
import type { Row } from "../../src/core/types.js";

const here = dirname(fileURLToPath(import.meta.url));
interface Case {
  source: string;
  input: ExclusionsInputJson;
  expected: unknown;
}
const DOC = JSON.parse(
  readFileSync(join(here, "fixtures/autoconfig/exclusions_vectors.json"), "utf8"),
) as { cases: Case[] };

/** Deep equality with a 1e-12 tolerance on numbers (JSON round-trip). */
function approxEqual(a: unknown, b: unknown): boolean {
  if (typeof a === "number" && typeof b === "number") return Math.abs(a - b) <= 1e-12;
  if (Array.isArray(a) && Array.isArray(b)) {
    return a.length === b.length && a.every((x, i) => approxEqual(x, b[i]));
  }
  if (a !== null && b !== null && typeof a === "object" && typeof b === "object") {
    const ka = Object.keys(a as object);
    const kb = Object.keys(b as object);
    return (
      ka.length === kb.length &&
      ka.every((k) => approxEqual((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k]))
    );
  }
  return a === b;
}

const clone = <T>(x: T): T => JSON.parse(JSON.stringify(x)) as T;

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

describe("decide_exclusions: TS == Python reference", () => {
  it("covers real-frame and random cases", () => {
    expect(DOC.cases.length).toBeGreaterThanOrEqual(200);
    expect(DOC.cases.filter((c) => c.source === "real").length).toBeGreaterThanOrEqual(16);
  });

  it("wasm core replays every vector, and is reached once per call", () => {
    enableAutoconfigWasm();
    const before = exclusionsCoreCallCount();
    for (const [i, c] of DOC.cases.entries()) {
      const got = decideExclusions(clone(c.input));
      expect(approxEqual(got, c.expected), `case ${i} (${c.source}): ${JSON.stringify(got)}`).toBe(
        true,
      );
    }
    expect(exclusionsCoreCallCount() - before).toBe(DOC.cases.length);
  });

  it("pure-TS port replays every vector", () => {
    disableAutoconfigWasm();
    const before = exclusionsCoreCallCount();
    for (const [i, c] of DOC.cases.entries()) {
      const got = decideExclusions(clone(c.input));
      expect(approxEqual(got, c.expected), `case ${i} (${c.source}): ${JSON.stringify(got)}`).toBe(
        true,
      );
    }
    expect(exclusionsCoreCallCount()).toBe(before);
    expect(approxEqual(decideExclusionsPure(clone(DOC.cases[0]!.input)), DOC.cases[0]!.expected)).toBe(
      true,
    );
  });

  it("the TS host measures what Python measures", () => {
    // The real-frame `decided` vectors carry Python's measurement (samples cut
    // to 200 values in the committed file).
    const rows = datasetRows("person_small");
    // Vectors follow the sorted dataset order, so person_small is the last
    // nine-column person case (person_medium precedes it).
    const pyCase = DOC.cases
      .filter(
        (c: Case) =>
          c.source === "real" &&
          "state" in c.input.measured &&
          c.input.columns.includes("first_name") &&
          c.input.columns.length === 9 &&
          (c.expected as { kind: string }).kind === "decided",
      )
      .at(-1)!;
    for (const [col, py] of Object.entries(pyCase.input.measured) as [string, ExclusionColumnJson][]) {
      const ts = measureColumn(rows, col);
      expect({ ...ts, sample: ts.sample.slice(0, py.sample.length) }, col).toEqual(py);
    }
  });

  it("autoConfigureRowsIterate reaches the core and drops the excluded column", async () => {
    const rows = datasetRows("sparse_person");
    enableAutoconfigWasm();
    const before = exclusionsCoreCallCount();
    const wasm = await autoConfigureRowsIterate(rows);
    expect(exclusionsCoreCallCount() - before).toBe(2); // one `need`, one decision
    expect(wasm.exclusions.map((e) => [e.column, e.detector])).toEqual([["state", "soft_delete_flag"]]);
    disableAutoconfigWasm();
    const pure = resolveExclusions(rows);
    expect(exclusionsCoreCallCount() - before).toBe(2);
    expect(pure).toEqual(wasm.exclusions);
    const mentions = JSON.stringify(wasm.config.matchkeys) + JSON.stringify(wasm.config.blocking ?? null);
    expect(mentions).not.toContain('"state"');
  });
});
