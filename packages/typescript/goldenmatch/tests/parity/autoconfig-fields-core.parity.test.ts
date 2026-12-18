/**
 * M4: the matchkey field decision (`decide_fields`) on the TS host.
 *
 * `fixtures/autoconfig/fields_vectors.json` is copied from
 * `autoconfig-core/golden/` by `scripts/build_autoconfig_wasm.mjs`: the core's
 * JSON input and what the PURE PYTHON reference decided, from every call
 * `build_matchkeys` makes on the conformance datasets plus seeded random cases
 * (`packages/python/goldenmatch/scripts/emit_fields_core_vectors.py`).
 *
 * Both TS paths replay them through `decideFields`, the entry the host calls:
 * with the wasm backend registered (the shared Rust core; kernel calls are
 * counted) and without it (the pure-TS port the lean core runs by default).
 * `autoConfigureRows` is then checked to reach the core once wasm is enabled.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { autoConfigureRows } from "../../src/core/autoconfig.js";
import {
  decideFields,
  decideFieldsPure,
  fieldsCoreCallCount,
  pyFixed,
  type FieldsInputJson,
} from "../../src/core/autoconfigFieldsCore.js";
import { enableAutoconfigWasm } from "../../src/core/autoconfigWasm.js";
import { disableAutoconfigWasm } from "../../src/core/autoconfigWasmBackend.js";
import type { Row } from "../../src/core/types.js";

const here = dirname(fileURLToPath(import.meta.url));
interface Case {
  source: string;
  input: FieldsInputJson;
  expected: unknown;
}
const DOC = JSON.parse(
  readFileSync(join(here, "fixtures/autoconfig/fields_vectors.json"), "utf8"),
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

afterEach(() => disableAutoconfigWasm());

describe("decide_fields: TS == Python reference", () => {
  it("covers real-frame and random cases", () => {
    expect(DOC.cases.length).toBeGreaterThanOrEqual(150);
    expect(DOC.cases.filter((c) => c.source === "real").length).toBeGreaterThanOrEqual(16);
  });

  it("wasm core replays every vector, and is reached once per call", () => {
    enableAutoconfigWasm();
    const before = fieldsCoreCallCount();
    for (const [i, c] of DOC.cases.entries()) {
      const got = decideFields(clone(c.input));
      expect(approxEqual(got, c.expected), `case ${i} (${c.source}): ${JSON.stringify(got)}`).toBe(
        true,
      );
    }
    expect(fieldsCoreCallCount() - before).toBe(DOC.cases.length);
  });

  it("pure-TS port replays every vector", () => {
    disableAutoconfigWasm();
    const before = fieldsCoreCallCount();
    for (const [i, c] of DOC.cases.entries()) {
      const got = decideFields(clone(c.input));
      expect(approxEqual(got, c.expected), `case ${i} (${c.source}): ${JSON.stringify(got)}`).toBe(
        true,
      );
    }
    expect(fieldsCoreCallCount()).toBe(before);
    // and the direct entry is the same function
    expect(approxEqual(decideFieldsPure(clone(DOC.cases[0]!.input)), DOC.cases[0]!.expected)).toBe(true);
  });

  it("autoConfigureRows reaches the core when wasm is enabled", () => {
    const rows: Row[] = [];
    for (let i = 0; i < 60; i++) {
      rows.push({
        first_name: `Ann${i % 20}`,
        last_name: `Smith${i % 25}`,
        email: `a${i % 40}@x.com`,
        street: `${i} Main St`,
        // Not `sku`: since M2 the classifier types `sku` `identifier` by name, as Python does.
        part_code: `AB${i}X`,
      });
    }
    enableAutoconfigWasm();
    const before = fieldsCoreCallCount();
    autoConfigureRows(rows);
    expect(fieldsCoreCallCount() - before).toBeGreaterThan(0);
    const wasmCfg = autoConfigureRows(rows);
    // Since M2 both paths classify with classify_columns (core or its pinned
    // port), so the field decision sees the same inputs and agrees.
    disableAutoconfigWasm();
    const pureCfg = autoConfigureRows(rows);
    expect(fieldsCoreCallCount() - before).toBeGreaterThan(0);
    const fuzzy = pureCfg.matchkeys?.find((m) => m.name === "fuzzy_match");
    const scorers = Object.fromEntries((fuzzy?.fields ?? []).map((f) => [f.field, f.scorer]));
    // Python's noise-aware upgrade and short-code route, now on the TS default.
    expect(scorers["street"]).toBe("jaro_winkler");
    expect(scorers["part_code"]).toBe("qgram");
    expect(pureCfg.matchkeys).toEqual(wasmCfg.matchkeys);
  });

  it("formats like Python's %.Nf, ties to even", () => {
    expect(pyFixed(0.03125, 4)).toBe("0.0312");
    expect(pyFixed(0.09375, 4)).toBe("0.0938");
    expect(pyFixed(0.5, 2)).toBe("0.50");
    expect(pyFixed(0.3, 2)).toBe("0.30");
    expect(pyFixed(2.5, 0)).toBe("2");
    expect(pyFixed(0.123456, 4)).toBe("0.1235");
  });
});
