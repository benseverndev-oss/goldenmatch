/**
 * Date transforms — the owned deterministic date/datetime kernel, ported
 * byte-for-byte from `goldenflow/transforms/dates.py` (which mirrors the Rust
 * `goldenflow_core::dates`). NO `Date`-parser delegation, NO `dateutil`, NO
 * timezone dependence: `_parseDate` / `_parseDatetime` run the SAME rules as the
 * Python and Rust surfaces so the four fused string transforms
 * (`date_iso8601` / `date_us` / `date_eu` / `datetime_iso8601`, plus the
 * `date_parse` alias) are byte-identical to the WASM `applyChain` kernel.
 *
 * Side-effect module: registers 13 date transforms on import.
 *
 * Supported set (see the Python/Rust module docs): numeric ISO / US-month-first
 * (with dateutil's >12 day-first flip), English month names (abbrev + full),
 * year-only `YYYY`, optional trailing `HH:MM[:SS]` (space- or `T`-separated).
 * 2-digit years use the POSIX pivot (00-68 -> 2000-2068, 69-99 -> 1969-1999).
 * A datetime-bearing string on a date-only transform TRUNCATES to the date.
 * Anything outside the set -> the value passes through unchanged.
 *
 * Routing (plan step 5c): when the WASM backend is active (`enableWasm()`), every
 * date transform hands the whole column to the Rust owner in one crossing: the
 * string-output ones through the chain kernel, the rest through the packed parse
 * (`y*10000 + m*100 + d`), leaving only arithmetic here. The parser below is the
 * pure-TS fallback and is held to the same bytes (`tests/parity/
 * dates-kernel-routing.parity.test.ts`).
 */

import type { ColumnValue } from "../types.js";
import { registerTransform } from "./registry.js";
import { getFlowWasmBackend } from "../wasm/backend.js";

// ---------------------------------------------------------------------------
// Owned deterministic parser (mirror of dates.py / dates.rs)
// ---------------------------------------------------------------------------

type Ymd = [number, number, number];
type Ymdhms = [number, number, number, number, number, number];

const _MONTHS: Readonly<Record<string, number>> = {
  jan: 1, january: 1,
  feb: 2, february: 2,
  mar: 3, march: 3,
  apr: 4, april: 4,
  may: 5,
  jun: 6, june: 6,
  jul: 7, july: 7,
  aug: 8, august: 8,
  sep: 9, sept: 9, september: 9,
  oct: 10, october: 10,
  nov: 11, november: 11,
  dec: 12, december: 12,
};

// Python `date.weekday()` order (Monday = 0), used by extract_day_of_week.
const _DAY_NAMES = [
  "Monday",
  "Tuesday",
  "Wednesday",
  "Thursday",
  "Friday",
  "Saturday",
  "Sunday",
];

function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

function pad4(n: number): string {
  return String(n).padStart(4, "0");
}

// Python's `str.isspace` set, which the reference's `strip()` / `split()` use. JS
// `\s` differs: it lacks U+001C..U+001F and U+0085 and adds U+FEFF.
const _PY_WS = "\\t\\n\\v\\f\\r\\x1c-\\x1f \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
const _WS_CHAR = new RegExp(`[${_PY_WS}]`);
const _WS_RUN = new RegExp(`[${_PY_WS}]+`);
const _WS_LEAD = new RegExp(`^[${_PY_WS}]+`);
const _WS_TRAIL = new RegExp(`[${_PY_WS}]+$`);

/** Python `str.strip()` (see `_PY_WS`). */
function _pyStrip(s: string): string {
  return s.replace(_WS_LEAD, "").replace(_WS_TRAIL, "");
}

function _asciiDigits(s: string): boolean {
  return s.length > 0 && /^[0-9]+$/.test(s);
}

function _monthFromName(tok: string): number | null {
  const key = tok.replace(/\.+$/, "").toLowerCase();
  return key in _MONTHS ? _MONTHS[key]! : null;
}

function _parseDayToken(tok: string): number | null {
  if (!(tok.length > 0 && tok.length <= 2) || !_asciiDigits(tok)) return null;
  return parseInt(tok, 10);
}

function _parseYearToken(tok: string): number | null {
  if (!(tok.length > 0 && tok.length <= 4) || !_asciiDigits(tok)) return null;
  const v = parseInt(tok, 10);
  if (tok.length === 2) return v <= 68 ? 2000 + v : 1900 + v; // POSIX pivot
  return v;
}

