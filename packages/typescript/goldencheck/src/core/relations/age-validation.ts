/**
 * Age vs DOB cross-validation profiler.
 * Port of goldencheck/relations/age_validation.py. The per-row scan is the
 * goldencheck-core `age_mismatch` kernel (`checkKernels.ageMismatch`).
 */

import type { TabularData } from "../data.js";
import { isNullish } from "../data.js";
import { type Finding, Severity, makeFinding } from "../types.js";
import type { RelationProfiler } from "../profilers/base.js";
import { ageMismatch } from "../checkKernels.js";

const AGE_EXCLUSIONS = ["stage", "page", "usage", "mileage", "dosage", "voltage"];

function isAgeColumn(name: string): boolean {
  const lower = name.toLowerCase();
  if (!lower.includes("age")) return false;
  return !AGE_EXCLUSIONS.some((exc) => lower.includes(exc));
}

function isDobColumn(name: string): boolean {
  const lower = name.toLowerCase();
  return ["birth", "dob", "born"].some((kw) => lower.includes(kw));
}

const MS_PER_DAY = 86_400_000;
const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})/;

/**
 * Days since 1970-01-01 for a DOB value, or null when it is not a date. An ISO
 * `YYYY-MM-DD` prefix is read as that calendar date (Python reads the column
 * with `%Y-%m-%d`); any other `Date`-parseable value uses its UTC day.
 */
function toEpochDays(v: unknown): number | null {
  if (isNullish(v)) return null;
  const s = String(v);
  const m = ISO_DATE.exec(s);
  if (m) {
    const ms = Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
    return Number.isFinite(ms) ? Math.floor(ms / MS_PER_DAY) : null;
  }
  const ms = new Date(s).getTime();
  return Number.isFinite(ms) ? Math.floor(ms / MS_PER_DAY) : null;
}

/** Days since 1970-01-01 for a proleptic-Gregorian civil date (H. Hinnant's
 *  `days_from_civil`; plain integer arithmetic, so years below 100 are not
 *  remapped the way `Date.UTC` remaps them). */
function daysFromCivil(y: number, m: number, d: number): number {
  const yy = m <= 2 ? y - 1 : y;
  const era = Math.floor(yy / 400);
  const yoe = yy - era * 400;
  const doy = Math.floor((153 * (m + (m > 2 ? -3 : 9)) + 2) / 5) + d - 1;
  const doe = yoe * 365 + Math.floor(yoe / 4) - Math.floor(yoe / 100) + doy;
  return era * 146097 + doe - 719468;
}

