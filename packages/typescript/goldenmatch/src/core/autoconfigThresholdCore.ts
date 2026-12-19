/**
 * autoconfigThresholdCore.ts — the weighted-matchkey threshold (migration M9).
 * Edge-safe: no `node:` imports.
 *
 * The threshold of a weighted matchkey is owned by `autoconfig-core`
 * (`src/weighted_threshold.rs`, `decide_threshold`), in the three steps Python
 * takes at three points of the build:
 *
 * - `ladder`: 0.95 when every scorer is `exact`, 0.70 with an embedding
 *   scorer, 0.85 for a single field, else 0.80.
 * - `nudge`: per weighted matchkey, from its fuzzy fields' profiles: a mean
 *   null rate above 0.15 lowers it by 0.05 (floor 0.50), otherwise a mean
 *   length under 5 raises it by 0.05 (cap 0.95).
 * - `finalize`: a field every blocking pass keys on under equality-preserving
 *   transforms agrees on every candidate pair, so it is dropped and the
 *   threshold rescaled over the surviving weight (clamped to [0.05, 0.99],
 *   rounded to 4 places); then a field whose column is constant in the full
 *   data is dropped, threshold unchanged.
 *
 * With the wasm backend registered (`enableAutoconfigWasm()`) the decision
 * runs in the core; otherwise the pure-TS port below runs. The port is a
 * transcription of the Rust (AC-3), not of the Python, and both are pinned to
 * the pure-Python reference by the core's golden vectors
 * (`tests/parity/autoconfig-threshold-core.parity.test.ts`).
 *
 * Floating point is CPython's, bit for bit: `pySum` is CPython's compensated
 * `sum()` and `pyRound4` is `round(x, 4)` (ties to even; `toFixed` rounds ties
 * up).
 */
import type { Row } from "./types.js";
import { getAutoconfigWasmBackend } from "./autoconfigWasmBackend.js";

// ---------------------------------------------------------------------------
// Wire shapes (snake_case, the core's)
// ---------------------------------------------------------------------------

export interface ThresholdFieldJson {
  field: string | null;
  scorer: string | null;
  weight: number | null;
}
export interface ThresholdMatchkeyJson {
  name: string;
  type: string | null;
  threshold: number | null;
  fields: ThresholdFieldJson[];
}
export interface ThresholdProfileJson {
  name: string;
  null_rate?: number;
  avg_len?: number;
  full_n_distinct?: number | null;
}
export interface ThresholdBlockingKeyJson {
  fields: string[];
  transforms?: string[] | null;
}
export interface ThresholdBlockingJson {
  keys?: ThresholdBlockingKeyJson[] | null;
  passes?: ThresholdBlockingKeyJson[] | null;
}
export interface ThresholdInput {
  step: "ladder" | "nudge" | "finalize";
  scorers?: (string | null)[];
  matchkeys?: ThresholdMatchkeyJson[];
  profiles?: ThresholdProfileJson[];
  blocking?: ThresholdBlockingJson | null;
}
export interface FinalMatchkeyJson {
  threshold: number | null;
  keep: number[];
  blocking_dropped: string[];
  blocking_share_pct: number | null;
  constant_dropped: string[];
}
export type ThresholdOutput =
  | { step: "ladder"; threshold: number }
  | { step: "nudge"; matchkeys: { threshold: number | null }[] }
  | { step: "finalize"; matchkeys: FinalMatchkeyJson[] };

/** Kernel calls made in this process (the parity test asserts they move). */
export const thresholdCoreCalls = { decideThreshold: 0 };

export function resetThresholdCoreCalls(): void {
  thresholdCoreCalls.decideThreshold = 0;
}

// ---------------------------------------------------------------------------
// CPython float semantics
// ---------------------------------------------------------------------------

