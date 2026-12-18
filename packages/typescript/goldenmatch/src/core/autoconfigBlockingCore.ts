/**
 * autoconfigBlockingCore.ts — the auto-config blocking builder
 * (`decide_blocking`) and its promotions (`decide_blocking_promotion`).
 * Edge-safe: no `node:` imports.
 *
 * Migration M7 of `docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md`:
 * which blocking keys auto-config picks is owned by `autoconfig-core`
 * (`src/blocking.rs`). With the wasm backend registered (the batteries default
 * since AC-1), `decideBlocking` calls the core; otherwise it runs
 * `decideBlockingPure`, a direct port of the Rust (AC-3) pinned to it by the
 * golden vectors Python emits (`tests/parity/autoconfig-blocking-core.parity.test.ts`).
 *
 * The protocol is "core asks, host measures", over several rounds: each call
 * returns `need` (the measurements the next step reads) until it can return
 * `decided`. `resolveBlocking` is the TS host: it answers each request over the
 * rows exactly as Python's `_Measurer` answers it over a polars frame (null
 * rates, null-inclusive group-bys, valid-key group-bys, source overlap, union
 * coverage, joint cardinality, the bibliographic test). TS has no in-process
 * text embedder and no LLM key suggester, so it answers `embedder` false and
 * never sets `llm`.
 *
 * Wire shape is the core's snake_case JSON, so the pure port, the wasm call and
 * the Python reference all speak one format.
 */
import { getAutoconfigWasmBackend } from "./autoconfigWasmBackend.js";
import { pyFixed } from "./autoconfigFieldsCore.js";
import {
  assembleStrongIdUnion,
  finalizeStrongIdUnion,
  type UnionColumn,
  type UnionPass,
} from "./blockingUnion.js";
import { classifyByName } from "./classifyByName.js";
import { detectDomain } from "./domain.js";
import type { BlockingConfig, BlockingKeyConfig, Row } from "./types.js";
import { makeBlockingConfig } from "./types.js";

// ---------------------------------------------------------------------------
// Wire types
// ---------------------------------------------------------------------------

export interface BlockingColumnJson {
  name: string;
  col_type: string;
  cardinality_ratio: number;
  full_cardinality_ratio: number | null;
  avg_len: number;
}

export interface BlockingKnobsJson {
  blocking_max_ratio: number;
  blocking_min_ratio: number;
  pairs_per_row_budget: number;
  cardinality_scaler_observed: boolean;
  cost_aware: boolean;
}

export const DEFAULT_BLOCKING_KNOBS: BlockingKnobsJson = {
  blocking_max_ratio: 0.5,
  blocking_min_ratio: 0.001,
  pairs_per_row_budget: 50,
  cardinality_scaler_observed: false,
  cost_aware: false,
};

export interface BlockingInputJson {
  columns: BlockingColumnJson[];
  sample_n: number;
  n_rows_full: number | null;
  native_scoring: boolean;
  llm: boolean;
  knobs: BlockingKnobsJson;
  measured: Record<string, unknown>;
}

export interface MeasureRequestJson {
  key: string;
  kind: string;
  fields: string[];
  passes?: string[][];
}

export interface BlockingLogJson {
  level: string;
  msg: string;
}

export type BlockingOutputJson =
  | { kind: "need"; measure: MeasureRequestJson[] }
  | {
      kind: "decided";
      config: Record<string, unknown> | null;
      from_llm: boolean;
      logs: BlockingLogJson[];
    };

export interface PromotionInputJson {
  strategy: string;
  has_keys: boolean;
  passes: { fields: string[] }[];
  max_block_size: number;
  n_rows: number;
  total_rows: number;
  native_scoring: boolean;
  col_types: Record<string, string>;
}

export interface PromotionOutputJson {
  adaptive: boolean;
  learned: {
    learned_sample_size: number;
    learned_min_recall: number;
    max_block_size: number;
  } | null;
  kept: string | null;
}

// ---------------------------------------------------------------------------
// Routing
// ---------------------------------------------------------------------------

let _coreCalls = 0;

/** How many times the shared core (wasm) has been called, for the parity tests. */
export function blockingCoreCallCount(): number {
  return _coreCalls;
}

/** One `decide_blocking` call: the wasm core when registered, else the port. */
export function decideBlocking(input: BlockingInputJson): BlockingOutputJson {
  const backend = getAutoconfigWasmBackend();
  if (backend?.decideBlockingJson) {
    _coreCalls += 1;
    return JSON.parse(backend.decideBlockingJson(JSON.stringify(input))) as BlockingOutputJson;
  }
  return decideBlockingPure(input);
}

/** One `decide_blocking_promotion` call: the wasm core when registered, else the port. */
export function decideBlockingPromotion(input: PromotionInputJson): PromotionOutputJson {
  const backend = getAutoconfigWasmBackend();
  if (backend?.decideBlockingPromotionJson) {
    _coreCalls += 1;
    return JSON.parse(
      backend.decideBlockingPromotionJson(JSON.stringify(input)),
    ) as PromotionOutputJson;
  }
  return decideBlockingPromotionPure(input);
}

// ---------------------------------------------------------------------------
// Python formatting (port of `refit/pyfmt.rs`)
// ---------------------------------------------------------------------------

/** `str_repr`: Python `repr(str)`. */
export function pyStrRepr(s: string): string {
  const quote = s.includes("'") && !s.includes('"') ? '"' : "'";
  let out = quote;
  for (const ch of s) {
    const cp = ch.codePointAt(0)!;
    if (ch === "\\") out += "\\\\";
    else if (ch === "\n") out += "\\n";
    else if (ch === "\r") out += "\\r";
    else if (ch === "\t") out += "\\t";
    else if (ch === quote) out += `\\${ch}`;
    else if (cp < 0x20 || cp === 0x7f) out += `\\x${cp.toString(16).padStart(2, "0")}`;
    else out += ch;
  }
  return out + quote;
}

/** `str_list_repr`: Python `repr(list_of_str)`. */
export function pyStrListRepr(items: readonly string[]): string {
  return `[${items.map(pyStrRepr).join(", ")}]`;
}

// ---------------------------------------------------------------------------
// Constants (`autoconfig.py`)
// ---------------------------------------------------------------------------

const MAX_NULL_RATE = 0.2;
const COMPONENT_NULL_CEILING = 0.6;
const EXACT_TYPES = new Set(["email", "phone", "zip", "identifier", "year", "exact_derived"]);
const HIGH_CARD_TYPES = new Set(["identifier", "zip", "email", "phone", "exact_derived"]);
const SHORT_FREE_TEXT_MAX_LEN = 120.0;
const COMPOSITE_TARGET_AVG_BLOCK = 20;