function daysInMonth(y: number, m: number): number {
  if (m === 2) return (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0 ? 29 : 28;
  return m === 4 || m === 6 || m === 9 || m === 11 ? 30 : 31;
}

/** Value of the ASCII digit at `s[i]`, or -1. */
function digitAt(s: string, i: number): number {
  const c = s.charCodeAt(i) - 48;
  return c >= 0 && c <= 9 ? c : -1;
}

/** Days since the epoch for a string that is exactly `YYYY-M[M]-D[D]` naming a
 *  real calendar date (year >= 1), else null. Hand-parsed: this runs once per
 *  cell of every candidate column, and a regex was the bulk of its cost. */
function strictYmdDays(s: string): number | null {
  const len = s.length;
  if (len < 8 || len > 10 || s.charCodeAt(4) !== 45 /* - */) return null;
  let y = 0;
  for (let i = 0; i < 4; i++) {
    const c = digitAt(s, i);
    if (c < 0) return null;
    y = y * 10 + c;
  }
  // Month: 1-2 digits after position 4, then '-', then 1-2 digits to the end.
  let i = 5;
  let mo = 0;
  let nd = 0;
  for (; i < len && nd < 3; i++, nd++) {
    const c = digitAt(s, i);
    if (c < 0) break;
    mo = mo * 10 + c;
  }
  if (nd < 1 || nd > 2 || i >= len || s.charCodeAt(i) !== 45) return null;
  i++;
  let d = 0;
  nd = 0;
  for (; i < len; i++, nd++) {
    const c = digitAt(s, i);
    if (c < 0) return null;
    d = d * 10 + c;
  }
  if (nd < 1 || nd > 2) return null;
  if (y < 1 || mo < 1 || mo > 12 || d < 1 || d > daysInMonth(y, mo)) return null;
  return daysFromCivil(y, mo, d);
}

/**
 * A reference-column value as days since the epoch, or null. Mirrors how Python
 * reads a non-DOB column for the reference date (`_parse_date32`): a date or
 * datetime is its (UTC) calendar day; a string must be exactly `%Y-%m-%d`
 * (1- or 2-digit month and day, a real calendar date; anything else, including
 * a datetime string, is null, as `strptime` with `error_is_null`); any other
 * type is not a date.
 */
function referenceValueDays(v: unknown): number | null {
  if (isNullish(v)) return null;
  if (v instanceof Date) {
    const ms = v.getTime();
    return Number.isFinite(ms) ? Math.floor(ms / MS_PER_DAY) : null;
  }
  return typeof v === "string" ? strictYmdDays(v) : null;
}

/**
 * The date ages are measured at, in days since the epoch, exactly as Python's
 * `age_validation._reference_date`: the latest date on or before `todayEpochDays`
 * in the FIRST non-DOB column (column order) that has at least one such date;
 * later columns are not consulted once one qualifies. Nulls, non-dates and
 * future dates are ignored. `todayEpochDays` when no column qualifies.
 */
export function ageReferenceEpochDays(
  data: TabularData,
  dobCols: readonly string[],
  todayEpochDays: number,
): number {
  for (const col of data.columns) {
    if (dobCols.includes(col)) continue;
    let best: number | null = null;
    for (const v of data.column(col)) {
      const d = referenceValueDays(v);
      if (d !== null && d <= todayEpochDays && (best === null || d > best)) best = d;
    }
    if (best !== null) return best;
  }
  return todayEpochDays;
}

export class AgeValidationProfiler implements RelationProfiler {
  profile(data: TabularData): Finding[] {
    const findings: Finding[] = [];

    const ageCols = data.columns.filter(isAgeColumn);
    const dobCols = data.columns.filter(isDobColumn);

    if (ageCols.length === 0 || dobCols.length === 0) return findings;

    // Today's local calendar date in days since the epoch (Python:
    // `date.today()`), then the reference date picked from the other date
    // columns the way Python picks it.
    const today = new Date();
    const todayEpochDays = daysFromCivil(
      today.getFullYear(),
      today.getMonth() + 1,
      today.getDate(),
    );
    const refEpochDays = ageReferenceEpochDays(data, dobCols, todayEpochDays);

    for (const ageCol of ageCols) {
      if (!data.isNumeric(ageCol) && data.dtype(ageCol) !== "string") continue;
      const ageVals = data.column(ageCol);
      const n = ageVals.length;
      const actual = new Float64Array(n);
      for (let i = 0; i < n; i++) {
        actual[i] = isNullish(ageVals[i]) ? NaN : Number(ageVals[i]);
      }

      for (const dobCol of dobCols) {
        const dobVals = data.column(dobCol);
        const dobDays = new Int32Array(n);
        const valid = new Uint8Array(n);
        for (let i = 0; i < n; i++) {
          if (!Number.isFinite(actual[i]!)) continue;
          const d = toEpochDays(dobVals[i]);
          if (d === null) continue;
          dobDays[i] = d;
          valid[i] = 1;
        }
        // One kernel call per (age, dob) pair: goldencheck-core `age_mismatch`
        // (wasm when enabled, the pure-TS mirror otherwise).
        const st = ageMismatch(actual, dobDays, valid, refEpochDays);
        const mismatches = st.mismatchCount;
        const sampleAges = st.sampleIndices.map((i) => String(ageVals[i]));

        if (mismatches > 0) {
          findings.push(
            makeFinding({
              severity: Severity.ERROR,
              column: ageCol,
              check: "cross_column",
              message: `${mismatches} row(s) where ${ageCol} doesn't match calculated age from ${dobCol} — values mismatch by more than 2 years`,
              affectedRows: mismatches,
              sampleValues: sampleAges,
              suggestion: `Verify ${ageCol} values against ${dobCol}`,
              confidence: 0.9,
            }),
          );
        }
      }
    }

    return findings;
  }
}
