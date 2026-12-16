/**
 * Plan steps 5c + 5d: the goldenflow date, phone_digits and phonetic transforms
 * reach their Rust owner (goldenflow-core, through goldenflow-wasm) whenever the
 * WASM backend is active, and give the same values as the Python reference.
 *
 * Three legs:
 *  1. Oracle: every date transform, run through the real `TransformEngine`
 *     (single op, the default per-transform path), equals the Python reference
 *     values in `dates_corpus.jsonl` (generated from `goldenflow.transforms.
 *     dates`), with the backend OFF (pure TS) and ON (kernel).
 *  2. Kernel == pure TS on a generated corpus for every routed transform.
 *  3. Routing: the backend is wrapped with call counters; each routed transform
 *     must call its column kernel exactly once per column. A transform that
 *     bypassed the kernel would leave the counter at zero.
 *
 * Legs 2-3 and the ON half of leg 1 need the built `.wasm` (CI's wasm_flow
 * lane); they skip, visibly, without it.
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import { describe, it, expect, beforeAll, afterAll } from "vitest";

import { TransformEngine } from "../../src/core/engine/transformer.js";
import { getTransform } from "../../src/core/transforms/registry.js";
import "../../src/core/transforms/index.js";
import {
  getFlowWasmBackend,
  setFlowWasmBackend,
  type FlowWasmBackend,
} from "../../src/core/wasm/backend.js";
import { enableWasm, disableWasm } from "../../src/core/wasm/index.js";
import type { ColumnValue, Row } from "../../src/core/types.js";
import { WASM_BUILT } from "../_wasm_built.js";

type Corpus = Record<string, string | number | boolean | null> & { input: string };

const here = dirname(fileURLToPath(import.meta.url));
const CORPUS: Corpus[] = readFileSync(resolve(here, "dates_corpus.jsonl"), "utf8")
  .split("\n")
  .filter((l) => l.trim().length > 0)
  .map((l) => JSON.parse(l) as Corpus);

// transform op (as a config op string) -> corpus field holding the Python value.
const DATE_OPS: Array<[string, string]> = [
  ["date_iso8601", "iso"],
  ["date_parse", "iso"],
  ["date_us", "us"],
  ["date_eu", "eu"],
  ["datetime_iso8601", "datetime"],
  ["extract_year", "year"],
  ["extract_month", "month"],
  ["extract_day", "day"],
  ["extract_quarter", "quarter"],
  ["extract_day_of_week", "dow"],
  ["date_validate", "valid"],
  ["date_shift:45", "shift_45"],
  ["age_from_dob:2024-06-15", "age_2024_06_15"],
];

function runOp(op: string, inputs: readonly ColumnValue[]): ColumnValue[] {
  const rows: Row[] = inputs.map((v) => ({ v }));
  const engine = new TransformEngine({ transforms: [{ column: "v", ops: [op] }] });
  return engine.transformDf(rows).rows.map((r) => r["v"] as ColumnValue);
}

/** Generated inputs: every combination of the supported shapes over odd years,
 * out-of-range months/days and both separators (so each parse rule is hit),
 * decorated with Python whitespace and trailing times by position. Plus
 * non-string cells and nulls. Deterministic. */
function generated(): ColumnValue[] {
  const years = ["0000", "0001", "0099", "1900", "2024", "9999", "24", "69", "0", "5", "123"];
  const md = ["1", "01", "12", "13", "0", "2", "29", "30", "31"];
  const months = ["Jan", "january", "FEB", "Sept", "sep.", "Dec", "Foo"];
  const pads = ["", " ", "\t", "\u00a0", "\u3000", "\u001c", "\u0085", "\ufeff"];
  const times = ["", " 12:30", "T23:59:59", " 24:00", " 1:2:3"];
  const shapes: string[] = [];
  for (const y of years) {
    for (const a of md) {
      for (const b of md) {
        for (const sep of ["-", "/"]) {
          shapes.push(`${y}${sep}${a}${sep}${b}`, `${a}${sep}${b}${sep}${y}`);
        }
      }
      for (const mon of months) shapes.push(`${mon} ${a}, ${y}`, `${a} ${mon} ${y}`);
    }
    for (const mon of months) shapes.push(`${mon} ${y}`);
    shapes.push(y);
  }
  const out: ColumnValue[] = [null, "", "  ", 2024, 19990101, true];
  shapes.forEach((sh, i) => {
    out.push(pads[i % pads.length]! + sh + times[i % times.length]! + pads[(i >> 3) % pads.length]!);
  });
  return out;
}

const GENERATED = generated();
const NAMES: ColumnValue[] = [
  "Smith", "Schmidt", "McDonald", "O'Brien", "Xavier", "Catherine", "", "  ", "Ñúñez",
  "Thompson", "Wright", "Knight", "Ghislaine", "Tchaikovsky", null, 42, false,
];
const PHONES: ColumnValue[] = [
  "(555) 123-4567", "+1 555.123.4567", "555-1234 ext 9", "", "abc", "٣٣٣-1234", null, 5551234567,
];