/** `_BLOCKING_DOMAIN_CAP`. */
function domainCap(colType: string): number | null {
  switch (colType) {
    case "zip":
      return 100_000;
    case "year":
      return 300;
    case "month":
      return 12;
    case "boolean":
      return 2;
    default:
      return null;
  }
}

/** Euclidean division of integers (`i64::div_euclid`). */
function divEuclid(a: number, b: number): number {
  const q = Math.trunc(a / b);
  return a - q * b < 0 ? (b > 0 ? q - 1 : q + 1) : q;
}

/** `f64 as i64`: truncation toward zero (saturating; NaN is 0). */
function asI64(x: number): number {
  if (Number.isNaN(x)) return 0;
  return Math.trunc(x);
}

/** `f64::round_ties_even`. */
function roundTiesEven(x: number): number {
  const r = Math.round(x);
  return Math.abs(x % 1) === 0.5 && r % 2 !== 0 ? r - 1 : r;
}

/** `_compute_max_safe_block`. */
export function computeMaxSafeBlock(height: number, nativeScoring: boolean): number {
  const ceiling = nativeScoring ? 50_000 : 10_000;
  return Math.max(1000, Math.min(ceiling, divEuclid(height, 40)));
}

/** `scale_cardinality_ratio_to_full_population`. */
function scaleRatio(sampleDistinct: number, sampleN: number, fullN: number, observed: boolean): number {
  if (sampleN <= 0 || fullN <= 0) return 0.0;
  if (observed || sampleN >= fullN) return Math.min(sampleDistinct / sampleN, 1.0);
  const scaled = sampleDistinct * Math.sqrt(fullN / sampleN);
  return Math.min(scaled / fullN, 1.0);
}

/** `project_max_block_size`. */
function projectMaxBlock(sampleMax: number, sampleN: number, fullN: number): number {
  if (sampleN <= 0 || sampleMax <= 0) return Math.max(sampleMax, 0);
  if (fullN <= sampleN) return sampleMax;
  const projected = asI64(roundTiesEven(sampleMax * (fullN / sampleN)));
  return Math.min(projected, fullN);
}

/** `_project_pairs_per_row`. */
function pairsPerRow(projBlock: number): number {
  return Math.max(0, divEuclid(projBlock - 1, 2));
}

/** `_is_perfect_surrogate`. */
function isPerfectSurrogate(c: BlockingColumnJson): boolean {
  return c.full_cardinality_ratio !== null && c.full_cardinality_ratio !== undefined
    ? c.full_cardinality_ratio >= 1.0
    : c.cardinality_ratio >= 1.0;
}

const keyOf = (kind: string, fields: readonly string[]): string => `${kind}:${fields.join("\x1f")}`;

interface Key {
  fields: string[];
  transforms: string[];
}

const key = (fields: string[], transforms: readonly string[]): Key => ({
  fields,
  transforms: [...transforms],
});

const keyJson = (k: Key): Record<string, unknown> => ({ fields: k.fields, transforms: k.transforms });
const keysJson = (ks: readonly Key[]): Record<string, unknown>[] => ks.map(keyJson);
const keyRepr = (k: Key): string => `(${pyStrListRepr(k.fields)}, ${pyStrListRepr(k.transforms)})`;

function multiPass(primary: Key, passes: readonly Key[], maxSafeBlock: number): Record<string, unknown> {
  return {
    keys: keysJson([primary]),
    strategy: "multi_pass",
    passes: keysJson(passes),
    max_block_size: maxSafeBlock,
    skip_oversized: true,
  };
}

function degenerate(maxSafeBlock: number): Record<string, unknown> {
  return { keys: [], auto_suggest: true, max_block_size: maxSafeBlock, skip_oversized: true };
}

// ---------------------------------------------------------------------------
// The measurement ledger
// ---------------------------------------------------------------------------

/** A group-by answer: `null` when the group-by failed. */
type Group = { max: number | null; distinct: number } | null;

const asNum = (v: unknown): number => (typeof v === "number" ? v : 0);
const asInt = (v: unknown): number | null =>
  typeof v === "number" && Number.isInteger(v) ? v : null;

/** Thrown when a step reads a measurement the host has not answered yet. */
class Need extends Error {}

class Ledger {
  readonly pending: MeasureRequestJson[] = [];
  constructor(private readonly measured: Record<string, unknown>) {}

  private ask(k: string, kind: string, fields: string[], passes: string[][]): void {
    if (this.pending.some((r) => r.key === k)) return;
    const req: MeasureRequestJson = { key: k, kind, fields };
    if (passes.length > 0) req.passes = passes;
    this.pending.push(req);
  }

  private has(k: string): boolean {
    return Object.prototype.hasOwnProperty.call(this.measured, k);
  }

  raw(kind: string, fields: readonly string[]): { v: unknown } | undefined {
    const k = keyOf(kind, fields);
    if (this.has(k)) return { v: this.measured[k] };
    this.ask(k, kind, [...fields], []);
    return undefined;
  }

  f64(kind: string, col: string): number | undefined {
    const r = this.raw(kind, [col]);
    return r === undefined ? undefined : asNum(r.v);
  }

  nullRate(col: string): number | undefined {
    return this.f64("null_rate", col);
  }

  overlap(col: string): number | undefined {
    return this.f64("overlap", col);
  }

  nonnullRatio(col: string): number | undefined {
    return this.f64("nonnull_ratio", col);
  }

  nUnique(col: string): number | undefined {
    const r = this.raw("n_unique", [col]);
    return r === undefined ? undefined : (asInt(r.v) ?? 0);
  }

  group(fields: readonly string[]): { g: Group } | undefined {
    const r = this.raw("group", fields);
    if (r === undefined) return undefined;
    if (r.v === null || r.v === undefined) return { g: null };
    const o = r.v as Record<string, unknown>;
    return { g: { max: asInt(o.max), distinct: asInt(o.distinct) ?? 0 } };
  }

  validGroup(field: string): [number, number, number] | undefined {
    const r = this.raw("valid_group", [field]);
    if (r === undefined) return undefined;
    const o = (r.v ?? {}) as Record<string, unknown>;
    return [asInt(o.rows) ?? 0, asInt(o.max) ?? 0, asInt(o.distinct) ?? 0];
  }

  joint(a: string, b: string): { j: number | null } | undefined {
    const r = this.raw("joint", [a, b]);
    return r === undefined ? undefined : { j: asInt(r.v) };
  }

  coverage(passes: readonly string[][]): number | undefined {
    const k = `coverage:${passes.map((p) => p.join("\x1f")).join("\x1e")}`;
    if (this.has(k)) return asNum(this.measured[k]);
    this.ask(k, "coverage", [], passes.map((p) => [...p]));
    return undefined;
  }

