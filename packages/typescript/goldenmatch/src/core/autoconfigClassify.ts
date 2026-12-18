/**
 * autoconfigClassify.ts — the column classifier (`classify_columns`).
 * Edge-safe: no `node:` imports.
 *
 * Migration M2 of `docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md`:
 * which type each column is (`email`, `name`, `description`, ...) is owned by
 * `autoconfig-core` (`src/classify.rs`), the classifier the Python native wheel
 * runs. `classifyColumnStats` calls it through the wasm backend when one is
 * registered (the batteries `goldenmatch` entry registers it by default) and
 * otherwise runs `classifyColumnsPure`, a port of the same Rust, pinned to the
 * core's golden vectors (`tests/parity/autoconfig-classify.parity.test.ts`).
 *
 * The port follows the Rust, not Python's `re`: `\d \w \s \b` are Unicode-aware
 * (Rust `regex`), numbers parse with Rust's `f64` grammar, lengths are UTF-8
 * bytes (`str::len`), and `trim` is Rust's `White_Space` trim.
 */
import { getAutoconfigWasmBackend } from "./autoconfigWasmBackend.js";
import { classifyByName } from "./classifyByName.js";
// Type-only (erased): the heavy loader is never pulled into the lean bundle.
import type { CoreColumnProfile, CoreColumnStats, CoreColumnType } from "./autoconfigWasm.js";

// Rust `regex` Unicode classes, spelled out for JS (`\d \w \s` are ASCII in JS).
const D = "\\p{Nd}";
const W = "[\\p{Alphabetic}\\p{M}\\p{Nd}\\p{Pc}\\p{Join_Control}]";
const S = "\\p{White_Space}";

