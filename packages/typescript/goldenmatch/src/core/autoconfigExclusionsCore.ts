/**
 * autoconfigExclusionsCore.ts — the auto-config column-exclusion decision
 * (`decide_exclusions`). Edge-safe: no `node:` imports.
 *
 * Migration M6 of `docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md`:
 * which columns the six GoldenCheck preflight detectors (audit timestamps,
 * system hashes, lifecycle flags, free-text notes, foreign-system IDs, sentinel
 * values) take out of the candidate pool before the controller starts is owned
 * by `autoconfig-core` (`src/exclusions.rs`). Python has run them since #404;
 * TS ran none. With the wasm backend registered, `decideExclusions` calls the
 * core; otherwise it runs `decideExclusionsPure`, a port of the same JSON
 * contract pinned to the core by the golden vectors Python emits
 * (`tests/parity/autoconfig-exclusions-core.parity.test.ts`).
 *
 * The host measures, the core decides: `measureColumn` computes, over the rows,
 * what Python's `_build_column_profile` and `_sample_non_null_values` compute
 * over a polars column (null counts as one distinct value, as `n_unique` does;
 * mean length in code points; the first 1,000 non-null values as Python
 * `str(v)`). The first core call names the columns to measure.
 *
 * Wire shape is the core's snake_case JSON, so the pure port, the wasm call and
 * the Python reference all speak one format.
 */
import { getAutoconfigWasmBackend } from "./autoconfigWasmBackend.js";
import { pyFixed } from "./autoconfigFieldsCore.js";
import type { Row } from "./types.js";

// ---------------------------------------------------------------------------
// Wire types
// ---------------------------------------------------------------------------

export interface ExclusionColumnJson {
  cardinality_ratio: number;
  null_rate: number;
  distinct_count: number;
  dtype: string;
  mean_string_length: number | null;
  sample: string[];
}

export interface ExclusionsInputJson {
  columns: string[];
  skip: string[];
  force_exclude: string[];
  force_include: string[];
  measured: Record<string, ExclusionColumnJson>;
}

export interface ExcludedColumnJson {
  column: string;
  detector: string;
  reason: string;
  evidence: Record<string, unknown>;
}

export type ExclusionsOutputJson =
  | { kind: "need"; measure: string[] }
  | { kind: "decided"; excluded: ExcludedColumnJson[] };

// ---------------------------------------------------------------------------
// Python string semantics
// ---------------------------------------------------------------------------

/** `str.isspace()`: Unicode White_Space plus U+001C..U+001F. */
const PY_SPACE = /[\t\n\v\f\r \x1c-\x1f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]/u;
const PY_SPACE_EDGES = new RegExp(`^${PY_SPACE.source}+|${PY_SPACE.source}+$`, "gu");

const pyStrip = (s: string): string => s.replace(PY_SPACE_EDGES, "");

/**
 * Python `re`: `$` also matches before a final newline, and `.` excludes only
 * `\n` (JS also excludes `\r`, U+2028, U+2029), so patterns here write
 * `[^\n]` for `.`. `match` anchors at the start.
 */
function pyRe(pattern: string, opts: { icase: boolean; match: boolean }): RegExp {
  const p = pattern.replace(/\$/g, "(?=\\n?$)");
  return new RegExp(opts.match ? `^(?:${p})` : p, opts.icase ? "iu" : "u");
}

/** Python `round(x, n)`: ties to even on the binary value. */
const pyRound = (x: number, n: number): number => Number(pyFixed(x, n));

const AUDIT_NAME_RE = pyRe(
  "^(created|updated|modified|inserted|deleted|last_seen|first_seen|sync)_(at|on|date|time|ts|timestamp)$" +
    "|^[^\\n]+_(at|on|timestamp|ts)$" +
    "|^(created|updated|modified|inserted|deleted)$",
  { icase: true, match: true },
);
const FOREIGN_ID_NAME_RE = pyRe(
  "external_id|legacy_id|source_id|etl_batch|migration_id|[^\\n]+_(pk|uuid|guid)$|^(pk|uuid|guid)$",
  { icase: true, match: false },
);
const LIFECYCLE_NAME_RE = pyRe(
  "^(is_|has_|can_|should_)" +
    "|^(deleted|active|status|state|enabled|disabled|published|archived)(_[^\\n]+)?$",
  { icase: true, match: true },
);
const FREE_TEXT_NAME_RE = pyRe(
  "^([^\\n]*_)?(notes?|comments?|description|remarks|memo|details?|free_text|narrative)(_[^\\n]*)?$",
  { icase: true, match: true },
);
const HASH_NAME_RE = pyRe(
  "hash|digest|checksum|signature|dedup_token|fingerprint|^(md5|sha1|sha256)$",
  { icase: true, match: false },
);
const HEX_VALUE_RE = pyRe("^[0-9a-fA-F]{16,128}$", { icase: false, match: true });
const BASE64_VALUE_RE = pyRe("^[A-Za-z0-9+/]{16,}={0,2}$", { icase: false, match: true });