  flag(kind: string): boolean | undefined {
    if (this.has(kind)) return this.measured[kind] === true;
    this.ask(kind, kind, [], []);
    return undefined;
  }

  blocked(): boolean {
    return this.pending.length > 0;
  }
}

/** Unwrap a measurement in a sequential step (`m!`). */
function m<T>(v: T | undefined): T {
  if (v === undefined) throw new Need();
  return v;
}

// ---------------------------------------------------------------------------
// The builder (port of `Builder` in `blocking.rs`)
// ---------------------------------------------------------------------------

type Done = { config: Record<string, unknown> } | { llm: true };

class Builder {
  readonly led: Ledger;
  readonly logs: BlockingLogJson[] = [];
  private readonly colTypes = new Map<string, string>();
  readonly effFull: number;
  readonly sampleN: number;
  readonly maxSafeBlock: number;

  constructor(private readonly inp: BlockingInputJson) {
    this.led = new Ledger(inp.measured);
    for (const c of inp.columns) if (!this.colTypes.has(c.name)) this.colTypes.set(c.name, c.col_type);
    this.effFull = inp.n_rows_full ?? inp.sample_n;
    this.sampleN = Math.max(inp.sample_n, 1);
    this.maxSafeBlock = computeMaxSafeBlock(inp.sample_n, inp.native_scoring);
  }

  private settle(): void {
    if (this.led.blocked()) throw new Need();
  }

  private info(msg: string): void {
    this.logs.push({ level: "info", msg });
  }

  private warn(msg: string): void {
    this.logs.push({ level: "warning", msg });
  }

  private ctype(f: string): string {
    return this.colTypes.get(f) ?? "";
  }

  /** `_projected_ratio`. */
  private projectedRatio(c: BlockingColumnJson): number {
    if (this.effFull <= this.sampleN || domainCap(c.col_type) === null) return c.cardinality_ratio;
    const sampleDistinct = Math.max(asI64(c.cardinality_ratio * this.sampleN), 1);
    return scaleRatio(
      sampleDistinct,
      this.sampleN,
      this.effFull,
      this.inp.knobs.cardinality_scaler_observed,
    );
  }

  /** `_typed_projected_block`. */
  private typedProjected(fields: readonly string[], sb: number, sd: number): number {
    let domain = 1n;
    let allBounded = true;
    for (const f of fields) {
      const cap = domainCap(this.ctype(f));
      if (cap === null) {
        allBounded = false;
        break;
      }
      domain *= BigInt(cap);
    }
    if (allBounded && domain > 0n) {
      const full = BigInt(this.effFull);
      // ceil(full / domain) on integers, as `-((-full).div_euclid(domain))`.
      const neg = -full;
      let q = neg / domain;
      if (neg % domain !== 0n && neg < 0n) q -= 1n;
      return Math.max(sb, Number(-q));
    }
    const jointRatio = this.sampleN > 0 ? sd / this.sampleN : 1.0;
    if (jointRatio >= this.inp.knobs.blocking_max_ratio) return sb;
    return projectMaxBlock(sb, this.sampleN, this.effFull);
  }

  /** `_sample_block_and_distinct`. */
  private sampleBlock(fields: readonly string[]): [number, number] | undefined {
    const r = this.led.group(fields);
    if (r === undefined) return undefined;
    if (r.g === null) return [this.effFull, 1];
    return [r.g.max ?? 0, r.g.distinct];
  }

  private projectedBlock(fields: readonly string[]): number | undefined {
    const sbd = this.sampleBlock(fields);
    if (sbd === undefined) return undefined;
    return this.typedProjected(fields, sbd[0], sbd[1]);
  }

  private pairsGate(pb: number, sb: number): boolean {
    if (pb > this.maxSafeBlock) return false;
    if (pb > sb) return pairsPerRow(pb) <= this.inp.knobs.pairs_per_row_budget;
    return true;
  }

  /** `_is_scale_safe`. */
  private scaleSafe(fields: readonly string[]): boolean | undefined {
    const sbd = this.sampleBlock(fields);
    if (sbd === undefined) return undefined;
    const pb = this.typedProjected(fields, sbd[0], sbd[1]);
    return this.pairsGate(pb, sbd[0]);
  }

  /** `_id_pass_scale_safe_nonnull`. */
  private idPassSafe(field: string): boolean | undefined {
    const vg = this.led.validGroup(field);
    if (vg === undefined) return undefined;
    const [rows, sb, sd] = vg;
    if (rows === 0) return false;
    const pb = this.typedProjected([field], sb, sd);
    return this.pairsGate(pb, sb);
  }

  /** `_gate_passes` (#715). `null` primary when nothing is bounded. */
  private gatePasses(primary: Key, passes: readonly Key[]): [Key | null, Key[]] {
    const verdicts = passes.map((p) => this.scaleSafe(p.fields));
    const primaryOk0 = this.scaleSafe(primary.fields);
    this.settle();
    const primaryOk = primaryOk0 ?? false;
    const bounded: Key[] = [];
    const dropped: Key[] = [];
    passes.forEach((p, i) => (verdicts[i] ? bounded : dropped).push(p));
    if (dropped.length > 0) {
      this.info(
        `Dropping ${dropped.length} oversized blocking pass(es) by projected full-N block size ` +
          `(> ${this.maxSafeBlock}, full_n=${this.effFull}): [${dropped.map(keyRepr).join(", ")}]. See #715.`,
      );
    }
    if (primaryOk) return [primary, bounded];
    const first = bounded[0];
    if (first !== undefined) {
      this.info(
        `Primary blocking key ${pyStrListRepr(primary.fields)} projects oversized (> ${this.maxSafeBlock}); ` +
          `promoting first bounded pass ${pyStrListRepr(first.fields)} to primary. See #715.`,
      );
      return [first, bounded];
    }
    this.warn(
      `All name-fallback blocking keys/passes project oversized at full_n=${this.effFull} ` +
        `(> ${this.maxSafeBlock} max_safe_block); emitting empty (degenerate) blocking config so the ` +
        "controller refuses. See #715.",
    );
    return [null, []];
  }

  /** `_scale_safe_bounded_compound`. */
  private boundedCompound(candidates: readonly BlockingColumnJson[]): Key | null {
    const bounded = candidates.filter((c) => domainCap(c.col_type) !== null);
    if (bounded.length < 2) return null;
    // Stable sort, largest domain first.
    const sorted = bounded
      .map((c, i) => ({ c, i }))
      .sort((a, b) => domainCap(b.c.col_type)! - domainCap(a.c.col_type)! || a.i - b.i)
      .map((x) => x.c);
    const fields: string[] = [];
    for (const c of sorted) {
      fields.push(c.name);
      if (fields.length >= 2 && m(this.scaleSafe(fields))) {
        return key([...fields], ["lowercase", "strip"]);
      }
    }
    return null;
  }