const PHONE_STRIP_RE = new RegExp(`[()\\-+.${S}]`, "gu");
const DATE_PATTERNS: readonly RegExp[] = [
  new RegExp(`^${D}{1,2}[/\\-]${D}{1,2}[/\\-]${D}{2,4}$`, "u"),
  new RegExp(`^${D}{4}[/\\-]${D}{1,2}[/\\-]${D}{1,2}$`, "u"),
  new RegExp(`^${D}{1,2}${S}${W}+${S}${D}{2,4}$`, "u"),
];
// `\b(...)\b` with Rust's Unicode word boundary; `(?i)` with Unicode simple
// case folding (JS /iu folds `ſ` -> s and the Kelvin sign -> k, as Rust does).
const ADDRESS_WORDS_RE = new RegExp(
  `(?<!${W})(st|street|ave|avenue|rd|road|dr|drive|blvd|boulevard|ln|lane|ct|court|way|pl|place|cir|circle)(?!${W})`,
  "iu",
);
const NAME_RE = /^[A-Za-z][A-Za-z \-']{0,28}[A-Za-z]$|^[A-Za-z]{2,3}$/;
const RUST_WS = /^\p{White_Space}+|\p{White_Space}+$/gu;
// Rust `str::parse::<f64>()`: no whitespace, no `_`, ASCII digits; accepts
// inf / infinity / nan in any case.
const RUST_F64 = /^[+-]?(?:inf|infinity|nan|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)$/i;

const rustTrim = (v: string): string => v.replace(RUST_WS, "");
const isAsciiDigits = (v: string): boolean => v.length > 0 && /^[0-9]+$/.test(v);
const parseF64 = (v: string): number | null => {
  if (!RUST_F64.test(v)) return null;
  const lower = v.toLowerCase().replace(/^[+-]/, "");
  if (lower === "nan") return Number.NaN;
  if (lower === "inf" || lower === "infinity") {
    return v.startsWith("-") ? Number.NEGATIVE_INFINITY : Number.POSITIVE_INFINITY;
  }
  return Number(v);
};

/** UTF-8 byte length, as Rust `str::len`. */
function utf8Len(v: string): number {
  let n = 0;
  for (let i = 0; i < v.length; i++) {
    const c = v.charCodeAt(i);
    if (c < 0x80) n += 1;
    else if (c < 0x800) n += 2;
    else if (c >= 0xd800 && c <= 0xdbff && i + 1 < v.length) {
      const d = v.charCodeAt(i + 1);
      if (d >= 0xdc00 && d <= 0xdfff) {
        n += 4;
        i++;
      } else n += 3;
    } else n += 3;
  }
  return n;
}

/** `guess_type` (profiler `_guess_type`). */
function guessType(values: readonly string[]): string {
  if (values.length === 0) return "text";
  const n = values.length;
  const share = (pred: (v: string) => boolean): number => {
    let c = 0;
    for (const v of values) if (pred(v)) c++;
    return c / n;
  };

  if (
    share((v) => {
      const at = v.lastIndexOf("@");
      return at >= 0 && v.slice(at + 1).includes(".");
    }) > 0.6
  )
    return "email";
  if (
    share((v) => {
      const s = v.replace(PHONE_STRIP_RE, "");
      return isAsciiDigits(s) && s.length >= 7 && s.length <= 15;
    }) > 0.6
  )
    return "phone";
  if (
    share((v) => {
      const c = v.replaceAll("-", "");
      return isAsciiDigits(c) && (c.length === 5 || c.length === 9);
    }) > 0.6
  )
    return "zip";
  if (share((v) => v.length === 2 && /^[A-Z]{2}$/.test(v)) > 0.6) return "state";
  if (share((v) => parseF64(v.replaceAll(",", "")) !== null) > 0.6) return "numeric";
  if (share((v) => NAME_RE.test(rustTrim(v))) > 0.6) return "name";
  if (share((v) => /[0-9]/.test(v) && ADDRESS_WORDS_RE.test(v)) > 0.4) return "address";
  if (share((v) => DATE_PATTERNS.some((p) => p.test(rustTrim(v)))) > 0.4) return "date";
  return "text";
}

/** `is_year`: a 4-digit year in 1900-2100, tolerating `1999.0`. */
function isYear(v: string): boolean {
  const t = rustTrim(v);
  const f = parseF64(t);
  if (f === null || !Number.isFinite(f)) return false;
  if (Math.abs(f) > 9223372036854775807) return false;
  const n = Math.trunc(f);
  if (n < 1900 || n > 2100) return false;
  return String(n) === rustTrim(t.replaceAll(".0", ""));
}

/** `classify_by_data`. */
function classifyByData(values: readonly string[]): [CoreColumnType, number] {
  if (values.length === 0) return ["string", 0.0];
  const dataType = guessType(values);

  if ((dataType === "phone" || dataType === "zip" || dataType === "numeric") && values.length >= 10) {
    const ratio = new Set(values).size / values.length;
    const floor = Math.max(1.0 - 1.0 / Math.sqrt(values.length), 0.95);
    if (ratio >= floor) return ["identifier", 0.9];
  }

  if (values.every(isYear)) return ["year", 0.9];

  const MAP: Record<string, CoreColumnType> = {
    email: "email",
    phone: "phone",
    zip: "zip",
    state: "geo",
    numeric: "numeric",
    name: "name",
    address: "address",
    date: "date",
  };
  let colType: CoreColumnType = MAP[dataType] ?? "string";

  let totalLen = 0;
  for (const v of values) totalLen += utf8Len(v);
  const avgLen = totalLen / Math.max(values.length, 1);

  if (colType === "string") {
    let rowsWithDelim = 0;
    let totalDelims = 0;
    for (const v of values) {
      if (v.includes(",") || v.includes(";")) {
        rowsWithDelim++;
        for (const ch of v) if (ch === "," || ch === ";") totalDelims++;
      }
    }
    const delimRatio = rowsWithDelim / Math.max(values.length, 1);
    const avgDelims = rowsWithDelim > 0 ? totalDelims / rowsWithDelim : 0.0;
    if (avgLen > 30.0 && delimRatio >= 0.7 && avgDelims >= 2.0) return ["multi_name", 0.7];
    if (avgLen > 50.0) colType = "description";
  }

  return [colType, colType !== "string" ? 0.7 : 0.3];
}

const NAME_AUTHORITATIVE: ReadonlySet<CoreColumnType> = new Set([
  "date",
  "geo",
  "identifier",
  "numeric",
  "year",
  "zip",
]);
const HIGH_CONFIDENCE: ReadonlySet<CoreColumnType> = new Set(["date", "geo", "email", "identifier"]);

/** Pure-TS `classify_columns`: the lean-core fallback, pinned to the core. */
export function classifyColumnsPure(cols: readonly CoreColumnStats[]): CoreColumnProfile[] {
  return cols.map((cs) => {
    const nameType = classifyByName(cs.name) as CoreColumnType | null;
    const [dataType, dataConf] = classifyByData(cs.sampleValues);
    let colType: CoreColumnType;
    let confidence: number;
    if (nameType !== null) {
      if (NAME_AUTHORITATIVE.has(nameType)) [colType, confidence] = [nameType, 0.9];
      else if (dataType !== "string")
        [colType, confidence] =
          nameType === dataType ? [nameType, Math.min(dataConf + 0.2, 1.0)] : [dataType, dataConf];
      else [colType, confidence] = [nameType, 0.6];
    } else [colType, confidence] = [dataType, dataConf];
    const needsLlmEscalation =
      (confidence < 0.8 || colType === "string" || colType === "numeric") && !HIGH_CONFIDENCE.has(colType);
    return {
      name: cs.name,
      dtype: cs.dtype,
      colType,
      confidence,
      nullRate: cs.nullRate,
      cardinalityRatio: cs.cardinalityRatio,
      avgLen: cs.avgLen,
      needsLlmEscalation,
    };
  });
}

/**
 * Classify columns: the shared core when the autoconfig wasm backend is
 * registered, else the pure-TS port. One call per auto-config (all columns).
 */
export function classifyColumnStats(cols: readonly CoreColumnStats[]): CoreColumnProfile[] {
  const backend = getAutoconfigWasmBackend();
  return backend !== null ? backend.classifyColumns(cols) : classifyColumnsPure(cols);
}