/** CPython's `sum()` over floats (3.12+): Neumaier compensated summation. */
export function pySum(xs: Iterable<number>): number {
  let f = 0;
  let c = 0;
  for (const x of xs) {
    const t = f + x;
    if (Math.abs(f) >= Math.abs(x)) c += f - t + x;
    else c += x - t + f;
    f = t;
  }
  return c !== 0 && Number.isFinite(c) ? f + c : f;
}

/**
 * CPython's `round(x, 4)` for x >= 0: correctly rounded, ties to even. A tie
 * needs `x * 10^4` to end in exactly .5, which for a double means `x` is an
 * odd multiple of 1/32; `toFixed` is exact but breaks such ties upward.
 */
export function pyRound4(x: number): number {
  if (!Number.isFinite(x)) return x;
  const s32 = x * 32; // exact: a power-of-two scale
  if (Number.isInteger(s32) && Math.abs(s32 % 2) === 1) {
    const kept = x.toFixed(5).slice(0, -1); // exact: x has 5 decimals
    const last = Number(kept[kept.length - 1]);
    if (last % 2 === 0) return Number(kept);
  }
  return Number(x.toFixed(4));
}

// ---------------------------------------------------------------------------
// The three steps (transcribed from weighted_threshold.rs)
// ---------------------------------------------------------------------------

const EXACT_SCORERS = new Set(["exact"]);
const EMBEDDING_SCORERS = new Set(["embedding", "record_embedding"]);
const EQUALITY_PRESERVING = new Set(["lowercase", "uppercase", "lower", "upper", "strip", "trim"]);

export function adaptiveThresholdPure(scorers: readonly (string | null)[]): number {
  const set = new Set(scorers.filter((s): s is string => typeof s === "string" && s !== ""));
  if ([...set].every((s) => EXACT_SCORERS.has(s))) return 0.95;
  if ([...set].some((s) => EMBEDDING_SCORERS.has(s))) return 0.7;
  if (scorers.length === 1) return 0.85;
  return 0.8;
}

function nudgeOne(mk: ThresholdMatchkeyJson, profiles: readonly ThresholdProfileJson[]): number | null {
  const t = mk.threshold;
  if (t === null) return null;
  if (mk.type !== "weighted") return t;
  const names = new Set(
    mk.fields.map((f) => f.field).filter((s): s is string => typeof s === "string" && s !== ""),
  );
  const fuzzy = profiles.filter((p) => names.has(p.name));
  if (fuzzy.length === 0) return t;
  const avgNull = pySum(fuzzy.map((p) => p.null_rate ?? 0)) / fuzzy.length;
  const avgLen = pySum(fuzzy.map((p) => p.avg_len ?? 0)) / fuzzy.length;
  if (avgNull > 0.15) return Math.max(t - 0.05, 0.5);
  if (avgLen < 5) return Math.min(t + 0.05, 0.95);
  return t;
}

function alwaysAgreeingFields(b: ThresholdBlockingJson | null | undefined): Set<string> {
  if (!b) return new Set();
  const passes = b.passes ?? [];
  const keys = passes.length > 0 ? passes : (b.keys ?? []);
  if (keys.length === 0) return new Set();
  const groups: Set<string>[] = [];
  for (const k of keys) {
    if (!(k.transforms ?? []).every((t) => EQUALITY_PRESERVING.has(t))) return new Set();
    groups.push(new Set(k.fields));
  }
  const [first, ...rest] = groups;
  return new Set([...first!].filter((f) => rest.every((g) => g.has(f))));
}