  private static exactTransforms(c: BlockingColumnJson): string[] {
    return c.col_type === "email" || c.col_type === "exact_derived" ? ["lowercase", "strip"] : ["strip"];
  }

  /** The exact-key branch. */
  private exactBranch(
    exactCols: readonly BlockingColumnJson[],
    nameColsNonempty: boolean,
  ): Record<string, unknown> | null {
    const nu = exactCols.map((c) => this.led.nUnique(c.name));
    this.settle();
    // Sort by n_unique, descending and stable.
    const sorted = exactCols
      .map((c, i) => ({ c, n: nu[i] ?? 0, i }))
      .sort((a, b) => b.n - a.n || a.i - b.i)
      .filter((x) => !isPerfectSurrogate(x.c));
    const candidates = sorted.slice(0, 5);
    const candCols = candidates.map((x) => x.c);

    const verdicts = candidates.map((x) => this.scaleSafe([x.c.name]));
    this.settle();
    let safeExact = candidates.filter((_, i) => verdicts[i] ?? false);

    if (this.inp.knobs.cost_aware && safeExact.length > 0 && !m(this.led.flag("bibliographic"))) {
      const nonGrowing = safeExact.filter((x) => x.c.col_type !== "year" && x.c.col_type !== "date");
      if (nonGrowing.length > 0) {
        safeExact = nonGrowing;
      } else if (nameColsNonempty || this.boundedCompound(candCols) !== null) {
        safeExact = [];
      }
    }

    if (safeExact.length > 0) {
      // `max(..., key=n_unique)`: the first maximal.
      let bestE = safeExact[0]!;
      for (const e of safeExact.slice(1)) if (e.n > bestE.n) bestE = e;
      const best = bestE.c;
      const transforms = Builder.exactTransforms(best);
      if (m(this.led.flag("bibliographic"))) {
        const years = safeExact
          .map((x) => x.c)
          .filter((c) => c.name !== best.name && (c.col_type === "year" || c.col_type === "date"));
        if (years.length > 0) {
          const blocks = years.map((y) => this.sampleBlock([best.name, y.name]));
          const bestSingle = this.sampleBlock([best.name]);
          this.settle();
          let ri = 0;
          blocks.forEach((b, i) => {
            if (b![0] < blocks[ri]![0]) ri = i;
          });
          const refine = years[ri]!;
          const compoundBlock = blocks[ri]![0];
          if (compoundBlock < bestSingle![0]) {
            return { keys: keysJson([key([best.name, refine.name], transforms)]) };
          }
        }
      }
      return { keys: keysJson([key([best.name], transforms)]) };
    }

    const compound = this.boundedCompound(candCols);
    if (compound !== null) {
      this.info(
        `Scale-safe bounded compound blocking: ${pyStrListRepr(compound.fields)} (no single exact key is ` +
          `scale-safe at full_n=${this.effFull}; ANDed bounded exact keys to bound the block). See #876.`,
      );
      return { keys: keysJson([compound]), strategy: "static" };
    }
    this.warn(
      `Exact blocking columns all produce oversized blocks (>${this.maxSafeBlock}), falling through to ` +
        "name-based blocking",
    );
    return null;
  }

  /** `_is_text_corpus` (#1082). */
  private isTextCorpus(): boolean {
    const cols = this.inp.columns;
    if (!cols.some((c) => c.col_type === "description")) return false;
    return !cols.some(
      (c) => (c.col_type === "name" || c.col_type === "multi_name") && c.cardinality_ratio >= 0.1,
    );
  }

  /** `_text_corpus_blocking`. */
  private textCorpus(): Record<string, unknown> {
    const descs = this.inp.columns.filter((c) => c.col_type === "description");
    const rank = (c: BlockingColumnJson): [number, number] => {
      const r = Number(pyFixed(c.cardinality_ratio, 3));
      return [Number.isNaN(r) ? c.cardinality_ratio : r, c.avg_len];
    };
    let chosen = descs[0]!;
    for (const c of descs.slice(1)) {
      const a = rank(c);
      const b = rank(chosen);
      if (a[0] > b[0] || (a[0] === b[0] && a[1] > b[1])) chosen = c;
    }
    const col = chosen.name;
    if (chosen.avg_len > 0.0 && chosen.avg_len <= SHORT_FREE_TEXT_MAX_LEN) {
      return { strategy: "token", token: { column: col, min_token_length: 3, max_df_ratio: 0.02 } };
    }
    if (m(this.led.flag("embedder"))) {
      return { strategy: "simhash", simhash: { column: col, num_planes: 256, num_bands: 32, seed: 0 } };
    }
    return {
      strategy: "lsh",
      lsh: { column: col, mode: "word", k: 2, num_perms: 128, threshold: 0.5, seed: 0 },
    };
  }

  /** The #1207 strong-identifier union. */
  private unionBranch(): Record<string, unknown> | null {
    const nulls = this.inp.columns.map((c) => this.led.nullRate(c.name));
    this.settle();
    const cols: UnionColumn[] = this.inp.columns.map((c, i) => ({
      name: c.name,
      colType: c.col_type,
      nullRate: nulls[i] ?? 0,
      cardinalityRatio: c.cardinality_ratio,
    }));
    const cand = assembleStrongIdUnion(cols);
    if (cand === null) return null;
    const cov = this.led.coverage(cand.map((p) => [...p.fields]));
    const survives = cand.map((p: UnionPass) =>
      p.isStrongId ? this.idPassSafe(p.fields[0]!) : this.scaleSafe(p.fields),
    );
    this.settle();
    const out = finalizeStrongIdUnion(
      cand,
      cov ?? 0,
      survives.map((v) => v ?? false),
      Math.max(this.maxSafeBlock, 0),
    );
    if (out === null) return null;
    this.info(
      `Auto-selecting strong-identifier blocking UNION via the shared native core (${out.passes.length} ` +
        "passes) on null-sparse data. See #1207/#1317.",
    );
    const toKey = (p: UnionPass): Record<string, unknown> => ({
      fields: [...p.fields],
      transforms: [...p.transforms],
    });
    return {
      keys: out.keys.map(toKey),
      strategy: "multi_pass",
      passes: out.passes.map(toKey),
      max_block_size: out.maxBlockSize,
      skip_oversized: true,
    };
  }