function _isLeap(y: number): boolean {
  return (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0;
}

const _DIM: Readonly<Record<number, number>> = {
  1: 31, 3: 31, 5: 31, 7: 31, 8: 31, 10: 31, 12: 31, 4: 30, 6: 30, 9: 30, 11: 30,
};

function _daysInMonth(y: number, m: number): number {
  if (m === 2) return _isLeap(y) ? 29 : 28;
  return _DIM[m] ?? 0;
}

// y >= 1: the Python reference builds a `date`, which has no year 0.
function _validYmd(y: number, m: number, d: number): boolean {
  return y >= 1 && m >= 1 && m <= 12 && d >= 1 && d <= _daysInMonth(y, m);
}

function _finish(y: number, m: number, d: number): Ymd | null {
  return _validYmd(y, m, d) ? [y, m, d] : null;
}

function _interpretNumeric(g1: string, g2: string, g3: string): Ymd | null {
  let y: number;
  let m: number;
  let d: number;
  if (g1.length === 4) {
    // ISO: a 4-digit first group anchors year-first (Y, M, D).
    y = parseInt(g1, 10);
    m = parseInt(g2, 10);
    d = parseInt(g3, 10);
  } else {
    // US month-first: year is the last group; flip to day-first when the month
    // field > 12 and the day field <= 12 (dateutil disambiguation).
    const yOpt = _parseYearToken(g3);
    if (yOpt === null) return null;
    y = yOpt;
    const a = parseInt(g1, 10);
    const b = parseInt(g2, 10);
    if (a > 12 && b <= 12) {
      m = b;
      d = a;
    } else {
      m = a;
      d = b;
    }
  }
  return _finish(y, m, d);
}

function _parseNumeric(s: string): Ymd | null {
  for (const sep of ["-", "/"]) {
    const parts = s.split(sep);
    if (parts.length === 3 && parts.every((p) => p.length > 0 && p.length <= 4 && _asciiDigits(p))) {
      const r = _interpretNumeric(parts[0]!, parts[1]!, parts[2]!);
      if (r !== null) return r;
    }
  }
  return null;
}

function _parseMonthName(s: string): Ymd | null {
  const toks = s
    .split(_WS_RUN)
    .map((tok) => tok.replace(/,+$/, ""))
    .filter((t) => t.length > 0);
  const n = toks.length;
  if (n === 3) {
    let m = _monthFromName(toks[0]!);
    if (m !== null) {
      // "Mon Day Year"
      const d = _parseDayToken(toks[1]!);
      const y = _parseYearToken(toks[2]!);
      return d !== null && y !== null ? _finish(y, m, d) : null;
    }
    m = _monthFromName(toks[1]!);
    if (m !== null) {
      // "Day Mon Year"
      const d = _parseDayToken(toks[0]!);
      const y = _parseYearToken(toks[2]!);
      return d !== null && y !== null ? _finish(y, m, d) : null;
    }
    return null;
  }
  if (n === 2) {
    const m = _monthFromName(toks[0]!);
    if (m !== null) {
      // "Mon Year" -> day 1
      const y = _parseYearToken(toks[1]!);
      return y !== null ? _finish(y, m, 1) : null;
    }
    return null;
  }
  return null;
}

function _parseDateYmd(sRaw: string): Ymd | null {
  const s = _pyStrip(sRaw);
  if (!s) return null;
  if (s.length === 4 && _asciiDigits(s)) {
    const y = parseInt(s, 10); // year-only; "0000" is a miss (no year 0)
    return y >= 1 ? [y, 1, 1] : null;
  }
  const r = _parseNumeric(s);
  if (r !== null) return r;
  return _parseMonthName(s);
}

function _looksLikeTime(tok: string): boolean {
  const parts = tok.split(":");
  return (
    (parts.length === 2 || parts.length === 3) &&
    parts.every((p) => p.length > 0 && p.length <= 2 && _asciiDigits(p))
  );
}

function _parseTime(t: string): [number, number, number] | null {
  const parts = t.split(":");
  if (parts.length !== 2 && parts.length !== 3) return null;
  if (parts.some((p) => !(p.length > 0 && p.length <= 2) || !_asciiDigits(p))) return null;
  const hh = parseInt(parts[0]!, 10);
  const mm = parseInt(parts[1]!, 10);
  const ss = parts.length === 3 ? parseInt(parts[2]!, 10) : 0;
  return hh < 24 && mm < 60 && ss < 60 ? [hh, mm, ss] : null;
}

function _peelTime(s: string): [string, string | null] {
  const n = s.length;
  // ISO 'T' flanked by ASCII digits separates date and time.
  for (let i = 0; i < n; i++) {
    if (
      s[i] === "T" &&
      i > 0 &&
      i < n - 1 &&
      s[i - 1]! >= "0" &&
      s[i - 1]! <= "9" &&
      s[i + 1]! >= "0" &&
      s[i + 1]! <= "9"
    ) {
      return [s.slice(0, i), s.slice(i + 1)];
    }
  }
  // Trailing whitespace-delimited time token.
  let last = -1;
  for (let i = 0; i < n; i++) {
    if (_WS_CHAR.test(s[i]!)) last = i;
  }
  if (last >= 0) {
    const head = s.slice(0, last);
    const tail = s.slice(last + 1);
    if (_looksLikeTime(tail)) return [head.replace(_WS_TRAIL, ""), tail];
  }
  return [s, null];
}

function _parseDatetime(valRaw: string): Ymdhms | null {
  const s = _pyStrip(valRaw);
  if (!s) return null;
  const [datePart, timePart] = _peelTime(s);
  const dr = _parseDateYmd(datePart);
  if (dr === null) return null;
  let hms: [number, number, number] | null;
  if (timePart === null) {
    hms = [0, 0, 0];
  } else {
    hms = _parseTime(timePart);
    if (hms === null) return null;
  }
  return [dr[0], dr[1], dr[2], hms[0], hms[1], hms[2]];
}

/** Parse to `[y, m, d]` (truncating any valid trailing time), or `null`. */
function _parseDate(val: string): Ymd | null {
  const r = _parseDatetime(val);
  if (r === null) return null;
  return [r[0], r[1], r[2]];
}

// ---------------------------------------------------------------------------
// Kernel routing (goldenflow-core::dates via the WASM backend)
// ---------------------------------------------------------------------------

/** The non-null cells of a column as strings, with their row indices. */
function _cells(values: readonly ColumnValue[]): { idx: number[]; strs: string[] } {
  const idx: number[] = [];
  const strs: string[] = [];
  for (let i = 0; i < values.length; i++) {
    const v = values[i];
    if (v === null || v === undefined) continue;
    idx.push(i);
    strs.push(String(v));
  }
  return { idx, strs };
}

/**
 * A string-output date transform over the whole column through the chain kernel
 * (one crossing), or `null` when the WASM backend is off or declines. A miss
 * passes the cell through unchanged (the ORIGINAL value, not its string form),
 * exactly as the pure-TS path does.
 */
function _kernelStrings(values: readonly ColumnValue[], name: string): ColumnValue[] | null {
  const b = getFlowWasmBackend();
  if (b === null) return null;
  const { idx, strs } = _cells(values);
  const res = b.applyChainJoined(strs, [name]);
  if (res === null || res.values.length !== strs.length) return null;
  const out = values.slice();
  for (let k = 0; k < idx.length; k++) {
    const r = res.values[k]!;
    if (r !== strs[k]) out[idx[k]!] = r;
  }
  return out;
}

/**
 * The kernel's packed parse per row (`y*10000 + m*100 + d`; `0` = miss; `-1` =
 * null cell), or `null` when the WASM backend is off or declines.
 */
function _kernelPacked(values: readonly ColumnValue[]): Int32Array | null {
  const b = getFlowWasmBackend();
  if (b === null) return null;
  const { idx, strs } = _cells(values);
  const packed = b.parseDateColumn(strs);
  if (packed === null || packed.length !== strs.length) return null;
  const out = new Int32Array(values.length).fill(-1);
  for (let k = 0; k < idx.length; k++) out[idx[k]!] = packed[k]!;
  return out;
}

/** Pure-TS packed parse, the same shape as `_kernelPacked`. */
function _tsPacked(values: readonly ColumnValue[]): Int32Array {
  const out = new Int32Array(values.length);
  for (let i = 0; i < values.length; i++) {
    const v = values[i];
    if (v === null || v === undefined) {
      out[i] = -1;
      continue;
    }
    const d = _parseDate(String(v));
    out[i] = d ? d[0] * 10000 + d[1] * 100 + d[2] : 0;
  }
  return out;
}

/** Packed parse per row: the kernel when the WASM backend is on, else pure TS. */
function _packed(values: readonly ColumnValue[]): Int32Array {
  return _kernelPacked(values) ?? _tsPacked(values);
}

/** Map each row by its packed parse: null cell -> null, miss -> `onMiss(v)`. */
function _mapPacked(
  values: readonly ColumnValue[],
  onHit: (y: number, m: number, d: number) => ColumnValue,
  onMiss: (v: ColumnValue) => ColumnValue,
): ColumnValue[] {
  const packed = _packed(values);
  const out: ColumnValue[] = new Array(values.length);
  for (let i = 0; i < values.length; i++) {
    const p = packed[i]!;
    if (p < 0) out[i] = null;
    else if (p === 0) out[i] = onMiss(values[i]!);
    else out[i] = onHit(Math.floor(p / 10000), Math.floor(p / 100) % 100, p % 100);
  }
  return out;
}

const _null = (): ColumnValue => null;

/** A UTC `Date` for (y, m, d + dayOffset), exact for years 1..99 too
 * (`Date.UTC` maps years 0-99 to 1900-1999; `setUTCFullYear` does not). */
function _utcDate(y: number, m: number, d: number, dayOffset = 0): Date {
  const dt = new Date(0);
  dt.setUTCFullYear(y, m - 1, d + dayOffset);
  return dt;
}

// ---------------------------------------------------------------------------
// date_iso8601 / date_parse (series, date, 50/55) — parse -> YYYY-MM-DD
// ---------------------------------------------------------------------------

function dateIso8601(values: readonly ColumnValue[]): ColumnValue[] {
  const routed = _kernelStrings(values, "date_iso8601");
  if (routed !== null) return routed;
  return values.map((v) => {
    if (v === null) return null;
    const s = String(v);
    const d = _parseDate(s);
    if (!d) return v;
    return `${pad4(d[0])}-${pad2(d[1])}-${pad2(d[2])}`;
  });
}

registerTransform(
  { name: "date_iso8601", inputTypes: ["date"], autoApply: true, priority: 50, mode: "series" },
  dateIso8601,
);

registerTransform(
  { name: "date_parse", inputTypes: ["date"], priority: 55, mode: "series" },
  dateIso8601,
);

// ---------------------------------------------------------------------------
// date_us (series, date, 50) — parse -> MM/DD/YYYY
// ---------------------------------------------------------------------------

function dateUs(values: readonly ColumnValue[]): ColumnValue[] {
  const routed = _kernelStrings(values, "date_us");
  if (routed !== null) return routed;
  return values.map((v) => {
    if (v === null) return null;
    const s = String(v);
    const d = _parseDate(s);
    if (!d) return v;
    return `${pad2(d[1])}/${pad2(d[2])}/${pad4(d[0])}`;
  });
}

registerTransform(
  { name: "date_us", inputTypes: ["date"], priority: 50, mode: "series" },
  dateUs,
);

// ---------------------------------------------------------------------------
// date_eu (series, date, 50) — parse -> DD/MM/YYYY
// ---------------------------------------------------------------------------

function dateEu(values: readonly ColumnValue[]): ColumnValue[] {
  const routed = _kernelStrings(values, "date_eu");
  if (routed !== null) return routed;
  return values.map((v) => {
    if (v === null) return null;
    const s = String(v);
    const d = _parseDate(s);
    if (!d) return v;
    return `${pad2(d[2])}/${pad2(d[1])}/${pad4(d[0])}`;
  });
}

registerTransform(
  { name: "date_eu", inputTypes: ["date"], priority: 50, mode: "series" },
  dateEu,
);

// ---------------------------------------------------------------------------
// age_from_dob (series, date, 40, param: reference_date=null)
// ---------------------------------------------------------------------------

function ageFromDob(
  values: readonly ColumnValue[],
  referenceDate: unknown = null,
): ColumnValue[] {
  // Python: `_parse_date(reference_date) or date.today()` -- an unparseable
  // reference falls back to today rather than skipping the column.
  const now = new Date();
  const today: Ymd = [now.getFullYear(), now.getMonth() + 1, now.getDate()];
  const ref: Ymd = (referenceDate ? _parseDate(String(referenceDate)) : null) ?? today;
  // Python `_age_scalar`: a miss is None.
  return _mapPacked(
    values,
    // (ref.month, ref.day) < (dob.month, dob.day) -> not had birthday yet.
    (y, m, d) => ref[0] - y - (ref[1] < m || (ref[1] === m && ref[2] < d) ? 1 : 0),
    _null,
  );
}

registerTransform(
  { name: "age_from_dob", inputTypes: ["date"], priority: 40, mode: "series" },
  ageFromDob,
);

// ---------------------------------------------------------------------------
// datetime_iso8601 (series, date, 50) — parse -> YYYY-MM-DDTHH:MM:SS
// ---------------------------------------------------------------------------

function datetimeIso8601(values: readonly ColumnValue[]): ColumnValue[] {
  const routed = _kernelStrings(values, "datetime_iso8601");
  if (routed !== null) return routed;
  return values.map((v) => {
    if (v === null) return null;
    const s = String(v);
    const r = _parseDatetime(s);
    if (!r) return v;
    return `${pad4(r[0])}-${pad2(r[1])}-${pad2(r[2])}T${pad2(r[3])}:${pad2(r[4])}:${pad2(r[5])}`;
  });
}

registerTransform(
  { name: "datetime_iso8601", inputTypes: ["date"], priority: 50, mode: "series" },
  datetimeIso8601,
);

// ---------------------------------------------------------------------------
// extract_year/month/day/quarter/day_of_week (series, date, 35)
// A parse miss is null, as in the Python reference (`_extract_*_py`).
// ---------------------------------------------------------------------------

function extractYear(values: readonly ColumnValue[]): ColumnValue[] {
  return _mapPacked(values, (y) => y, _null);
}

function extractMonth(values: readonly ColumnValue[]): ColumnValue[] {
  return _mapPacked(values, (_y, m) => m, _null);
}

function extractDay(values: readonly ColumnValue[]): ColumnValue[] {
  return _mapPacked(values, (_y, _m, d) => d, _null);
}

function extractQuarter(values: readonly ColumnValue[]): ColumnValue[] {
  return _mapPacked(values, (_y, m) => Math.floor((m - 1) / 3) + 1, _null);
}

function extractDayOfWeek(values: readonly ColumnValue[]): ColumnValue[] {
  // Python `date.weekday()` (Monday = 0).
  return _mapPacked(
    values,
    (y, m, d) => _DAY_NAMES[(_utcDate(y, m, d).getUTCDay() + 6) % 7]!,
    _null,
  );
}

registerTransform({ name: "extract_year", inputTypes: ["date"], priority: 35, mode: "series" }, extractYear);
registerTransform({ name: "extract_month", inputTypes: ["date"], priority: 35, mode: "series" }, extractMonth);
registerTransform({ name: "extract_day", inputTypes: ["date"], priority: 35, mode: "series" }, extractDay);
registerTransform({ name: "extract_quarter", inputTypes: ["date"], priority: 35, mode: "series" }, extractQuarter);
registerTransform({ name: "extract_day_of_week", inputTypes: ["date"], priority: 35, mode: "series" }, extractDayOfWeek);

// ---------------------------------------------------------------------------
// date_shift (series, date, 30, param: days=0) — add days, return ISO date
// ---------------------------------------------------------------------------

function dateShift(
  values: readonly ColumnValue[],
  days: unknown = 0,
): ColumnValue[] {
  const shift = typeof days === "number" ? days : Number(days) || 0;
  // Mirror of Python `date + timedelta(days=...)` then `.isoformat()`; a miss
  // passes the value through. Python's `date` only spans 0001-01-01..9999-12-31
  // and the addition raises `OverflowError("date value out of range")` past it
  // (the engine then records the error and keeps the column); `setUTCFullYear`
  // would instead emit 10000-01-01 or 0000-12-31, so throw the same error.
  return _mapPacked(
    values,
    (y, m, d) => {
      const dt = _utcDate(y, m, d, shift);
      const yy = dt.getUTCFullYear();
      if (!(yy >= 1 && yy <= 9999)) throw new RangeError("date value out of range");
      return `${pad4(yy)}-${pad2(dt.getUTCMonth() + 1)}-${pad2(dt.getUTCDate())}`;
    },
    (v) => v,
  );
}

registerTransform(
  { name: "date_shift", inputTypes: ["date"], priority: 30, mode: "series" },
  dateShift,
);

// ---------------------------------------------------------------------------
// date_validate (series, date|string, 60) — returns boolean
// ---------------------------------------------------------------------------

function dateValidate(values: readonly ColumnValue[]): ColumnValue[] {
  return _mapPacked(values, () => true, () => false);
}

registerTransform(
  { name: "date_validate", inputTypes: ["date", "string"], priority: 60, mode: "series" },
  dateValidate,
);
