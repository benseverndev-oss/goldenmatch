/**
 * embedded-default.test.ts — the batteries `goldenflow` entry routes its
 * kernel-backed transforms to goldenflow-core BY DEFAULT: no enableWasm() call
 * anywhere in this file.
 *
 * Always-on (the embedded wasm is committed, so no artifact or rust toolchain is
 * needed):
 *  - Registration: importing the entry registers the embedded backend, and the
 *    wasm compiles lazily on the first kernel call, not at import.
 *  - The committed bytes against the Python reference: every date transform over
 *    dates_corpus.jsonl (generated from goldenflow.transforms.dates), and the
 *    fused-chain kernel set equal to the TS FUSABLE_KERNELS mirror. A stale
 *    src/core/_wasm build fails here.
 *  - Default path, counted: a zero-config transformDf asks the kernel for every
 *    column's type, its fused cleanup chain and its date parse, and a config run
 *    of phone_digits / soundex / extract_year makes exactly one column call
 *    each; both outputs (rows AND manifest) equal the pure-TS run. A run that
 *    bypassed the kernel would count 0 and fail.
 *  - Column crossings against the Python reference: phone_digits, strip_titles
 *    and null_standardize replay their identifiers_corpus.jsonl rows (plus
 *    non-string cells) through ONE column call each.
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import { describe, it, expect, afterEach } from "vitest";

import { TransformEngine, disableWasm, isWasmEnabled, enableWasm } from "../../src/index.js";
import {
  embeddedFlowBackend,
  isEmbeddedWasmInstantiated,
  enableEmbeddedWasm,
} from "../../src/core/wasm/embedded.js";
import {
  getFlowWasmBackend,
  setFlowWasmBackend,
  type FlowWasmBackend,
} from "../../src/core/wasm/backend.js";
import { FUSABLE_KERNELS } from "../../src/core/engine/_chain.js";
import type { ColumnValue, Row, TransformResult } from "../../src/core/types.js";

// Captured at module load, before any test touches the slot.
const registeredAtImport = getFlowWasmBackend();
const instantiatedAtImport = isEmbeddedWasmInstantiated();

type Corpus = Record<string, string | number | boolean | null> & { input: string };
const here = dirname(fileURLToPath(import.meta.url));
const CORPUS: Corpus[] = readFileSync(resolve(here, "dates_corpus.jsonl"), "utf8")
  .split("\n")
  .filter((l) => l.trim().length > 0)
  .map((l) => JSON.parse(l) as Corpus);
const DATE_OPS: Array<[string, string]> = [
  ["date_iso8601", "iso"],
  ["date_us", "us"],
  ["date_eu", "eu"],
  ["datetime_iso8601", "datetime"],
  ["extract_year", "year"],
  ["extract_quarter", "quarter"],
  ["extract_day_of_week", "dow"],
  ["date_validate", "valid"],
  ["date_shift:45", "shift_45"],
  ["age_from_dob:2024-06-15", "age_2024_06_15"],
];

type Counts = Partial<Record<keyof FlowWasmBackend, number>>;
/** Wrap every backend method with a call counter. */
function counting(b: FlowWasmBackend): { backend: FlowWasmBackend; counts: Counts } {
  const counts: Counts = {};
  const backend = Object.fromEntries(
    (Object.keys(b) as Array<keyof FlowWasmBackend>).map((k) => [
      k,
      (...a: unknown[]) => {
        counts[k] = (counts[k] ?? 0) + 1;
        return (b[k] as (...x: unknown[]) => unknown)(...a);
      },
    ]),
  ) as unknown as FlowWasmBackend;
  return { backend, counts };
}

/** Deterministic person-ish rows: names with stray whitespace / titles / nulls,
 * emails, four phone shapes, five date shapes, zips, states. Integer-built (no
 * RNG, no strftime). */
