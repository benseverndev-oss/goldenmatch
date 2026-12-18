/**
 * M2: the column classifier has one owner, `autoconfig-core::classify_columns`.
 *
 * 1. The pure-TS port (`classifyColumnsPure`, the lean `goldenmatch/core`
 *    fallback) reproduces every golden vector the core and Python share.
 * 2. It also agrees with the wasm core on randomized columns built to hit the
 *    edges a port gets wrong (Unicode digits and spaces, Rust's f64 grammar,
 *    UTF-8 byte lengths, word boundaries, case folding).
 * 3. The golden vectors replayed through the host entry (`profileRows`): with
 *    the backend registered, every classification is one kernel call and gives
 *    the core's answer; without it, zero calls and the same answer.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { classifyColumnsPure } from "../../src/core/autoconfigClassify.js";
import {
  classifyColumns,
  enableAutoconfigWasm,
  type CoreColumnProfile,
  type CoreColumnStats,
} from "../../src/core/autoconfigWasm.js";
import {
  disableAutoconfigWasm,
  getAutoconfigWasmBackend,
  setAutoconfigWasmBackend,
} from "../../src/core/autoconfigWasmBackend.js";
import { profileRows } from "../../src/core/profiler.js";

interface Vector {
  input: {
    name: string;
    dtype: string;
    sample_values: string[];
    null_rate: number;
    cardinality_ratio: number;
    avg_len: number;
  };
  expected: {
    name: string;
    dtype: string;
    col_type: string;
    confidence: number;
    null_rate: number;
    cardinality_ratio: number;
    avg_len: number;
    needs_llm_escalation: boolean;
  };
}

const VECTORS = JSON.parse(
  readFileSync(
    join(dirname(fileURLToPath(import.meta.url)), "fixtures/autoconfig/classifier_vectors.json"),
    "utf8",
  ),
) as Vector[];

const toStats = (v: Vector["input"]): CoreColumnStats => ({
  name: v.name,
  dtype: v.dtype,
  sampleValues: v.sample_values,
  nullRate: v.null_rate,
  cardinalityRatio: v.cardinality_ratio,
  avgLen: v.avg_len,
});
const toJson = (p: CoreColumnProfile) => ({
  name: p.name,
  dtype: p.dtype,
  col_type: p.colType,
  confidence: p.confidence,
  null_rate: p.nullRate,
  cardinality_ratio: p.cardinalityRatio,
  avg_len: p.avgLen,
  needs_llm_escalation: p.needsLlmEscalation,
});

afterEach(() => disableAutoconfigWasm());

describe("classify_columns: pure-TS port == the core's golden vectors", () => {
  it("covers the vector file", () => expect(VECTORS.length).toBeGreaterThanOrEqual(39));
  for (const v of VECTORS) {
    it(`${v.input.name} -> ${v.expected.col_type}`, () => {
      // Float fields within 1e-9, as the Rust golden test compares them (the
      // file's `postal` confidence predates zip joining the name-authoritative
      // set and is one ULP off the core's 0.9).
      const got = toJson(classifyColumnsPure([toStats(v.input)])[0]!);
      expect({ ...got, confidence: 0 }).toEqual({ ...v.expected, confidence: 0 });
      expect(Math.abs(got.confidence - v.expected.confidence)).toBeLessThan(1e-9);
    });
  }
});

// Deterministic PRNG (mulberry32) so a failure reproduces.
function rng(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const NAMES = [
  "email", "e_mail", "phone", "tel", "zip_code", "postal", "city", "velocity", "state", "state_cd",
  "country", "county", "region", "birth_date", "created_at", "dob", "year", "birth_year", "id",
  "user_id", "recordID", "recordid", "account_no", "uuid", "sku", "price", "total", "address",
  "street", "line1", "first_name", "last_name", "name", "surname", "title", "description",
  "authors", "notes", "code", "value", "misc", "col_7",
];
const PIECES = [
  "jane@example.com", "x@y", "a@b.c@d", "555-123-4567", "(555) 123 4567", "+1.555.123.4567",
  "12345", "12345-6789", "1234", "NY", "ny", "Ny", "1999", "1999.0", "2101", "1899", " 2001 ",
  "2001.00", "1e3", "inf", "-NaN", "+.5", "1.", ".", "1,234.5", "1_000", " 42", "٣٤٥", "١٢/٠٣/٢٠٢٠",
  "12/03/2020", "2020-03-12", "3 March 2020", "3\u00a0March\u00a02020", "3 Mär 2020", "12 Main St",
  "12 Main Street, Apt 4", "9 ſt James", "4 Elm Ave", "7 Courtyard", "5 K-way", "Mary Smith",
  "O'Brien", "Jean-Luc", "Al", "José García", "a", "Smith, John; Doe, Jane; Roe, R",
  "A, B, C, D", "Zoë", "\u2003", "x".repeat(60), "é".repeat(30), "word ".repeat(12), "東京都",
  "🙂🙂", "ID-0042", "AB12CD", "0042",
];

function randomColumn(r: () => number): CoreColumnStats {
  const name = NAMES[Math.floor(r() * NAMES.length)]!;
  const n = 1 + Math.floor(r() * 40);
  // Mostly one shape per column (so thresholds are reached), plus noise.
  const base = PIECES[Math.floor(r() * PIECES.length)]!;
  const values: string[] = [];
  for (let i = 0; i < n; i++) {
    const p = r() < 0.75 ? base : PIECES[Math.floor(r() * PIECES.length)]!;
    values.push(r() < 0.3 ? `${p}${i}` : p);
  }
  return { name, dtype: "String", sampleValues: values, nullRate: 0, cardinalityRatio: 1, avgLen: 1 };
}

describe("classify_columns: pure-TS port == wasm core on randomized columns", () => {
  it("agrees on 3,000 columns", () => {
    const r = rng(20261218);
    const cols = Array.from({ length: 3000 }, () => randomColumn(r));
    const pure = classifyColumnsPure(cols);
    const core = classifyColumns(cols);
    const mismatches = cols
      .map((c, i) => ({ c, p: pure[i], k: core[i] }))
      .filter(({ p, k }) => JSON.stringify(p) !== JSON.stringify(k));
    expect(mismatches.slice(0, 5)).toEqual([]);
    // The cases reach every branch, so agreement is not vacuous.
    expect(new Set(core.map((p) => p.colType)).size).toBeGreaterThanOrEqual(12);
  });
});

describe("classify_columns: golden vectors replayed through profileRows", () => {
  // profileRows sends a column's non-blank values (up to 1,000 sampled rows) to
  // the classifier; these vectors fit that shape exactly.
  const replayable = VECTORS.filter(
    (v) =>
      v.input.sample_values.length > 0 &&
      v.input.sample_values.length <= 1000 &&
      v.input.sample_values.every((s) => s.trim().length > 0),
  );

  const replay = (counted: { calls: number }) => {
    for (const v of replayable) {
      const rows = v.input.sample_values.map((s) => ({ [v.input.name]: s }));
      const p = profileRows(rows).byName[v.input.name]!;
      expect([v.input.name, p.inferredType]).toEqual([v.input.name, v.expected.col_type]);
      expect(Math.abs(p.confidence - v.expected.confidence)).toBeLessThan(1e-9);
    }
    return counted.calls;
  };

  it("replays most of the vector file", () => expect(replayable.length).toBeGreaterThanOrEqual(30));

  it("with the core registered: one kernel call per profileRows, the core's answer", () => {
    enableAutoconfigWasm();
    const real = getAutoconfigWasmBackend()!;
    const counted = { calls: 0 };
    setAutoconfigWasmBackend({
      ...real,
      classifyColumns: (cols) => {
        counted.calls += 1;
        return real.classifyColumns(cols);
      },
    });
    expect(replay(counted)).toBe(replayable.length);
  });

  it("lean core (no backend): no kernel call, the same answer from the port", () => {
    disableAutoconfigWasm();
    expect(replay({ calls: 0 })).toBe(0);
  });
});