const GENERIC_STRING_SENTINELS = new Set([
  "unknown", "n/a", "na", "none", "null", "tbd",
  "test", "test_data", "placeholder", "fixme",
  "not provided", "not available", "no data",
  "?", "??", "-", "--", "",
]);
const PHONE_SENTINELS = new Set([
  "0000000000", "1111111111", "9999999999", "1234567890",
  "5555555555", "0000000", "1234567", "555-555-5555",
  "(000) 000-0000", "(555) 555-5555",
]);
const EMAIL_SENTINEL_SUBSTRINGS = [
  "noreply@", "noemail@", "no-reply@", "donotreply@", "do-not-reply@",
  "null@", "none@", "n/a@",
  "test@", "fake@", "@test.com",
];
const ZIP_SENTINELS = new Set(["00000", "99999", "12345", "00000-0000", "99999-9999"]);
const SENTINEL_THRESHOLD = 0.1;
const PHONE_SEPARATORS = new RegExp(`${PY_SPACE.source}|[-().+]`, "gu");

// ---------------------------------------------------------------------------
// Detectors (first hit wins, in `_DETECTORS` order)
// ---------------------------------------------------------------------------

type Detector = (name: string, c: ExclusionColumnJson) => ExcludedColumnJson | null;

const out = (
  column: string,
  detector: string,
  reason: string,
  evidence: Record<string, unknown>,
): ExcludedColumnJson => ({ column, detector, reason, evidence });

const auditColumn: Detector = (name, c) => {
  if (!AUDIT_NAME_RE.test(name)) return null;
  const dt = c.dtype.toLowerCase();
  const temporal = dt.includes("datetime") || dt.includes("date") || dt.includes("time");
  if (!temporal && c.cardinality_ratio < 0.5) return null;
  return out(name, "audit_column", "audit timestamp column (high cardinality, no identity signal)", {
    dtype: c.dtype,
    cardinality_ratio: pyRound(c.cardinality_ratio, 3),
  });
};

const systemHash: Detector = (name, c) => {
  if (!HASH_NAME_RE.test(name) || c.cardinality_ratio < 0.99 || c.sample.length === 0) return null;
  const checks = c.sample.slice(0, 20);
  const hex = checks.filter((v) => HEX_VALUE_RE.test(v)).length;
  const b64 = checks.filter((v) => BASE64_VALUE_RE.test(v)).length;
  if (hex / checks.length < 0.75 && b64 / checks.length < 0.75) return null;
  return out(name, "system_hash", "system-generated hash/digest (unique but encodes no identity)", {
    cardinality_ratio: pyRound(c.cardinality_ratio, 3),
    value_shape: hex >= b64 ? "hex" : "base64",
  });
};

const softDeleteFlag: Detector = (name, c) => {
  if (!LIFECYCLE_NAME_RE.test(name) || c.distinct_count > 10 || c.cardinality_ratio >= 0.1) {
    return null;
  }
  const distinct: string[] = [];
  for (const v of c.sample) {
    if (distinct.length === 5) break;
    if (!distinct.includes(v)) distinct.push(v);
  }
  return out(name, "soft_delete_flag", "lifecycle/flag column (low cardinality, no identity signal)", {
    distinct_count: c.distinct_count,
    distinct_sample: distinct,
    cardinality_ratio: pyRound(c.cardinality_ratio, 4),
  });
};

const freeTextNotes: Detector = (name, c) => {
  if (!FREE_TEXT_NAME_RE.test(name)) return null;
  if (c.mean_string_length === null || c.mean_string_length <= 50) return null;
  return out(
    name,
    "free_text_notes",
    "free-text notes column (high mean length, routes to fuzzy text scoring with no precision signal)",
    { mean_length: pyRound(c.mean_string_length, 1) },
  );
};

const foreignSystemId: Detector = (name, c) => {
  const m = FOREIGN_ID_NAME_RE.exec(name);
  if (m === null || c.cardinality_ratio < 0.95) return null;
  return out(
    name,
    "foreign_system_id",
    "foreign-system ID (high cardinality, per-source -- cross-source dedupe treats as distinct)",
    { cardinality_ratio: pyRound(c.cardinality_ratio, 3), name_match: m[0] },
  );
};