function finalizeOne(
  mk: ThresholdMatchkeyJson,
  dead: Set<string>,
  constant: Set<string>,
): FinalMatchkeyJson {
  const out: FinalMatchkeyJson = {
    threshold: mk.threshold,
    keep: mk.fields.map((_, i) => i),
    blocking_dropped: [],
    blocking_share_pct: null,
    constant_dropped: [],
  };
  if (mk.type !== "weighted") return out;
  const inSet = (i: number, s: Set<string>) => {
    const f = mk.fields[i]!.field;
    return f !== null && s.has(f);
  };
  if (dead.size > 0) {
    const keep = out.keep.filter((i) => !inSet(i, dead));
    if (keep.length > 0 && keep.length !== out.keep.length) {
      const w = (i: number) => mk.fields[i]!.weight ?? 0;
      const total = pySum(out.keep.map(w));
      const kept = pySum(keep.map(w));
      if (total > 0 && kept > 0 && out.threshold !== null) {
        const rescaled = (out.threshold * total - (total - kept)) / kept;
        out.threshold = pyRound4(Math.min(Math.max(rescaled, 0.05), 0.99));
      }
      out.blocking_dropped = out.keep.filter((i) => inSet(i, dead)).map((i) => mk.fields[i]!.field ?? "");
      out.blocking_share_pct = total !== 0 ? (100 * (total - kept)) / total : 0;
      out.keep = keep;
    }
  }
  if (constant.size > 0) {
    const keep = out.keep.filter((i) => !inSet(i, constant));
    if (keep.length > 0 && keep.length !== out.keep.length) {
      out.constant_dropped = out.keep
        .filter((i) => inSet(i, constant))
        .map((i) => mk.fields[i]!.field ?? "");
      out.keep = keep;
    }
  }
  return out;
}

/** The pure-TS port of `decide_threshold`. */
export function decideThresholdPure(input: ThresholdInput): ThresholdOutput {
  const matchkeys = input.matchkeys ?? [];
  const profiles = input.profiles ?? [];
  switch (input.step) {
    case "ladder":
      return { step: "ladder", threshold: adaptiveThresholdPure(input.scorers ?? []) };
    case "nudge":
      return {
        step: "nudge",
        matchkeys: matchkeys.map((mk) => ({ threshold: nudgeOne(mk, profiles) })),
      };
    case "finalize": {
      const dead = alwaysAgreeingFields(input.blocking);
      const constant = new Set(
        profiles
          .filter((p) => p.full_n_distinct !== null && p.full_n_distinct !== undefined && p.full_n_distinct <= 1)
          .map((p) => p.name),
      );
      return { step: "finalize", matchkeys: matchkeys.map((mk) => finalizeOne(mk, dead, constant)) };
    }
  }
}

function allFinite(input: ThresholdInput): boolean {
  const nums: (number | null | undefined)[] = [];
  for (const mk of input.matchkeys ?? []) {
    nums.push(mk.threshold);
    for (const f of mk.fields) nums.push(f.weight);
  }
  for (const p of input.profiles ?? []) nums.push(p.null_rate, p.avg_len, p.full_n_distinct);
  return nums.every((n) => n === null || n === undefined || Number.isFinite(n));
}

/** `decide_threshold`: the wasm core when registered, else the pure-TS port. */
export function decideThreshold(input: ThresholdInput): ThresholdOutput {
  const backend = getAutoconfigWasmBackend();
  if (backend?.decideThresholdJson && allFinite(input)) {
    thresholdCoreCalls.decideThreshold += 1;
    return JSON.parse(backend.decideThresholdJson(JSON.stringify(input))) as ThresholdOutput;
  }
  return decideThresholdPure(input);
}

// ---------------------------------------------------------------------------
// Host measurement
// ---------------------------------------------------------------------------

/**
 * `full_n_distinct` for the columns that look constant: the distinct count over
 * all rows with nulls as one value (Polars `n_unique`, what the Python profiler
 * measures). Measured only when the non-null distinct count is at most 1 (the
 * Python profiler's sample flag); `null` otherwise, which the core reads as
 * "cannot answer", never "constant".
 */
export function fullNDistinctIfConstant(rows: readonly Row[], column: string): number | null {
  if (rows.length === 0) return null;
  const seen = new Set<string>();
  let sawNull = false;
  for (const r of rows) {
    const v = (r as Record<string, unknown>)[column];
    if (v === null || v === undefined) sawNull = true;
    else {
      seen.add(String(v));
      if (seen.size > 1) return null;
    }
  }
  return seen.size + (sawNull ? 1 : 0);
}