  /** `_is_admissible` inside `_build_compound_blocking`; `undefined` = waiting. */
  private admissible(c: BlockingColumnJson, maxRatio: number, compCeiling: number): boolean | undefined {
    const groupsRecords = (): boolean | undefined => {
      const r = this.led.group([c.name]);
      if (r === undefined) return undefined;
      const maxBlock = r.g?.max ?? 0;
      if (!(maxBlock > 1 && !isPerfectSurrogate(c))) return false;
      const nr = this.led.nonnullRatio(c.name);
      return nr === undefined ? undefined : nr < maxRatio;
    };
    const nullUnder = (ceiling: number): boolean | undefined => {
      const n = this.led.nullRate(c.name);
      return n === undefined ? undefined : n <= ceiling;
    };
    if (c.col_type === "numeric" || c.col_type === "date") {
      const g = groupsRecords();
      if (g === undefined) return undefined;
      if (!g) return false;
      return nullUnder(compCeiling);
    }
    const ov = this.led.overlap(c.name);
    if (ov === undefined) return undefined;
    if (ov <= 0.0) return false;
    if (HIGH_CARD_TYPES.has(c.col_type)) {
      const g = groupsRecords();
      if (g === undefined) return undefined;
      if (!g) return false;
      return nullUnder(compCeiling);
    }
    return nullUnder(MAX_NULL_RATE);
  }

  /** `_build_compound_blocking`. */
  private compound(): [Key, Key[]] | null {
    const maxRatio = this.inp.knobs.blocking_max_ratio;
    const compCeiling = Math.max(MAX_NULL_RATE, COMPONENT_NULL_CEILING);
    const cols = this.inp.columns;
    const admit = cols.map((c) => this.admissible(c, maxRatio, compCeiling));
    this.settle();
    const candidates = cols.filter((_, i) => admit[i] ?? false);
    if (candidates.length < 2) return null;
    const nu = candidates.map((c) => this.led.nUnique(c.name));
    this.settle();
    const ranked = candidates
      .map((c, i) => ({ c, n: nu[i] ?? 0, i }))
      .sort((a, b) => b.n - a.n || a.i - b.i);
    const best = ranked[0]!.c;
    const others = ranked.slice(1, 6).map((x) => x.c);
    const groups = others.map((o) => this.led.group([best.name, o.name]));
    this.settle();
    const pairResults: { c: BlockingColumnJson; block: number; i: number }[] = [];
    others.forEach((o, i) => {
      const g = groups[i]!.g;
      if (g !== null) pairResults.push({ c: o, block: g.max ?? 0, i });
    });
    if (pairResults.length === 0) return null;
    pairResults.sort((a, b) => a.block - b.block || a.i - b.i);
    const { c: winner, block: winnerBlock } = pairResults[0]!;
    if (winnerBlock > this.maxSafeBlock) {
      this.info(
        `Best compound pair [${best.name}, ${winner.name}] still produces blocks of ${winnerBlock} ` +
          `(> ${this.maxSafeBlock}). No compound key is safe enough.`,
      );
      return null;
    }
    this.info(`Compound blocking: [${best.name}, ${winner.name}] -> max_block=${winnerBlock}`);
    const passes: Key[] = [key([best.name, winner.name], ["lowercase", "strip"])];
    if (pairResults.length > 1) {
      const { c: ru, block: ruBlock } = pairResults[1]!;
      if (ruBlock <= this.maxSafeBlock && ru.name !== winner.name) {
        passes.push(key([best.name, ru.name], ["lowercase", "strip"]));
      }
    }
    passes.push(key([best.name], ["lowercase", "soundex"]));
    return [passes[0]!, passes];
  }

  /** The #410 composite fallback. */
  private composite(): Record<string, unknown> | null {
    const overlaps = this.inp.columns.map((c) => this.led.overlap(c.name));
    this.settle();
    const k = this.inp.knobs;
    const mid: string[] = [];
    this.inp.columns.forEach((c, i) => {
      if ((overlaps[i] ?? 0) <= 0.0) return;
      const distinct = Math.max(asI64(c.cardinality_ratio * Math.max(this.effFull, 1)), 1);
      let ratio = c.cardinality_ratio;
      if (this.effFull > this.sampleN && this.sampleN > 0) {
        ratio = scaleRatio(distinct, this.sampleN, this.effFull, k.cardinality_scaler_observed);
      }
      const blocking = !(
        ratio > 0.95 ||
        ratio > k.blocking_max_ratio ||
        (ratio < k.blocking_min_ratio && distinct > 10) ||
        distinct <= 10
      );
      if (blocking) mid.push(c.name);
    });
    const nRows = this.inp.sample_n;
    if (nRows < 2 || mid.length < 2) return null;
    const target = Math.max(divEuclid(nRows, COMPOSITE_TARGET_AVG_BLOCK), 1);
    const lo = Math.max(divEuclid(nRows, 100), 1);
    const hi = Math.max(divEuclid(nRows, 2), 1);
    const joints: { i: number; j: number; r: { j: number | null } | undefined }[] = [];
    for (let i = 0; i < mid.length; i++) {
      for (let j = i + 1; j < mid.length; j++) {
        joints.push({ i, j, r: this.led.joint(mid[i]!, mid[j]!) });
      }
    }
    this.settle();
    let best: { i: number; j: number; jc: number } | null = null;
    let bestDistance = Number.MAX_SAFE_INTEGER;
    for (const { i, j, r } of joints) {
      const jc = r!.j;
      if (jc === null) continue;
      if (jc < lo || jc > hi) continue;
      const distance = Math.abs(jc - target);
      if (distance < bestDistance) {
        bestDistance = distance;
        best = { i, j, jc };
      }
    }
    if (best === null) return null;
    const fields = [mid[best.i]!, mid[best.j]!];
    const avgBlock = Math.max(divEuclid(this.effFull, Math.max(best.jc, 1)), 1);
    this.info(
      `Composite blocking: ${pyStrListRepr(fields)} -> ~${avgBlock} rows/block (joint cardinality ` +
        `${best.jc}). See #410.`,
    );
    return {
      keys: keysJson([key(fields, ["lowercase"])]),
      max_block_size: this.maxSafeBlock,
      skip_oversized: true,
    };
  }