const sentinelValues: Detector = (name, c) => {
  if (c.sample.length === 0) return null;
  if (c.mean_string_length === null && !c.dtype.includes("Utf")) return null;
  const hits = new Map<string, number>(); // insertion order = Python dict order
  let total = 0;
  for (const v of c.sample) {
    const sv = pyStrip(v);
    if (sv === "") continue;
    total++;
    const lower = sv.toLowerCase();
    const digits = sv.replace(PHONE_SEPARATORS, "");
    const hit =
      GENERIC_STRING_SENTINELS.has(lower) ||
      (digits !== "" && PHONE_SENTINELS.has(digits)) ||
      PHONE_SENTINELS.has(sv) ||
      (lower.includes("@") && EMAIL_SENTINEL_SUBSTRINGS.some((p) => lower.includes(p))) ||
      ZIP_SENTINELS.has(sv);
    if (hit) hits.set(sv, (hits.get(sv) ?? 0) + 1);
  }
  if (total === 0) return null;
  let count = 0;
  for (const n of hits.values()) count += n;
  const rate = count / total;
  if (rate < SENTINEL_THRESHOLD) return null;
  const top = [...hits.entries()].sort((a, b) => b[1] - a[1]).slice(0, 5);
  return out(
    name,
    "sentinel_values",
    `sentinel/placeholder values in ${Math.trunc(rate * 100)}% of records -- matching collapses ` +
      "these into spurious mega-clusters",
    { sentinel_rate: pyRound(rate, 3), top_sentinels: top, sample_size: total },
  );
};

const DETECTORS: readonly Detector[] = [
  auditColumn,
  systemHash,
  softDeleteFlag,
  freeTextNotes,
  foreignSystemId,
  sentinelValues,
];

// ---------------------------------------------------------------------------
// decide_exclusions (pure-TS port of the core)
// ---------------------------------------------------------------------------

/** Pure-TS `decide_exclusions`: the lean-core fallback, pinned to the core. */
export function decideExclusionsPure(input: ExclusionsInputJson): ExclusionsOutputJson {
  const skip = new Set(input.skip);
  const inc = new Set(input.force_include);
  const exc = new Set(input.force_exclude);
  const measure = input.columns.filter(
    (c) => !skip.has(c) && !inc.has(c) && !exc.has(c) && !Object.prototype.hasOwnProperty.call(input.measured, c),
  );
  if (measure.length > 0) return { kind: "need", measure };
  const excluded: ExcludedColumnJson[] = [];
  for (const col of input.columns) {
    if (skip.has(col) || inc.has(col)) continue;
    if (exc.has(col)) {
      excluded.push(
        out(
          col,
          "user_force_exclude",
          "caller-supplied force-exclude (config.quality.autoconfig_force_exclude)",
          {},
        ),
      );
      continue;
    }
    const c = input.measured[col]!;
    for (const d of DETECTORS) {
      const hit = d(col, c);
      if (hit !== null) {
        excluded.push(hit);
        break;
      }
    }
  }
  return { kind: "decided", excluded };
}

let _coreCalls = 0;

/** Calls that reached the shared core (wasm) in this process. Test-only probe. */
export function exclusionsCoreCallCount(): number {
  return _coreCalls;
}

/** One `decide_exclusions` call: the wasm core when registered, else the pure port. */
export function decideExclusions(input: ExclusionsInputJson): ExclusionsOutputJson {
  const backend = getAutoconfigWasmBackend();
  if (backend?.decideExclusionsJson !== undefined) {
    _coreCalls++;
    return JSON.parse(backend.decideExclusionsJson(JSON.stringify(input))) as ExclusionsOutputJson;
  }
  return decideExclusionsPure(input);
}

// ---------------------------------------------------------------------------
// Host measurement over rows
// ---------------------------------------------------------------------------

/** Python `repr(float)`: shortest round-trip digits, `1e-05` / `1e+16` outside [1e-4, 1e16). */
function pyFloatStr(x: number): string {
  if (Number.isNaN(x)) return "nan";
  if (!Number.isFinite(x)) return x > 0 ? "inf" : "-inf";
  if (x === 0) return Object.is(x, -0) ? "-0.0" : "0.0";
  const ax = Math.abs(x);
  if (ax >= 1e-4 && ax < 1e16) {
    const s = String(x);
    return Number.isInteger(x) ? `${s}.0` : s;
  }
  const [mant, exp] = x.toExponential().split("e") as [string, string];
  const sign = exp.startsWith("-") ? "-" : "+";
  const digits = exp.replace(/^[+-]/, "").padStart(2, "0");
  return `${mant}e${sign}${digits}`;
}

/** Python `str(v)` for a row value. */
function pyStr(v: unknown): string {
  if (typeof v === "string") return v;
  if (typeof v === "boolean") return v ? "True" : "False";
  if (typeof v === "number") return Number.isInteger(v) && Math.abs(v) < 2 ** 53 ? String(v) : pyFloatStr(v);
  if (typeof v === "bigint") return v.toString();
  if (v instanceof Date) return v.toISOString().replace("T", " ").replace(/Z$/, "");
  return String(v);
}

