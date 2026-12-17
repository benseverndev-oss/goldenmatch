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

/**
 * Days since 1970-01-01 for a DOB value, or null when it is not a date, exactly
 * as Python's `_parse_date32` reads the column: a `Date` is its UTC calendar
 * day; a string is `%Y-%m-%d` read the chrono way (`parseYmdEpochDays`), so a
 * two-digit or `00xx` year is that literal year, never 19xx. Any other type is
 * not a date (Python skips a non-string, non-date column).
 */
function toEpochDays(v: unknown): number | null {
  if (isNullish(v)) return null;
  if (v instanceof Date) {
    const ms = v.getTime();
    return Number.isFinite(ms) ? Math.floor(ms / MS_PER_DAY) : null;
  }
  return typeof v === "string" ? parseYmdEpochDays(v) : null;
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
  // `% 4 === 0` etc. hold for negative (proleptic) years too: -4 % 4 === -0.
  if (m === 2) return (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0 ? 29 : 28;
  return m === 4 || m === 6 || m === 9 || m === 11 ? 30 : 31;
}

/** Value of the ASCII digit at `s[i]`, or -1. */
function digitAt(s: string, i: number): number {
  const c = s.charCodeAt(i) - 48;
  return c >= 0 && c <= 9 ? c : -1;
}

/** Unicode White_Space (Rust `char::is_whitespace`, which chrono skips before a
 *  number); JS `\s` differs (it adds U+FEFF and drops U+0085). */
function isWs(c: number): boolean {
  return (
    (c >= 0x09 && c <= 0x0d) ||
    c === 0x20 ||
    c === 0x85 ||
    c === 0xa0 ||
    c === 0x1680 ||
    (c >= 0x2000 && c <= 0x200a) ||
    c === 0x2028 ||
    c === 0x2029 ||
    c === 0x202f ||
    c === 0x205f ||
    c === 0x3000
  );
}

/** chrono's representable year range (`NaiveDate::MIN`/`MAX`). */
const MIN_YEAR = -262143;
const MAX_YEAR = 262142;

/**
 * Days since the epoch for a `%Y-%m-%d` string, or null: the Python reference
 * (`str.to_date("%Y-%m-%d", strict=False)`, i.e. chrono, as is the
 * goldencheck-core `str_to_date` kernel). Hand-parsed (this runs once per cell):
 *
 * - whitespace is skipped before each number, never after the day;
 * - `%Y` is the LITERAL year: 1-4 digits unsigned (`50` and `0050` are both
 *   the year 50, no century pivot), or a `+`/`-` sign and any digits;
 * - `%m` / `%d` are 1-2 digits and must name a real proleptic-Gregorian date
 *   (year 0 and negative years included, within chrono's range).
 */
export function parseYmdEpochDays(s: string): number | null {
  const len = s.length;
  let i = 0;
  const skipWs = (): void => {
    while (i < len && isWs(s.charCodeAt(i))) i++;
  };
  const digits = (max: number): number | null => {
    let v = 0;
    let n = 0;
    while (i < len && n < max) {
      const c = digitAt(s, i);
      if (c < 0) break;
      v = v * 10 + c;
      i++;
      n++;
    }
    return n === 0 ? null : v;
  };

  skipWs();
  let sign = 0;
  const c0 = s.charCodeAt(i);
  if (c0 === 43 /* + */ || c0 === 45 /* - */) {
    sign = c0 === 45 ? -1 : 1;
    i++;
  }
  // Signed: any number of digits (bounded by the range check); unsigned: <= 4.
  const yAbs = digits(sign === 0 ? 4 : 10);
  if (yAbs === null) return null;
  const y = sign === -1 ? -yAbs : yAbs;
  if (i >= len || s.charCodeAt(i) !== 45) return null;
  i++;
  skipWs();
  const mo = digits(2);
  if (mo === null || i >= len || s.charCodeAt(i) !== 45) return null;
  i++;
  skipWs();
  const d = digits(2);
  if (d === null || i !== len) return null;
  if (y < MIN_YEAR || y > MAX_YEAR) return null;
  if (mo < 1 || mo > 12 || d < 1 || d > daysInMonth(y, mo)) return null;
  return daysFromCivil(y, mo, d);
}

/**
 * A reference-column value as days since the epoch, or null. Mirrors how Python
 * reads a non-DOB column for the reference date (`_parse_date32`, then
 * `_reference_date`): read exactly like a DOB (`toEpochDays`: a date is its UTC
 * calendar day, a string is chrono `%Y-%m-%d`, anything else is not a date),
 * then dates before 0001-01-01 are skipped (chrono reads year 0 and signed
 * years; a `datetime.date` can't hold them).
 */
function referenceValueDays(v: unknown): number | null {
  const d = toEpochDays(v);
  return d !== null && d >= DAY_0001_01_01 ? d : null;
}

/** 0001-01-01 in days since the epoch. */
const DAY_0001_01_01 = -719162;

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