  run(): Done {
    const inp = this.inp;
    const cols = inp.columns;
    const maxRatio = inp.knobs.blocking_max_ratio;

    // Phase 1: null rates for every column.
    const nulls = new Map<string, number>();
    for (const c of cols) {
      const n = this.led.nullRate(c.name);
      if (n !== undefined && !nulls.has(c.name)) nulls.set(c.name, n);
    }
    this.settle();
    const nullOf = (name: string): number => nulls.get(name) ?? 0;

    const exactCols: BlockingColumnJson[] = [];
    const gated: { c: BlockingColumnJson; ov: number | undefined }[] = [];
    for (const c of cols) {
      if (
        EXACT_TYPES.has(c.col_type) &&
        nullOf(c.name) <= MAX_NULL_RATE &&
        this.projectedRatio(c) <= maxRatio
      ) {
        gated.push({ c, ov: this.led.overlap(c.name) });
      }
    }
    const nameOv = cols
      .filter((c) => c.col_type === "name")
      .map((c) => ({ c, ov: this.led.overlap(c.name) }));
    this.settle();
    for (const g of gated) if (g.ov! > 0.0) exactCols.push(g.c);
    for (const c of cols) {
      if (!EXACT_TYPES.has(c.col_type)) continue;
      const projected = this.projectedRatio(c);
      if (projected > maxRatio && projected < 1.0) {
        this.info(
          `Blocking candidate rejected: ${pyStrRepr(c.name)} (projected_cardinality=${pyFixed(projected, 3)} ` +
            `> ${pyFixed(maxRatio, 2)}, sample_n=${this.sampleN}, full_n=${this.effFull}); would produce ` +
            "near-singleton blocks. Kept for matchkey consideration. See #408/#410.",
        );
      }
    }
    for (const g of gated) {
      if (g.ov === 0.0) this.logs.push({ level: "source_overlap_zero", msg: g.c.name });
    }
    const nameCols = nameOv.filter((x) => x.ov! > 0.0).map((x) => x.c);
    const textCols = cols.filter(
      (c) => c.col_type === "description" || c.col_type === "string" || c.col_type === "address",
    );

    if (exactCols.length > 0) {
      const cfg = this.exactBranch(exactCols, nameCols.length > 0);
      if (cfg !== null) return { config: cfg };
    }

    if (this.isTextCorpus()) {
      const cfg = this.textCorpus();
      this.info(
        `Auto-selecting ${String(cfg.strategy ?? "")} blocking (text corpus): no bounded exact blocking ` +
          "key and no blockable structured column; routing the description corpus to near-duplicate " +
          "blocking. See #1082.",
      );
      return { config: cfg };
    }

    const union = this.unionBranch();
    if (union !== null) return { config: union };

    const primaryName =
      nameCols.find((c) => classifyByName(c.name) === "name") ?? nameCols[0] ?? null;
    let allSingleOversized = true;
    if (primaryName !== null) {
      if (m(this.projectedBlock([primaryName.name])) <= this.maxSafeBlock) allSingleOversized = false;
    }

    if (allSingleOversized && (nameCols.length > 0 || textCols.length > 0)) {
      if (inp.llm) {
        if (m(this.led.flag("llm"))) {
          this.info("Using LLM-suggested compound blocking keys");
          return { llm: true };
        }
        this.info("LLM suggestions invalid or unavailable — trying greedy compound");
      }
      const comp = this.compound();
      if (comp !== null) {
        const [gp, gpasses] = this.gatePasses(comp[0], comp[1]);
        if (gp !== null) return { config: multiPass(gp, gpasses, this.maxSafeBlock) };
        this.info(
          `Compound blocking config projects oversized at full_n=${this.effFull} -- falling through to ` +
            "single-column fallbacks. See #715.",
        );
      } else {
        this.info("Compound blocking failed — falling through to single-column fallbacks");
      }
    }

    if (primaryName !== null) {
      const bestName = primaryName.name;
      const geoCols = cols.filter((c) => c.col_type === "geo" && nullOf(c.name) <= MAX_NULL_RATE);
      let bestGeo: string | null = null;
      if (geoCols.length > 0) {
        const gs = geoCols.map((g) => this.led.group([g.name, bestName]));
        this.settle();
        const results: { c: BlockingColumnJson; block: number; i: number }[] = [];
        geoCols.forEach((g, i) => {
          const grp = gs[i]!.g;
          if (grp !== null && grp.max !== null) results.push({ c: g, block: grp.max, i });
        });
        if (results.length > 0) {
          results.sort((a, b) => a.block - b.block || a.i - b.i);
          const { c: cand, block } = results[0]!;
          if (block <= this.maxSafeBlock) {
            bestGeo = cand.name;
            this.info(`Geo-compound blocking: [${cand.name}, ${bestName}] -> max_block=${block}`);
          }
        }
      }
      const secondary =
        nameCols.length >= 2 ? (nameCols.find((c) => c.name !== bestName)?.name ?? null) : null;
      // `_pick_date_blocking_col` (#438).
      const dateCol =
        cols.find(
          (c) =>
            (c.col_type === "date" || classifyByName(c.name) === "date") &&
            nullOf(c.name) <= MAX_NULL_RATE,
        )?.name ?? null;
      const extra: Key[] = [];
      if (secondary !== null) {
        extra.push(key([secondary], ["lowercase", "soundex"]));
        extra.push(key([secondary], ["lowercase", "substring:0:5"]));
      }
      if (dateCol !== null) extra.push(key([dateCol], ["lowercase", "strip"]));
      let primary: Key;
      let passes: Key[];
      if (bestGeo !== null) {
        const gn = [bestGeo, bestName];
        passes = [
          key([...gn], ["lowercase", "strip"]),
          key([...gn], ["lowercase", "substring:0:5"]),
          key([bestName], ["lowercase", "soundex"]),
          ...extra,
        ];
        primary = key([...gn], ["lowercase", "strip"]);
      } else {
        passes = [
          key([bestName], ["lowercase", "substring:0:5"]),
          key([bestName], ["lowercase", "soundex"]),
          key([bestName], ["lowercase", "token_sort", "substring:0:8"]),
          ...extra,
        ];
        primary = key([bestName], ["lowercase", "soundex"]);
      }
      const [gp, gpasses] = this.gatePasses(primary, passes);
      return {
        config: gp !== null ? multiPass(gp, gpasses, this.maxSafeBlock) : degenerate(this.maxSafeBlock),
      };
    }

    const comp = this.composite();
    if (comp !== null) return { config: comp };

    const t = textCols[0];
    if (t !== undefined) {
      const f = [t.name];
      return {
        config: {
          keys: keysJson([key(f, ["lowercase", "substring:0:5"])]),
          strategy: "canopy",
          canopy: { fields: f, loose_threshold: 0.3, tight_threshold: 0.7 },
          skip_oversized: true,
        },
      };
    }

    const first = cols.find((c) => c.col_type !== "numeric") ?? cols[0];
    if (first !== undefined) {
      return {
        config: {
          keys: keysJson([key([first.name], ["lowercase", "substring:0:5"])]),
          skip_oversized: true,
        },
      };
    }
    return { config: { keys: [], skip_oversized: true } };
  }
}

/** Pure-TS port of `decide_blocking`. */
export function decideBlockingPure(input: BlockingInputJson): BlockingOutputJson {
  const b = new Builder({
    ...input,
    knobs: { ...DEFAULT_BLOCKING_KNOBS, ...(input.knobs ?? {}) },
    measured: input.measured ?? {},
    n_rows_full: input.n_rows_full ?? null,
  });
  let done: Done;
  try {
    done = b.run();
  } catch (e) {
    if (e instanceof Need) return { kind: "need", measure: b.led.pending };
    throw e;
  }
  if ("llm" in done) return { kind: "decided", config: null, from_llm: true, logs: b.logs };
  return { kind: "decided", config: done.config, from_llm: false, logs: b.logs };
}