export function sampleRows(n: number): Row[] {
  const first = ["John", "jon ", "JANE", "Ana", "José", "Robert", "bob", "Maria", "Mr. Lee", "N/A"];
  const last = ["Smith", "Doe", "O'Brien", "Garcia", "Lee", "Brown", "Nguyen"];
  const pad = (x: number, w: number): string => String(x).padStart(w, "0");
  const rows: Row[] = [];
  for (let i = 0; i < n; i++) {
    const a = 200 + (i % 800), b = 100 + ((i * 7) % 900), c = (i * 13) % 10000;
    const y = 1931 + (i % 90), m = 1 + (i % 12), d = 1 + ((i * 3) % 28);
    rows.push({
      first_name: first[i % first.length]!,
      last_name: last[(i * 7) % last.length]!,
      email: `${i % 3 === 0 ? " " : ""}${first[i % 8]!.trim().toLowerCase()}.${last[i % 7]}${i}@Example.COM`,
      phone: [`(${a}) ${b}-${pad(c, 4)}`, `${a}.${b}.${pad(c, 4)}`, `+1 ${a} ${b} ${pad(c, 4)}`, `${a}-${b}-${pad(c, 4)}`][i % 4]!,
      signup_date: [`${m}/${d}/${y}`, `${y}-${pad(m, 2)}-${pad(d, 2)}`, `${pad(d, 2)}.${pad(m, 2)}.${y}`, `Jan ${d}, ${y}`, ""][i % 5]!,
      zip: pad(1000 + (i % 99000), 5),
      state: ["ma", "Texas", "CA", "new york"][i % 4]!,
    });
  }
  return rows;
}

/** Wall-clock fields: the only part of a run allowed to differ between two runs. */
const CLOCK_KEYS = new Set(["timestamp", "createdAt", "created_at"]);
function comparable(r: TransformResult): unknown {
  return JSON.parse(JSON.stringify(r, (k, v) => (CLOCK_KEYS.has(k) ? undefined : v)));
}

function runOp(op: string, inputs: readonly ColumnValue[]): ColumnValue[] {
  const engine = new TransformEngine({ transforms: [{ column: "v", ops: [op] }] });
  return engine.transformDf(inputs.map((v) => ({ v }))).rows.map((r) => r["v"] as ColumnValue);
}

afterEach(() => enableEmbeddedWasm());

describe("batteries entry registers goldenflow-core by default", () => {
  it("the import registered the embedded backend; nothing compiled yet", () => {
    expect(registeredAtImport).toBe(embeddedFlowBackend);
    expect(instantiatedAtImport).toBe(false);
    expect(isWasmEnabled()).toBe(true);
  });

  it("enableWasm() keeps the embedded backend instead of loading the artifact", async () => {
    expect(await enableWasm()).toBe(true);
    expect(getFlowWasmBackend()).toBe(embeddedFlowBackend);
  });

  it("disableWasm() returns to pure TS", () => {
    disableWasm();
    expect(getFlowWasmBackend()).toBeNull();
    expect(isWasmEnabled()).toBe(false);
  });
});

describe("the committed embedded wasm == the Python reference", () => {
  for (const [op, field] of DATE_OPS) {
    it(`${op} matches ${CORPUS.length} dates_corpus rows through the kernel`, () => {
      const c = counting(embeddedFlowBackend);
      setFlowWasmBackend(c.backend);
      expect(runOp(op, CORPUS.map((r) => r.input))).toEqual(CORPUS.map((r) => r[field]));
      expect((c.counts.applyChainJoined ?? 0) + (c.counts.parseDateColumn ?? 0)).toBe(1);
    });
  }

  it("the fused-chain kernel set equals the TS FUSABLE_KERNELS mirror", () => {
    expect(new Set(embeddedFlowBackend.fusableKernelNames())).toEqual(new Set(FUSABLE_KERNELS));
  });

  it("a value containing NUL declines the joined crossing and still matches pure TS", () => {
    const inputs = ["(555) 123\u00004567", "555.123.4567"];
    const viaKernel = runOp("phone_digits", inputs);
    disableWasm();
    expect(viaKernel).toEqual(runOp("phone_digits", inputs));
  });
});