/** The polars dtype name a column of these values would get. */
function dtypeOf(values: readonly unknown[]): string {
  if (values.length === 0) return "String";
  if (values.every((v) => typeof v === "boolean")) return "Boolean";
  if (values.every((v) => typeof v === "number" || typeof v === "bigint")) {
    return values.every((v) => typeof v === "bigint" || Number.isInteger(v)) ? "Int64" : "Float64";
  }
  if (values.every((v) => v instanceof Date)) return "Datetime(time_unit='us', time_zone=None)";
  return "String";
}

const isNull = (v: unknown): boolean => v === null || v === undefined;

/** Length in code points (polars `str.len_chars`) without allocating. */
function codePoints(s: string): number {
  let n = s.length;
  for (let i = 1; i < s.length; i++) {
    const c = s.charCodeAt(i);
    if (c >= 0xdc00 && c <= 0xdfff) {
      const p = s.charCodeAt(i - 1);
      if (p >= 0xd800 && p <= 0xdbff) n--;
    }
  }
  return n;
}

/** One column's detector profile and head sample, as Python measures it. */
export function measureColumn(
  rows: readonly Row[],
  col: string,
  sampleSize = 1000,
): ExclusionColumnJson {
  const nonNull: unknown[] = [];
  for (const r of rows) {
    const v = r[col];
    if (!isNull(v)) nonNull.push(v);
  }
  const total = rows.length;
  const nulls = total - nonNull.length;
  const dtype = dtypeOf(nonNull);
  const text = dtype === "String";
  const keys = new Set<string>();
  let lenSum = 0;
  for (const v of nonNull) {
    if (text) {
      const s = typeof v === "string" ? v : pyStr(v);
      keys.add(s);
      lenSum += codePoints(s);
    } else {
      keys.add(`${typeof v}:${pyStr(v)}`);
    }
  }
  const distinct = keys.size + (nulls > 0 ? 1 : 0); // polars n_unique counts null
  return {
    cardinality_ratio: nonNull.length > 0 ? distinct / nonNull.length : 0,
    null_rate: total > 0 ? nulls / total : 0,
    distinct_count: distinct,
    dtype,
    mean_string_length: text && nonNull.length > 0 ? lenSum / nonNull.length : null,
    sample: nonNull.slice(0, sampleSize).map(pyStr),
  };
}

/** Every column of `rows`, in first-seen order. */
function columnsOf(rows: readonly Row[]): string[] {
  const seen = new Set<string>();
  for (const r of rows) for (const k of Object.keys(r)) seen.add(k);
  return [...seen];
}

export interface ExclusionOptions {
  readonly forceExclude?: readonly string[];
  readonly forceInclude?: readonly string[];
  readonly sampleSize?: number;
}

/**
 * Run `decide_exclusions` to a decision over `rows`. Internal `__x__`
 * bookkeeping columns are never scanned, as in Python's `auto_configure_df`.
 */
export function resolveExclusions(
  rows: readonly Row[],
  options: ExclusionOptions = {},
): ExcludedColumnJson[] {
  const columns = columnsOf(rows);
  const input: ExclusionsInputJson = {
    columns,
    skip: columns.filter(
      (c) => c === "__row_id__" || c === "__source__" || (c.startsWith("__") && c.endsWith("__")),
    ),
    force_exclude: [...new Set(options.forceExclude ?? [])],
    force_include: [...new Set(options.forceInclude ?? [])],
    measured: {},
  };
  for (let round = 0; round < 3; round++) {
    const res = decideExclusions(input);
    if (res.kind === "decided") return res.excluded;
    for (const col of res.measure) input.measured[col] = measureColumn(rows, col, options.sampleSize);
  }
  throw new Error("autoconfig decide_exclusions did not settle");
}

/**
 * The exclusion step `auto_configure_df` runs before its controller: decide,
 * then drop the excluded columns from the rows the controller sees. The
 * caller's rows are not modified (the golden records keep every column).
 */
export function applyAutoconfigExclusions(
  rows: readonly Row[],
  options: ExclusionOptions = {},
): { rows: readonly Row[]; exclusions: ExcludedColumnJson[] } {
  const exclusions = resolveExclusions(rows, options);
  if (exclusions.length === 0) return { rows, exclusions };
  const drop = new Set(exclusions.map((e) => e.column));
  const kept = rows.map((r) => {
    const o: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(r)) if (!drop.has(k)) o[k] = v;
    return o as Row;
  });
  return { rows: kept, exclusions };
}