// ---------------------------------------------------------------------------
// Promotions
// ---------------------------------------------------------------------------

const ADAPTIVE_MIN_ROWS = 1_000_000;
const LEARNED_MIN_ROWS = 50_000;
const LEARNED_SAMPLE_FLOOR = 5_000;
const LEARNED_SAMPLE_ANCHOR_ROWS = 1_000_000.0;
const LEARNED_SAMPLE_CEILING = 50_000;

/** `_learned_sample_size`. */
export function learnedSampleSize(totalRows: number): number {
  const scaled = LEARNED_SAMPLE_FLOOR * Math.sqrt(totalRows / LEARNED_SAMPLE_ANCHOR_ROWS);
  const target = Math.min(Math.max(LEARNED_SAMPLE_FLOOR, asI64(scaled)), LEARNED_SAMPLE_CEILING);
  return Math.min(divEuclid(totalRows, 4), target);
}

/** Pure-TS port of `decide_blocking_promotion`. */
export function decideBlockingPromotionPure(input: PromotionInputJson): PromotionOutputJson {
  const adaptive = input.n_rows >= ADAPTIVE_MIN_ROWS && input.strategy === "static";
  const strategy = adaptive ? "adaptive" : input.strategy;
  const out: PromotionOutputJson = { adaptive, learned: null, kept: null };
  if (input.total_rows < LEARNED_MIN_ROWS) return out;
  const strongUnion =
    strategy === "multi_pass" &&
    input.passes.length >= 2 &&
    input.passes.some((p) => {
      if (p.fields.length !== 1) return false;
      const t = input.col_types[p.fields[0]!];
      return t === "identifier" || t === "email" || t === "phone" || t === "exact_derived";
    });
  if (strongUnion) out.kept = "strong_id_union";
  else if (!input.has_keys) out.kept = "no_keys";
  else {
    out.learned = {
      learned_sample_size: learnedSampleSize(input.total_rows),
      learned_min_recall: 0.95,
      max_block_size: Math.max(
        input.max_block_size,
        computeMaxSafeBlock(input.total_rows, input.native_scoring),
      ),
    };
  }
  return out;
}

// ---------------------------------------------------------------------------
// The TS host: measurements over rows (Python `_Measurer`)
// ---------------------------------------------------------------------------

const present = (v: unknown): boolean => v !== null && v !== undefined;

/** Python `str(v)` for the scalar shapes rows carry. */
function pyStr(v: unknown): string {
  if (typeof v === "boolean") return v ? "True" : "False";
  return String(v);
}

/** A distinct-value key that keeps types apart (polars groups typed values). */
const valueKey = (v: unknown): string => (present(v) ? `${typeof v}:${pyStr(v)}` : "\0null");