describe("default transformDf reaches the kernel (counted) and matches pure TS", () => {
  for (const n of [200, 5000]) {
    it(`zero-config transformDf at ${n} rows`, () => {
      const rows = sampleRows(n);
      const c = counting(getFlowWasmBackend()!);
      setFlowWasmBackend(c.backend);
      const viaKernel = new TransformEngine().transformDf(rows);

      disableWasm();
      const viaPure = new TransformEngine().transformDf(rows);

      expect(comparable(viaKernel)).toEqual(comparable(viaPure));
      // not vacuous: the cleanup chain and the date parse changed real cells
      const affected = (col: string, t: string): number =>
        viaPure.manifest.records.find((r) => r.column === col && r.transform === t)?.affectedRows ?? 0;
      expect(affected("email", "strip")).toBeGreaterThan(0);
      expect(affected("signup_date", "date_iso8601")).toBeGreaterThan(0);
      const columns = Object.keys(rows[0]!).length;
      expect(c.counts).toMatchObject({
        inferType: columns, // the profiler asks the kernel for every column's type
        // one fused cleanup chain (strip .. collapse_whitespace) for each of the
        // five text columns, plus signup_date's date_iso8601
        applyChainJoined: 6,
        // one column call per string column, never one per value
        nullStandardizeColumn: 5,
        stripTitlesColumn: 2, // first_name / last_name
        buildCanonicalMap: 2, // category_auto_correct on first_name / last_name
        zipNormalize: n,
      });
      expect(c.counts.nullStandardize ?? 0).toBe(0);
      expect(c.counts.stripTitles ?? 0).toBe(0);
    });
  }

  it("phone_digits, soundex and extract_year make one column call each", () => {
    const rows = sampleRows(1000).map((r) => ({ phone: r["phone"], name: r["last_name"], d: r["signup_date"] }));
    const config = {
      transforms: [
        { column: "phone", ops: ["phone_digits"] },
        { column: "name", ops: ["soundex"] },
        { column: "d", ops: ["extract_year"] },
      ],
    };
    const c = counting(getFlowWasmBackend()!);
    setFlowWasmBackend(c.backend);
    const viaKernel = new TransformEngine(config).transformDf(rows);
    disableWasm();
    const viaPure = new TransformEngine(config).transformDf(rows);

    expect(comparable(viaKernel)).toEqual(comparable(viaPure));
    expect(c.counts).toMatchObject({ phoneDigitsColumn: 1, applyChainJoined: 1, parseDateColumn: 1 });
  });
});

type IdRow = { transform: string; input: string | null; expected: string | boolean | null };
const ID_CORPUS: IdRow[] = readFileSync(resolve(here, "identifiers_corpus.jsonl"), "utf8")
  .split("\n")
  .filter((l) => l.trim().length > 0)
  .map((l) => JSON.parse(l) as IdRow);

describe("column crossings == the Python reference (identifiers_corpus)", () => {
  const COLUMN_CALL: Array<[string, keyof FlowWasmBackend]> = [
    ["phone_digits", "phoneDigitsColumn"],
    ["strip_titles", "stripTitlesColumn"],
    ["null_standardize", "nullStandardizeColumn"],
  ];
  for (const [op, call] of COLUMN_CALL) {
    it(`${op}: every corpus row in one ${call} call`, () => {
      const rows = ID_CORPUS.filter((r) => r.transform === op);
      expect(rows.length).toBeGreaterThan(5);
      // non-string cells ride along and keep their slots
      const inputs: ColumnValue[] = [...rows.map((r) => r.input), 42, true];
      const expected: ColumnValue[] = [...rows.map((r) => r.expected as ColumnValue), 42, true];
      const c = counting(embeddedFlowBackend);
      setFlowWasmBackend(c.backend);
      expect(runOp(op, inputs)).toEqual(expected);
      expect(c.counts[call]).toBe(1);
      // and an all-string column (the no-scatter fast path)
      const strs = rows.filter((r) => r.input !== null);
      expect(runOp(op, strs.map((r) => r.input))).toEqual(strs.map((r) => r.expected));
      expect(c.counts[call]).toBe(2);
    });
  }

  it("phoneDigitsColumn: offsets cut every value exactly where the per-value kernel ends", () => {
    // Empty values (zero-length slices), digit-free values, non-ASCII digits the
    // kernel drops, leading/trailing empties, and a lone value.
    const cols: string[][] = [
      ["", "(555) 123-4567", "", "no digits", "\u0661\u0662\u0663", "+1 800 FLOWERS", ""],
      ["x"],
      ["", ""],
      ["\u00e9 1\u00a02\u20033 caf\u00e9 4"],
    ];
    for (const col of cols) {
      expect(embeddedFlowBackend.phoneDigitsColumn(col)).toEqual(
        col.map((v) => embeddedFlowBackend.phoneDigits(v)),
      );
    }
    // A NUL inside a value: the kernel sees an extra piece and declines.
    expect(embeddedFlowBackend.phoneDigitsColumn(["1\u00002", "3"])).toBeNull();
    expect(embeddedFlowBackend.phoneDigitsColumn(["1", "2\u0000"])).toBeNull();
  });

  it("phone_digits / strip_titles / null_standardize decline on a NUL value and still match pure TS", () => {
    for (const op of ["phone_digits", "strip_titles", "null_standardize"]) {
      const inputs: ColumnValue[] = ["Dr. A\u0000B", "N/A", " Mrs Jones ", "x\u0000"];
      const viaKernel = runOp(op, inputs);
      disableWasm();
      expect(viaKernel).toEqual(runOp(op, inputs));
      enableEmbeddedWasm();
    }
  });
});