describe("date transforms == Python reference (corpus), pure TS", () => {
  beforeAll(() => disableWasm());
  for (const [op, field] of DATE_OPS) {
    it(`${op} matches ${CORPUS.length} reference rows`, () => {
      expect(runOp(op, CORPUS.map((r) => r.input))).toEqual(CORPUS.map((r) => r[field]));
    });
  }
});

describe("kernel routing (WASM backend on)", () => {
  const calls = { applyChainJoined: 0, parseDateColumn: 0, phoneDigitsColumn: 0 };
  let real: FlowWasmBackend | null = null;

  beforeAll(async () => {
    if (!WASM_BUILT) return;
    await enableWasm({ require: true });
    real = getFlowWasmBackend();
    const r = real!;
    // Counting proxy: every routed column call goes through these three.
    setFlowWasmBackend({
      ...r,
      applyChainJoined: (values, names) => {
        calls.applyChainJoined++;
        return r.applyChainJoined(values, names);
      },
      parseDateColumn: (values) => {
        calls.parseDateColumn++;
        return r.parseDateColumn(values);
      },
      phoneDigitsColumn: (values) => {
        calls.phoneDigitsColumn++;
        return r.phoneDigitsColumn(values);
      },
    });
  });

  afterAll(() => disableWasm());

  const reset = (): void => {
    calls.applyChainJoined = 0;
    calls.parseDateColumn = 0;
    calls.phoneDigitsColumn = 0;
  };

  /** Run with the counting backend, then the same input pure-TS. */
  function both(run: () => ColumnValue[]): { kernel: ColumnValue[]; ts: ColumnValue[] } {
    const proxy = getFlowWasmBackend();
    reset();
    const kernel = run();
    setFlowWasmBackend(null);
    const ts = run();
    setFlowWasmBackend(proxy);
    return { kernel, ts };
  }

  it("reports wasm availability", () => {
    if (!WASM_BUILT) {
      console.warn("goldenflow wasm artifact not built -- skipping the kernel-routing legs.");
    }
    expect(true).toBe(true);
  });

  for (const [op, field] of DATE_OPS) {
    const counter = /^(date_iso8601|date_parse|date_us|date_eu|datetime_iso8601)$/.test(op)
      ? "applyChainJoined"
      : "parseDateColumn";

    it.skipIf(!WASM_BUILT)(`${op}: kernel == Python corpus, one ${counter} call`, () => {
      reset();
      expect(runOp(op, CORPUS.map((r) => r.input))).toEqual(CORPUS.map((r) => r[field]));
      expect(calls[counter]).toBe(1);
    });

    it.skipIf(!WASM_BUILT)(`${op}: kernel == pure TS on ${GENERATED.length} generated values`, () => {
      const { kernel, ts } = both(() => runOp(op, GENERATED));
      expect(calls[counter]).toBe(1);
      expect(kernel).toEqual(ts);
    });
  }

  for (const name of ["soundex", "double_metaphone_primary", "double_metaphone_alt"]) {
    it.skipIf(!WASM_BUILT)(`${name}: kernel == pure TS, one applyChainJoined call`, () => {
      const fn = getTransform(name)!.func;
      const { kernel, ts } = both(() => fn(NAMES) as ColumnValue[]);
      expect(calls.applyChainJoined).toBe(1);
      expect(kernel).toEqual(ts);
    });
  }

  it.skipIf(!WASM_BUILT)("phone_digits: kernel == pure TS, one phoneDigitsColumn call", () => {
    const fn = getTransform("phone_digits")!.func;
    const { kernel, ts } = both(() => fn(PHONES) as ColumnValue[]);
    expect(calls.phoneDigitsColumn).toBe(1);
    expect(kernel).toEqual(ts);
  });

  it.skipIf(!WASM_BUILT)("a value containing NUL declines the joined crossing", () => {
    const fn = getTransform("soundex")!.func;
    const { kernel, ts } = both(() => fn(["Sm\u0000ith", "Smith"]) as ColumnValue[]);
    expect(kernel).toEqual(ts);
  });

  it.skipIf(!WASM_BUILT)("zero-config date column reaches the kernel", () => {
    reset();
    const rows: Row[] = ["2024-03-15", "3/15/2024", "Mar 15, 2024", "15 Mar 2024"].map((d) => ({
      signup_date: d,
    }));
    const out = new TransformEngine().transformDf(rows).rows.map((r) => r["signup_date"]);
    expect(out).toEqual(["2024-03-15", "2024-03-15", "2024-03-15", "2024-03-15"]);
    expect(calls.applyChainJoined).toBeGreaterThanOrEqual(1);
  });
});