/** `str.isspace()` edges, for the blocker's sentinel guard (`strip_chars`). */
const PY_SPACE_EDGES =
  /^[\t\n\v\f\r \x1c-\x1f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\t\n\v\f\r \x1c-\x1f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/gu;

/** Answers `decide_blocking`'s requests over the rows. */
export class BlockingMeasurer {
  private readonly columns: Set<string>;
  readonly calls = { measurements: 0 };

  constructor(
    private readonly rows: readonly Row[],
    private readonly columnNames: readonly string[],
  ) {
    const cols = new Set<string>();
    for (const r of rows) for (const k of Object.keys(r)) cols.add(k);
    this.columns = cols;
  }

  private group(rows: readonly Row[], fields: readonly string[]): { max: number | null; distinct: number } {
    const counts = new Map<string, number>();
    for (const r of rows) {
      const k = fields.map((f) => valueKey(r[f])).join("\x1f");
      counts.set(k, (counts.get(k) ?? 0) + 1);
    }
    let max: number | null = null;
    for (const c of counts.values()) if (max === null || c > max) max = c;
    return { max, distinct: counts.size };
  }

  private nUnique(values: readonly unknown[]): number {
    return new Set(values.map(valueKey)).size;
  }

  /** `_check_source_overlap`. */
  private overlap(col: string): number {
    const part = "__source__";
    if (!this.columns.has(part)) return 1.0;
    const sources: unknown[] = [];
    const seen = new Set<string>();
    for (const r of this.rows) {
      const k = valueKey(r[part]);
      if (!seen.has(k)) {
        seen.add(k);
        sources.push(r[part]);
      }
    }
    if (sources.length < 2) return 1.0;
    const sets = sources.map((src) => {
      const s = new Set<string>();
      if (!present(src)) return s; // `filter_eq(col, None)` keeps no rows
      for (const r of this.rows) {
        if (!present(r[part]) || valueKey(r[part]) !== valueKey(src)) continue;
        if (present(r[col])) s.add(pyStr(r[col]));
      }
      return s;
    });
    let inter = new Set(sets[0]);
    const union = new Set(sets[0]);
    for (const vs of sets.slice(1)) {
      inter = new Set([...inter].filter((v) => vs.has(v)));
      for (const v of vs) union.add(v);
    }
    if (union.size === 0) return 1.0;
    return inter.size / union.size;
  }

  measure(req: MeasureRequestJson): unknown {
    this.calls.measurements += 1;
    const fields = req.fields ?? [];
    const rows = this.rows;
    const height = rows.length;
    const col = fields[0] ?? "";
    switch (req.kind) {
      case "null_rate": {
        if (height === 0) return 0.0;
        let nulls = 0;
        for (const r of rows) if (!present(r[col])) nulls++;
        return nulls / height;
      }
      case "overlap":
        return this.overlap(col);
      case "n_unique":
        return this.nUnique(rows.map((r) => r[col]));
      case "group":
        if (fields.some((f) => !this.columns.has(f))) return null; // the group-by raises
        return this.group(rows, fields);
      case "valid_group": {
        const sub = rows.filter((r) => {
          const v = r[col];
          if (!present(v)) return false;
          const s = pyStr(v).replace(PY_SPACE_EDGES, "").toLowerCase();
          return s !== "nan" && s !== "null" && s !== "none";
        });
        if (sub.length === 0) return { rows: 0, max: 0, distinct: 0 };
        const g = this.group(sub, fields);
        return { rows: sub.length, max: g.max ?? 0, distinct: g.distinct };
      }
      case "nonnull_ratio": {
        const nn = rows.map((r) => r[col]).filter(present);
        return nn.length > 0 ? this.nUnique(nn) / nn.length : 1.0;
      }
      case "coverage": {
        if (height === 0) return 0.0;
        const passes = (req.passes ?? []).filter((p) => p.every((f) => this.columns.has(f)));
        let covered = 0;
        for (const r of rows) if (passes.some((p) => p.every((f) => present(r[f])))) covered++;
        return covered / height;
      }
      case "joint": {
        if (fields.some((f) => !this.columns.has(f))) return null;
        const seen = new Set<string>();
        for (const r of rows) seen.add(`${valueKey(r[fields[0]!])}\x1f${valueKey(r[fields[1]!])}`);
        return seen.size;
      }
      case "bibliographic": {
        const cols = this.columnNames.filter((c) => !c.startsWith("__"));
        try {
          return detectDomain(cols).name === "bibliographic";
        } catch {
          return false;
        }
      }
      case "embedder":
        // No in-process text embedder on the TS surface.
        return false;
      case "llm":
        // TS has no LLM blocking-key suggester; the input never sets `llm`.
        return false;
      default:
        throw new Error(`unknown blocking measurement ${JSON.stringify(req.kind)}`);
    }
  }
}

/** Rows the column statistics read: every row up to 1,000, else an even
 *  1,000-row stride (Python profiles a 1,000-row sample). */
function statSample(n: number): number[] {
  const cap = 1000;
  if (n <= cap) return Array.from({ length: n }, (_, i) => i);
  return Array.from({ length: cap }, (_, k) => Math.floor((k * n) / cap));
}

/**
 * The core's column inputs, computed as Python's `profile_columns` computes
 * them: over the sample, cardinality = distinct non-blank values / rows and
 * average length (in code points) over the non-blank values; a column that
 * reads fully distinct on the sample gets its exact full-frame ratio (#2668's
 * mirror, `full_cardinality_ratio`).
 */
export function blockingColumnInputs(
  rows: readonly Row[],
  profiles: readonly { name: string; inferredType: string }[],
): BlockingColumnJson[] {
  const sample = statSample(rows.length);
  return profiles
    .filter((p) => !p.name.startsWith("__"))
    .map((p) => {
      const values: string[] = [];
      for (const i of sample) {
        const v = rows[i]![p.name];
        if (!present(v)) continue;
        const s = pyStr(v);
        if (s.trim().length > 0) values.push(s);
      }
      const total = sample.length;
      const card = total > 0 ? new Set(values).size / total : 0;
      let lenSum = 0;
      for (const v of values) lenSum += [...v].length;
      const avgLen = values.length > 0 ? lenSum / values.length : 0;
      let full: number | null = null;
      if (card >= 1.0 && rows.length > 0) {
        full = new Set(rows.map((r) => valueKey(r[p.name]))).size / rows.length;
      }
      return {
        name: p.name,
        col_type: p.inferredType,
        cardinality_ratio: card,
        full_cardinality_ratio: full,
        avg_len: avgLen,
      };
    });
}

const MAX_ROUNDS = 24;

/** The kernel-call and measurement counts of the last `resolveBlocking` run
 *  (the parity tests read them). */
export const blockingCoreStats = { coreCalls: 0, measurements: 0 };

export interface ResolvedBlocking {
  /** The core's `BlockingConfig` fields, snake_case, as Python sets them. */
  readonly config: Record<string, unknown>;
  readonly logs: readonly BlockingLogJson[];
  readonly input: BlockingInputJson;
}

/** Run `decide_blocking` to a decision over `rows`. */
export function resolveBlocking(
  rows: readonly Row[],
  profiles: readonly { name: string; inferredType: string }[],
  options: { nRowsFull?: number; knobs?: Partial<BlockingKnobsJson> } = {},
): ResolvedBlocking {
  const input: BlockingInputJson = {
    columns: blockingColumnInputs(rows, profiles),
    sample_n: rows.length,
    n_rows_full: options.nRowsFull ?? rows.length,
    native_scoring: false,
    llm: false,
    knobs: { ...DEFAULT_BLOCKING_KNOBS, ...(options.knobs ?? {}) },
    measured: {},
  };
  const measurer = new BlockingMeasurer(rows, input.columns.map((c) => c.name));
  for (let round = 0; round < MAX_ROUNDS; round++) {
    blockingCoreStats.coreCalls += 1;
    const out = decideBlocking(input);
    if (out.kind === "decided") {
      blockingCoreStats.measurements += measurer.calls.measurements;
      if (out.from_llm || out.config === null) {
        throw new Error("autoconfig decide_blocking handed off to an LLM the TS host never offered");
      }
      return { config: out.config, logs: out.logs, input };
    }
    for (const req of out.measure) input.measured[req.key] = measurer.measure(req);
  }
  throw new Error("autoconfig decide_blocking did not settle");
}

// ---------------------------------------------------------------------------
// Core config -> TS BlockingConfig
// ---------------------------------------------------------------------------

function toKey(k: unknown): BlockingKeyConfig {
  const o = k as { fields: string[]; transforms?: string[] };
  return { fields: [...o.fields], transforms: [...(o.transforms ?? [])] };
}

/**
 * The core's decided config as a TS `BlockingConfig` (Python's
 * `BlockingConfig(**config)`, with its defaults: static, max_block_size 5000,
 * skip_oversized false, canopy max size 500). TS has no token or simhash
 * blocker, so those text-corpus picks run as LSH on the same column.
 */
export function blockingConfigFromCore(config: Record<string, unknown>): BlockingConfig {
  const strategy = (config.strategy as string | undefined) ?? "static";
  const partial: Record<string, unknown> = {
    keys: ((config.keys as unknown[]) ?? []).map(toKey),
  };
  if (config.passes !== undefined) partial.passes = (config.passes as unknown[]).map(toKey);
  if (config.max_block_size !== undefined) partial.maxBlockSize = config.max_block_size;
  if (config.skip_oversized !== undefined) partial.skipOversized = config.skip_oversized;
  if (config.auto_suggest !== undefined) partial.autoSuggest = config.auto_suggest;
  if (config.canopy !== undefined) {
    const c = config.canopy as { fields: string[]; loose_threshold: number; tight_threshold: number };
    partial.canopy = {
      fields: [...c.fields],
      looseThreshold: c.loose_threshold,
      tightThreshold: c.tight_threshold,
      maxCanopySize: 500,
    };
  }
  let strat = strategy;
  if (strategy === "lsh" || strategy === "token" || strategy === "simhash") {
    const col =
      (config.lsh as { column: string } | undefined)?.column ??
      (config.token as { column: string } | undefined)?.column ??
      (config.simhash as { column: string } | undefined)?.column ??
      "";
    strat = "lsh";
    partial.lsh = { column: col, mode: "word", k: 2, numPerms: 128, threshold: 0.5, seed: 0 };
  }
  partial.strategy = strat;
  return makeBlockingConfig(partial as Partial<BlockingConfig>);
}
