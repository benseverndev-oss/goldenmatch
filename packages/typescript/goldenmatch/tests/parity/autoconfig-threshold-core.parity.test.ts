/**
 * M9, TS half: the weighted threshold reaches `autoconfig-core`.
 *
 * 1. Replay: `threshold_vectors.json` (copied from `autoconfig-core/golden/` by
 *    `scripts/build_autoconfig_wasm.mjs`) holds random and real-frame inputs for
 *    the three steps (`ladder`, `nudge`, `finalize`) and what the PURE PYTHON
 *    reference decided for each (emitted by
 *    `packages/python/goldenmatch/scripts/emit_threshold_core_vectors.py`). Every
 *    case goes through `decideThreshold`, the entry `autoConfigureRows` calls,
 *    once with the wasm backend registered (the core) and once without (the
 *    pure-TS port, the lean default), and both must equal Python exactly,
 *    floats included.
 * 2. Route: `autoConfigureRows` calls the kernel for all three steps with the
 *    backend registered (counted, never zero), and gives the same config without
 *    it (no kernel call).
 * 3. Host: on a frame whose blocking key is also a scored field, TS now drops
 *    the field and rescales the threshold as Python does.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { enableAutoconfigWasm } from "../../src/core/autoconfigWasm.js";
import { disableAutoconfigWasm } from "../../src/core/autoconfigWasmBackend.js";
import {
  decideThreshold,
  pyRound4,
  pySum,
  resetThresholdCoreCalls,
  thresholdCoreCalls,
  type ThresholdInput,
  type ThresholdOutput,
} from "../../src/core/autoconfigThresholdCore.js";
import { autoConfigureRows } from "../../src/core/autoconfig.js";
import type { Row } from "../../src/core/types.js";

const here = dirname(fileURLToPath(import.meta.url));

interface Case {
  origin: string;
  input: ThresholdInput;
  expected: ThresholdOutput;
}
const VECTORS = JSON.parse(
  readFileSync(join(here, "fixtures/autoconfig/threshold_vectors.json"), "utf8"),
) as { cases: Case[] };

afterEach(() => {
  disableAutoconfigWasm();
  resetThresholdCoreCalls();
});

describe("threshold vectors: TS == Python reference", () => {
  it("has the full vector set, real-frame cases included", () => {
    expect(VECTORS.cases.length).toBeGreaterThanOrEqual(360);
    const steps = new Set(VECTORS.cases.map((c) => c.input.step));
    expect([...steps].sort()).toEqual(["finalize", "ladder", "nudge"]);
    expect(VECTORS.cases.some((c) => c.origin === "fixture:biblio_small")).toBe(true);
  });

  it("CPython float helpers", () => {
    expect(pySum(Array(10).fill(0.1))).toBe(1.0);
    expect(pyRound4(0.15625)).toBe(0.1562); // ties to even; toFixed gives 0.1563
    expect(pyRound4(0.09375)).toBe(0.0938);
    expect(pyRound4(0.636842105263158)).toBe(0.6368);
  });

  it("wasm core replays every case exactly", () => {
    enableAutoconfigWasm();
    VECTORS.cases.forEach((c, i) => {
      expect(decideThreshold(c.input), `case ${i} (${c.origin})`).toEqual(c.expected);
    });
    expect(thresholdCoreCalls.decideThreshold).toBe(VECTORS.cases.length);
  });

  it("pure-TS fallback replays every case exactly, with no kernel call", () => {
    VECTORS.cases.forEach((c, i) => {
      expect(decideThreshold(c.input), `case ${i} (${c.origin})`).toEqual(c.expected);
    });
    expect(thresholdCoreCalls.decideThreshold).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// 2. Route + 3. host behavior
// ---------------------------------------------------------------------------

function load(id: string): Row[] {
  const ds = JSON.parse(
    readFileSync(join(here, "fixtures/autoconfig-conformance", `${id}.json`), "utf8"),
  ) as { n_rows: number; columns: Record<string, (string | null)[]> };
  const cols = Object.keys(ds.columns);
  const rows: Row[] = [];
  for (let i = 0; i < ds.n_rows; i++) {
    const r: Record<string, string | null> = {};
    for (const c of cols) r[c] = ds.columns[c]![i] ?? null;
    rows.push(r as Row);
  }
  return rows;
}

const shape = (rows: Row[]) =>
  (autoConfigureRows(rows).matchkeys ?? []).map((m) => ({
    name: m.name,
    threshold: m.threshold ?? null,
    fields: m.fields.map((f) => f.field),
  }));

describe("autoConfigureRows routes the threshold decision", () => {
  for (const id of ["person_small", "biblio_small", "sparse_person"]) {
    it(`${id}: wasm and pure give the same matchkeys`, () => {
      const rows = load(id);
      enableAutoconfigWasm();
      const viaCore = shape(rows);
      // ladder + nudge + finalize, one call each.
      expect(thresholdCoreCalls.decideThreshold).toBe(3);
      disableAutoconfigWasm();
      resetThresholdCoreCalls();
      expect(shape(rows)).toEqual(viaCore);
      expect(thresholdCoreCalls.decideThreshold).toBe(0);
    }, 60_000);
  }

  it("given Python's biblio inputs, TS drops the blocked field and rescales as Python does", () => {
    // biblio_small's pre-finalize weighted matchkey and blocking, as Python
    // builds them. TS cannot build them itself yet (it types `title` `string`,
    // M2; it extracts no `__title_key__` and does not block on it, M10/M7), so
    // the decision is fed the inputs directly.
    const out = decideThreshold({
      step: "finalize",
      matchkeys: [
        {
          name: "fuzzy_match",
          type: "weighted",
          threshold: 0.7,
          fields: [
            { field: "title", scorer: "token_sort", weight: 1.5 },
            { field: "authors", scorer: "jaro_winkler", weight: 0.3 },
            { field: "venue", scorer: "ensemble", weight: 1.0 },
            { field: "__record__", scorer: "record_embedding", weight: 1.0 },
            { field: "__title_key__", scorer: "exact", weight: 0.8 },
          ],
        },
      ],
      profiles: [],
      blocking: { keys: [{ fields: ["__title_key__", "year"], transforms: ["lowercase", "strip"] }] },
    });
    // Python's biblio_small value (fixture `expected.v0`), from the same inputs.
    expect(out).toMatchObject({ step: "finalize", matchkeys: [{ threshold: 0.6368, keep: [0, 1, 2, 3] }] });
  });
});
