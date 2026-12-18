/**
 * profiler.ts — Lightweight per-column data profiler.
 * Edge-safe: no `node:` imports.
 *
 * Ports parts of goldenmatch/core/profiler.py that autoconfig relies on.
 */

import type { Row } from "./types.js";
import { classifyColumnStats } from "./autoconfigClassify.js";
// Type-only (erased — no wasm bytes pulled into the bundle).
import type { CoreColumnStats } from "./autoconfigWasm.js";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

/**
 * The column vocabulary — now the SAME 13 values as the shared autoconfig core
 * (`CoreColumnType` in autoconfigWasm.ts), so the wasm classifier path needs no
 * remap. Renamed from the legacy port (`id`→`identifier`, `text`→`string`) and
 * widened with `address`/`description` (free-text shapes the core distinguishes).
 */
export type ColumnType =
  | "email"
  | "name"
  | "phone"
  | "zip"
  | "address"
  | "geo"
  | "identifier"
  | "description"
  | "numeric"
  | "date"
  | "string"
  | "year"
  | "multi_name";

export interface ColumnProfile {
  readonly name: string;
  readonly nullRate: number;
  readonly nullCount: number;
  readonly totalCount: number;
  readonly distinctCount: number;
  readonly cardinalityRatio: number;
  readonly inferredType: ColumnType;
  readonly avgLength: number;
  readonly maxLength: number;
  readonly sampleValues: readonly string[];
  /** Classifier confidence in [0, 1], from `classify_columns` (as Python's). */
  readonly confidence: number;
}

export interface DatasetProfile {
  readonly rowCount: number;
  readonly columns: readonly ColumnProfile[];
  readonly byName: Readonly<Record<string, ColumnProfile>>;
}

// ---------------------------------------------------------------------------
// Per-column profiling
// ---------------------------------------------------------------------------

function toStringOrNull(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "string") {
    const t = value.trim();
    return t.length === 0 ? null : t;
  }
  return String(value);
}

/**
 * Rows the classifier sees, as Python's `profile_columns`: every row up to
 * `CLASSIFY_SAMPLE_ROWS`, else that many spread evenly over the frame (Python
 * draws a seeded random sample; an even stride is the deterministic analogue
 * and, like it, avoids reading only the head of a sorted file).
 */
export const CLASSIFY_SAMPLE_ROWS = 1000;

function classifySampleIndices(n: number): number[] {
  if (n <= CLASSIFY_SAMPLE_ROWS) return Array.from({ length: n }, (_, i) => i);
  const out: number[] = [];
  for (let k = 0; k < CLASSIFY_SAMPLE_ROWS; k++) out.push(Math.floor((k * n) / CLASSIFY_SAMPLE_ROWS));
  return out;
}

/** The classifier's input for one column: Python's `values`, the non-null,
 *  non-blank sample values as strings (not trimmed). */
function classifyStats(name: string, rawValues: readonly unknown[], sample: readonly number[]): CoreColumnStats {
  const values: string[] = [];
  let nulls = 0;
  let totalLen = 0;
  for (const i of sample) {
    const v = rawValues[i];
    if (v === null || v === undefined) {
      nulls++;
      continue;
    }
    const s = String(v);
    if (s.trim().length === 0) continue;
    values.push(s);
    totalLen += s.length;
  }
  const n = sample.length;
  return {
    name,
    dtype: "String",
    sampleValues: values,
    nullRate: n > 0 ? nulls / n : 0,
    cardinalityRatio: n > 0 ? new Set(values).size / n : 0,
    avgLen: values.length > 0 ? totalLen / values.length : 0,
  };
}

type ColumnStatsOnly = Omit<ColumnProfile, "inferredType" | "confidence">;

function profileColumnStats(name: string, rawValues: readonly unknown[]): ColumnStatsOnly {
  const totalCount = rawValues.length;
  let nullCount = 0;
  const nonNull: string[] = [];
  for (const v of rawValues) {
    const s = toStringOrNull(v);
    if (s === null) nullCount++;
    else nonNull.push(s);
  }

  const distinct = new Set(nonNull);
  const distinctCount = distinct.size;
  const cardinalityRatio = totalCount > 0 ? distinctCount / totalCount : 0;

  let totalLen = 0;
  let maxLen = 0;
  for (const v of nonNull) {
    totalLen += v.length;
    if (v.length > maxLen) maxLen = v.length;
  }
  const avgLength = nonNull.length > 0 ? totalLen / nonNull.length : 0;
  const nullRate = totalCount > 0 ? nullCount / totalCount : 0;

  // Sample values (first 5 unique)
  const sampleValues: string[] = [];
  for (const v of distinct) {
    sampleValues.push(v);
    if (sampleValues.length >= 5) break;
  }

  return {
    name,
    nullRate,
    nullCount,
    totalCount,
    distinctCount,
    cardinalityRatio,
    avgLength,
    maxLength: maxLen,
    sampleValues,
  };
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

/** Profile all columns of a row array. */
export function profileRows(rows: readonly Row[]): DatasetProfile {
  if (rows.length === 0) {
    return { rowCount: 0, columns: [], byName: {} };
  }

  // Collect column names from all rows (not just first)
  const colSet = new Set<string>();
  for (const r of rows) {
    for (const k of Object.keys(r)) {
      if (!k.startsWith("__")) colSet.add(k);
    }
  }
  const columns = [...colSet];

  // Stats over the whole frame; the type from ONE classifier call over every
  // column's sample (the shared core, or its pure-TS port on the lean core).
  const sample = classifySampleIndices(rows.length);
  const stats: ColumnStatsOnly[] = [];
  const classifyInput: CoreColumnStats[] = [];
  for (const col of columns) {
    const values = rows.map((r) => r[col]);
    stats.push(profileColumnStats(col, values));
    classifyInput.push(classifyStats(col, values, sample));
  }
  const classified = classifyColumnStats(classifyInput);

  const profiles: ColumnProfile[] = [];
  const byName: Record<string, ColumnProfile> = {};
  stats.forEach((st, i) => {
    const c = classified[i]!;
    const profile: ColumnProfile = { ...st, inferredType: c.colType, confidence: c.confidence };
    profiles.push(profile);
    byName[st.name] = profile;
  });

  return {
    rowCount: rows.length,
    columns: profiles,
    byName,
  };
}
