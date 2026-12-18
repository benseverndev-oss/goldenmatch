/**
 * golden.ts — Golden record builder with per-field merge strategies.
 * Edge-safe: no Node.js imports, pure TypeScript only.
 */

import type {
  ClusterInfo,
  ClusterProvenance,
  FieldProvenance,
  GoldenFieldRule,
  GoldenRulesConfig,
  Row,
} from "./types.js";
import {
  getSurvivorshipWasmBackend,
  type SurvivorshipWasmBackend,
} from "./survivorshipWasmBackend.js";

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const INTERNAL_PREFIXES = [
  "__row_id__",
  "__source__",
  "__block_key__",
  "__mk_",
  "__cluster_id__",
  "__golden_confidence__",
];

function isInternal(col: string): boolean {
  return (
    col === "__mk_" ||
    INTERNAL_PREFIXES.some((prefix) => col.startsWith(prefix))
  );
}

// ---------------------------------------------------------------------------
// MergeField result
// ---------------------------------------------------------------------------

export interface MergeFieldResult {
  readonly value: unknown;
  readonly confidence: number;
  readonly sourceIndex: number | null;
}

// ---------------------------------------------------------------------------
// MergeField options
// ---------------------------------------------------------------------------

export interface MergeFieldOptions {
  readonly sources?: readonly string[];
  readonly dates?: readonly unknown[];
  readonly qualityWeights?: readonly number[];
  /**
   * Scored member pairs `[a, b, score]` (member indexes into `values`), in the
   * order Python iterates `pair_scores`; read by `confidence_majority`.
   */
  readonly pairScores?: readonly (readonly [number, number, number])[];
}

// ---------------------------------------------------------------------------
// mergeField
// ---------------------------------------------------------------------------

/**
 * Merge a list of values using the given strategy.
 *
 * Strategies:
 * - most_complete: pick longest string value; tie-break by quality weight
 * - majority_vote: pick most frequent value; weighted by quality if available
 * - source_priority: pick first non-null from priority list
 * - most_recent: pick value with most recent date
 * - first_non_null: pick first non-null; prefer highest quality weight
 * - longest_value / unanimous_or_null / confidence_majority: survivorship-core only
 *
 * When survivorship-core is registered (the batteries `goldenmatch` entry does
 * it; `goldenmatch/core` callers use `enableSurvivorshipWasm()`), every strategy
 * is decided there, by the same code as Python `merge_field` and the native fused
 * kernel. The pure-TS strategies below are the fallback.
 */
export function mergeField(
  values: readonly unknown[],
  rule: GoldenFieldRule,
  options?: MergeFieldOptions,
): MergeFieldResult {
  const first = unanimousIndex(values);
  if (first === NO_VALUE) {
    return { value: null, confidence: 0.0, sourceIndex: null };
  }
  if (first >= 0) {
    return { value: values[first], confidence: 1.0, sourceIndex: first };
  }

  const strategy = rule.strategy;
  if (strategy === "source_priority" && !options?.sources) {
    throw new Error("source_priority strategy requires sources list");
  }
  if (strategy === "most_recent" && !options?.dates) {
    throw new Error("most_recent strategy requires dates list");
  }

  const backend = getSurvivorshipWasmBackend();
  if (backend !== null) {
    const nInts = packField(values, rule, options, backend);
    const decided = nInts < 0 ? null : backend.decide(nInts, packedFloats);
    if (decided !== null) {
      const [idx, confidence] = decided;
      return idx < 0
        ? { value: null, confidence, sourceIndex: null }
        : { value: values[idx], confidence, sourceIndex: idx };
    }
  }

  const nonNull: [number, unknown][] = [];
  for (let i = 0; i < values.length; i++) {
    if (values[i] != null) {
      nonNull.push([i, values[i]]);
    }
  }
  switch (strategy) {
    case "most_complete":
      return _mostComplete(nonNull, options?.qualityWeights);
    case "majority_vote":
      return _majorityVote(nonNull, options?.qualityWeights);
    case "source_priority":
      return _sourcePriority(values, rule, options?.sources);
    case "most_recent":
      return _mostRecent(values, options?.dates);
    case "first_non_null":
      return _firstNonNull(nonNull, options?.qualityWeights);
    case "longest_value":
    case "unanimous_or_null":
    case "confidence_majority":
      throw new Error(
        `Strategy ${strategy} needs the survivorship kernel: import "goldenmatch" ` +
          `or call enableSurvivorshipWasm() from "goldenmatch/core/survivorship-wasm"`,
      );
    default:
      throw new Error(`Unknown strategy: ${strategy}`);
  }
}

/** `unanimousIndex`: every value is null. */
const NO_VALUE = -1;
/** `unanimousIndex`: the non-null values differ. */
const MIXED = -2;

/**
 * merge_field's two early-outs in one allocation-free pass: the first non-null
 * member's index when every non-null value is the same (SameValueZero, as a
 * `Set` compares), else `NO_VALUE` (all null) or `MIXED`.
 */
function unanimousIndex(values: readonly unknown[]): number {
  let first = NO_VALUE;
  for (let i = 0; i < values.length; i++) {
    const v = values[i];
    if (v == null) continue;
    if (first < 0) first = i;
    else if (!sameValueZero(v, values[first])) return MIXED;
  }
  return first;
}

// ---------------------------------------------------------------------------
// survivorship-core encoding
// ---------------------------------------------------------------------------

/** Strategy ids shared with survivorship-core and Python `_GOLDEN_STRATEGY_IDS`. */
const STRATEGY_IDS: Readonly<Record<string, number>> = {
  most_complete: 0,
  majority_vote: 1,
  source_priority: 2,
  most_recent: 3,
  first_non_null: 4,
  longest_value: 5,
  unanimous_or_null: 6,
  confidence_majority: 7,
};

/** Length in code points, as Python's `len(str(v))` counts. */
function codePointLength(s: string): number {
  // UTF-16 length minus one per surrogate pair (a high surrogate followed by
  // a low one); a lone surrogate counts as one code point, as for..of does.
  let n = s.length;
  for (let i = 0; i < s.length - 1; i++) {
    const c = s.charCodeAt(i);
    if (c >= 0xd800 && c <= 0xdbff) {
      const d = s.charCodeAt(i + 1);
      if (d >= 0xdc00 && d <= 0xdfff) {
        n--;
        i++;
      }
    }
  }
  return n;
}

/** A date as an orderable key, or undefined when it has no order we share. */
function dateKey(d: unknown): string | number | undefined {
  if (typeof d === "string") return d;
  if (typeof d === "number") return Number.isNaN(d) ? undefined : d;
  if (d instanceof Date) {
    const t = d.getTime();
    return Number.isNaN(t) ? undefined : t;
  }
  return undefined;
}

const HEADER = 7;

/** `Set` / `Map` key equality: `===`, except NaN equals NaN. */
function sameValueZero(a: unknown, b: unknown): boolean {
  return a === b || (a !== a && b !== b);
}

/** Strategies that read `char_lens` (the others never do, so it is left 0). */
const READS_LENGTHS = new Set([0, 5]); // most_complete, longest_value

/**
 * Up to this many members, value codes come from a linear scan of the distinct
 * values seen so far (no `Map` per field); past it, a `Map`.
 */
const LINEAR_CODES_MAX = 32;
/** Distinct values seen so far in the current field (reused, never shrunk). */
const distinctVals: unknown[] = [];
const codesMap = new Map<unknown, number>();

/** Floats written by the last `packField` (its ints count is the return). */
let packedFloats = 0;

/**
 * Write one field into the kernel's buffers (layout in survivorship-wasm's
 * lib.rs) and return how many ints it filled (the floats count is left in
 * `packedFloats`), encoded the way Python `merge_field` encodes it for the
 * native kernel: value and source equality codes, code-point lengths, date
 * ranks, member edges. -1 means "decide in pure TS": an unknown strategy, a
 * `source_priority` rule with no priority list, or dates of mixed or
 * unorderable types.
 *
 * This runs once per (cluster, field), so it allocates nothing on the common
 * path: value codes come from a reused scan list (a `Map` only for a large
 * cluster), lengths are counted only for the strategies that read them, and no
 * edge list is built when there are no pair scores.
 */
function packField(
  values: readonly unknown[],
  rule: GoldenFieldRule,
  options: MergeFieldOptions | undefined,
  backend: SurvivorshipWasmBackend,
): number {
  const strategyId = STRATEGY_IDS[rule.strategy];
  if (strategyId === undefined) return -1;
  const n = values.length;

  let sources: readonly unknown[] = [];
  let nSources = 0;
  let priority: readonly string[] = [];
  if (rule.strategy === "source_priority") {
    if (rule.sourcePriority === undefined) return -1;
    sources = options?.sources ?? [];
    nSources = Math.min(sources.length, n);
    priority = rule.sourcePriority;
  }

  let dateKeys: (string | number | null)[] | null = null;
  if (rule.strategy === "most_recent") {
    const raw = options?.dates ?? [];
    dateKeys = [];
    let kind: string | null = null;
    for (let i = 0; i < n; i++) {
      const d = i < raw.length ? raw[i] : null;
      if (d == null) {
        dateKeys.push(null);
        continue;
      }
      const k = dateKey(d);
      if (k === undefined) return -1;
      if (kind === null) kind = typeof k;
      else if (kind !== typeof k) return -1;
      dateKeys.push(k);
    }
  }

  // merge_field skips an edge whose end is not a member index.
  const pairs = options?.pairScores;
  const edgeOk = (e: readonly [number, number, number]): boolean => {
    const x = e[0];
    const y = e[1];
    return Number.isInteger(x) && Number.isInteger(y) && x >= 0 && x < n && y >= 0 && y < n;
  };
  let nEdges = 0;
  if (pairs !== undefined) for (const e of pairs) if (edgeOk(e)) nEdges++;
  const weights = options?.qualityWeights;
  const nWeights = weights === undefined ? -1 : weights.length;
  const nDates = dateKeys === null ? 0 : n;

  const nInts = HEADER + 2 * n + nSources + priority.length + 2 * nDates + 2 * nEdges;
  const nFloats = Math.max(nWeights, 0) + nEdges;
  const { ints, floats } = backend.buffers(nInts, nFloats);

  ints[0] = strategyId;
  ints[1] = n;
  ints[2] = nSources;
  ints[3] = priority.length;
  ints[4] = dateKeys === null ? 0 : 1;
  ints[5] = nWeights;
  ints[6] = nEdges;
  let at = HEADER;

  const lengths = READS_LENGTHS.has(strategyId);
  if (n <= LINEAR_CODES_MAX) {
    let distinct = 0;
    for (let i = 0; i < n; i++) {
      const v = values[i];
      if (v == null) {
        ints[at + i] = -1;
        ints[at + n + i] = 0;
        continue;
      }
      let code = 0;
      while (code < distinct && !sameValueZero(distinctVals[code], v)) code++;
      if (code === distinct) distinctVals[distinct++] = v;
      ints[at + i] = code;
      ints[at + n + i] = lengths ? codePointLength(typeof v === "string" ? v : String(v)) : 0;
    }
    // Drop the references so a reused slot does not keep a value alive.
    for (let c = 0; c < distinct; c++) distinctVals[c] = undefined;
  } else {
    codesMap.clear();
    for (let i = 0; i < n; i++) {
      const v = values[i];
      if (v == null) {
        ints[at + i] = -1;
        ints[at + n + i] = 0;
        continue;
      }
      let code = codesMap.get(v);
      if (code === undefined) {
        code = codesMap.size;
        codesMap.set(v, code);
      }
      ints[at + i] = code;
      ints[at + n + i] = lengths ? codePointLength(typeof v === "string" ? v : String(v)) : 0;
    }
    codesMap.clear();
  }
  at += 2 * n;

  if (nSources > 0 || priority.length > 0) {
    const sourceCodes = new Map<unknown, number>();
    for (let i = 0; i < nSources; i++) {
      const src = sources[i];
      if (src == null) {
        ints[at++] = -1;
        continue;
      }
      let code = sourceCodes.get(src);
      if (code === undefined) {
        code = sourceCodes.size;
        sourceCodes.set(src, code);
      }
      ints[at++] = code;
    }
    for (const src of priority) ints[at++] = sourceCodes.get(src) ?? -1;
  }

  if (dateKeys !== null) {
    const distinct = [...new Set(dateKeys.filter((k): k is string | number => k !== null))];
    distinct.sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
    const rank = new Map(distinct.map((k, r) => [k, r] as const));
    for (let i = 0; i < n; i++) {
      const k = dateKeys[i]!;
      ints[at + i] = k === null ? 0 : rank.get(k)!;
      ints[at + n + i] = k === null ? 1 : 0;
    }
    at += 2 * n;
  }

  let f = 0;
  if (weights !== undefined) for (const w of weights) floats[f++] = w;
  if (nEdges > 0) {
    let k = 0;
    for (const e of pairs!) {
      if (!edgeOk(e)) continue;
      ints[at + k] = e[0];
      ints[at + nEdges + k] = e[1];
      floats[f++] = e[2];
      k++;
    }
    at += 2 * nEdges;
  }

  packedFloats = f;
  return at;
}

// ---------------------------------------------------------------------------
// Strategy implementations
// ---------------------------------------------------------------------------

function _mostComplete(
  nonNull: [number, unknown][],
  qualityWeights?: readonly number[],
): MergeFieldResult {
  // Lengths in code points, as Python's len(str(v)) and the kernel count them.
  const strVals = nonNull.map(
    ([i, v]) => [i, codePointLength(String(v)), v] as [number, number, unknown],
  );
  // For-loop max — Math.max(...arr) crashes on arrays with >65K elements.
  let maxLen = 0;
  for (const [, len] of strVals) if (len > maxLen) maxLen = len;
  const longest = strVals.filter(([, len]) => len === maxLen);

  if (longest.length === 1) {
    return { value: longest[0]![2], confidence: 1.0, sourceIndex: longest[0]![0] };
  }

  // Tie-break by quality weight
  if (qualityWeights) {
    // The first of the heaviest: a later one displaces it only when strictly
    // heavier, so a NaN weight never does (the core's `>`).
    const best = longest.reduce((a, b) => {
      const wa =
        a[0] < qualityWeights.length ? qualityWeights[a[0]]! : 1.0;
      const wb =
        b[0] < qualityWeights.length ? qualityWeights[b[0]]! : 1.0;
      return wb > wa ? b : a;
    });
    const w =
      best[0] < qualityWeights.length ? qualityWeights[best[0]]! : 1.0;
    // Rust's f64::min (and Python's min) return 1.0 for a NaN product, where
    // Math.min would return NaN.
    const scaled = 0.7 * w;
    const conf = scaled < 1.0 ? scaled : 1.0;
    return { value: best[2], confidence: conf, sourceIndex: best[0] };
  }

  return { value: longest[0]![2], confidence: 0.7, sourceIndex: longest[0]![0] };
}

/**
 * survivorship-core's `majority_vote`, over the same equality the kernel path
 * codes values with (SameValueZero: NaN equals NaN, -0 equals +0). Unweighted,
 * the most frequent value wins at `count / n`; weighted, the heaviest weight sum
 * wins at `winner / total` (0 when the total is not positive). Ties go to the
 * first-seen value, and a comparison that is false (a NaN tally) never displaces
 * the current best, as the core's `first_max_idx` does. The winner is the
 * winning value's FIRST member, and its value is that member's own value (so a
 * -0 stays -0; a `Map` key would have normalized it to +0).
 */
function _majorityVote(
  nonNull: [number, unknown][],
  qualityWeights?: readonly number[],
): MergeFieldResult {
  // value -> [first member's position in nonNull, tally], in first-seen order.
  const tally = new Map<unknown, [number, number]>();
  for (let p = 0; p < nonNull.length; p++) {
    const [i, v] = nonNull[p]!;
    const add = qualityWeights
      ? i < qualityWeights.length
        ? qualityWeights[i]!
        : 1.0
      : 1;
    const t = tally.get(v);
    if (t === undefined) tally.set(v, [p, add]);
    else t[1] += add;
  }

  let best: [number, number] | undefined;
  let total = 0;
  for (const t of tally.values()) {
    if (best === undefined || t[1] > best[1]) best = t;
    total += t[1];
  }
  const [winner, score] = best!;
  const confidence = qualityWeights
    ? total > 0
      ? score / total
      : 0.0
    : score / nonNull.length;
  const [sourceIndex, value] = nonNull[winner]!;
  return { value, confidence, sourceIndex };
}

function _sourcePriority(
  values: readonly unknown[],
  rule: GoldenFieldRule,
  sources?: readonly string[],
): MergeFieldResult {
  if (!sources) {
    throw new Error("source_priority strategy requires sources list");
  }

  const sourceVal = new Map<string, unknown>();
  const sourceIdx = new Map<string, number>();

  for (let i = 0; i < sources.length; i++) {
    const src = sources[i]!;
    if (!sourceVal.has(src)) {
      sourceVal.set(src, values[i]);
      sourceIdx.set(src, i);
    }
  }

  const priority = rule.sourcePriority ?? [];
  for (let idx = 0; idx < priority.length; idx++) {
    const src = priority[idx]!;
    const val = sourceVal.get(src);
    if (val != null) {
      const conf = Math.max(0.1, 1.0 - idx * 0.1);
      return { value: val, confidence: conf, sourceIndex: sourceIdx.get(src)! };
    }
  }

  // Fallback: no match in priority list
  return { value: null, confidence: 0.0, sourceIndex: null };
}

function _mostRecent(
  values: readonly unknown[],
  dates?: readonly unknown[],
): MergeFieldResult {
  if (!dates) {
    throw new Error("most_recent strategy requires dates list");
  }

  const indexed: [number, unknown, unknown][] = [];
  for (let i = 0; i < values.length; i++) {
    if (values[i] != null && dates[i] != null) {
      indexed.push([i, dates[i], values[i]]);
    }
  }

  if (indexed.length === 0) {
    return { value: null, confidence: 0.0, sourceIndex: null };
  }

  // Sort by date descending (works for ISO strings and numbers)
  indexed.sort((a, b) => {
    if (a[1]! > b[1]!) return -1;
    if (a[1]! < b[1]!) return 1;
    return 0;
  });

  const topDate = indexed[0]![1];
  const tied = indexed.filter(([, d]) => d === topDate);
  const conf = tied.length === 1 ? 1.0 : 0.5;

  return { value: indexed[0]![2], confidence: conf, sourceIndex: indexed[0]![0] };
}

function _firstNonNull(
  nonNull: [number, unknown][],
  qualityWeights?: readonly number[],
): MergeFieldResult {
  if (qualityWeights) {
    // Pick the non-null value with the highest quality weight
    let bestIdx = nonNull[0]![0];
    let bestVal = nonNull[0]![1];
    let bestWeight =
      nonNull[0]![0] < qualityWeights.length
        ? qualityWeights[nonNull[0]![0]]!
        : 1.0;

    for (let i = 1; i < nonNull.length; i++) {
      const [idx, val] = nonNull[i]!;
      const w = idx < qualityWeights.length ? qualityWeights[idx]! : 1.0;
      if (w > bestWeight) {
        bestWeight = w;
        bestIdx = idx;
        bestVal = val;
      }
    }

    return { value: bestVal, confidence: 0.6, sourceIndex: bestIdx };
  }

  return { value: nonNull[0]![1], confidence: 0.6, sourceIndex: nonNull[0]![0] };
}

// ---------------------------------------------------------------------------
// GoldenRecord
// ---------------------------------------------------------------------------

export interface GoldenRecord {
  readonly fields: Readonly<Record<string, { value: unknown; confidence: number }>>;
  readonly goldenConfidence: number;
}

// ---------------------------------------------------------------------------
// buildGoldenRecord
// ---------------------------------------------------------------------------

/**
 * Build a golden record from cluster rows.
 *
 * @param clusterRows - Array of row objects belonging to one cluster.
 * @param rules - Golden rules config with default strategy and field rules.
 * @param qualityScores - Optional map of `"rowId:column"` -> quality score.
 */
export function buildGoldenRecord(
  clusterRows: readonly Row[],
  rules: GoldenRulesConfig,
  qualityScores?: ReadonlyMap<string, number>,
): GoldenRecord {
  if (clusterRows.length === 0) {
    return { fields: {}, goldenConfidence: 0.0 };
  }

  // Collect all column names
  const columns = new Set<string>();
  for (const row of clusterRows) {
    for (const col of Object.keys(row)) {
      columns.add(col);
    }
  }

  const rowIds: number[] = clusterRows.map(
    (r) => (r.__row_id__ as number) ?? 0,
  );

  const fields: Record<string, { value: unknown; confidence: number }> = {};
  const confidences: number[] = [];

  for (const col of columns) {
    if (isInternal(col)) continue;

    const values = clusterRows.map((r) => r[col] ?? null);

    // Look up field rule or use default
    const fieldRule: GoldenFieldRule =
      rules.fieldRules[col] ?? { strategy: rules.defaultStrategy as GoldenFieldRule["strategy"] };

    // Gather optional lists
    let sources: string[] | undefined;
    let dates: unknown[] | undefined;
    let weights: number[] | undefined;

    if (fieldRule.strategy === "source_priority") {
      sources = clusterRows.map((r) => String(r.__source__ ?? ""));
    }
    if (fieldRule.strategy === "most_recent" && fieldRule.dateColumn) {
      dates = clusterRows.map((r) => r[fieldRule.dateColumn!] ?? null);
    }
    if (qualityScores) {
      weights = rowIds.map((rid) => qualityScores.get(`${rid}:${col}`) ?? 1.0);
    }

    const mergeOpts: MergeFieldOptions = {
      ...(sources !== undefined && { sources }),
      ...(dates !== undefined && { dates }),
      ...(weights !== undefined && { qualityWeights: weights }),
    };
    const result = mergeField(values, fieldRule, mergeOpts);
    fields[col] = { value: result.value, confidence: result.confidence };
    confidences.push(result.confidence);
  }

  const goldenConfidence =
    confidences.length > 0
      ? confidences.reduce((a, b) => a + b, 0) / confidences.length
      : 0.0;

  return { fields, goldenConfidence };
}

// ---------------------------------------------------------------------------
// buildGoldenRecordWithProvenance
// ---------------------------------------------------------------------------

export interface GoldenRecordWithProvenanceResult {
  readonly goldenRecords: readonly (Row & {
    __cluster_id__: number;
    __golden_confidence__: number;
  })[];
  readonly provenance: readonly ClusterProvenance[];
}

/**
 * Build golden records with full field-level provenance tracking.
 *
 * @param allRows - All rows with `__cluster_id__` and `__row_id__` columns.
 * @param rules - Golden rules config.
 * @param clusters - Cluster map from buildClusters.
 * @param qualityScores - Optional `"rowId:column"` -> quality score map.
 */
export function buildGoldenRecordWithProvenance(
  allRows: readonly Row[],
  rules: GoldenRulesConfig,
  clusters: ReadonlyMap<number, ClusterInfo>,
  qualityScores?: ReadonlyMap<string, number>,
): GoldenRecordWithProvenanceResult {
  // Group rows by cluster ID
  const clusterDfs = new Map<number, Row[]>();
  for (const row of allRows) {
    const cid = (row.__cluster_id__ as number) ?? 1;
    let arr = clusterDfs.get(cid);
    if (!arr) {
      arr = [];
      clusterDfs.set(cid, arr);
    }
    arr.push(row);
  }

  const clusterIds = [...clusterDfs.keys()].sort((a, b) => a - b);
  const goldenRecords: (Row & {
    __cluster_id__: number;
    __golden_confidence__: number;
  })[] = [];
  const provenanceList: ClusterProvenance[] = [];

  for (const cid of clusterIds) {
    const clusterRows = clusterDfs.get(cid)!;
    const cinfo = clusters.get(cid);
    const rowIds = clusterRows.map(
      (r) => (r.__row_id__ as number) ?? 0,
    );

    // Collect columns
    const columns = new Set<string>();
    for (const row of clusterRows) {
      for (const col of Object.keys(row)) {
        columns.add(col);
      }
    }

    const fieldProvenance: Record<string, FieldProvenance> = {};
    const goldenRow: Record<string, unknown> = { __cluster_id__: cid };
    const confidences: number[] = [];

    for (const col of columns) {
      if (isInternal(col)) continue;

      const values = clusterRows.map((r) => r[col] ?? null);

      const fieldRule: GoldenFieldRule =
        rules.fieldRules[col] ?? { strategy: rules.defaultStrategy as GoldenFieldRule["strategy"] };

      let sources: string[] | undefined;
      let dates: unknown[] | undefined;
      let weights: number[] | undefined;

      if (fieldRule.strategy === "source_priority") {
        sources = clusterRows.map((r) => String(r.__source__ ?? ""));
      }
      if (fieldRule.strategy === "most_recent" && fieldRule.dateColumn) {
        dates = clusterRows.map((r) => r[fieldRule.dateColumn!] ?? null);
      }
      if (qualityScores) {
        weights = rowIds.map(
          (rid) => qualityScores.get(`${rid}:${col}`) ?? 1.0,
        );
      }

      const mergeOpts: MergeFieldOptions = {
        ...(sources !== undefined && { sources }),
        ...(dates !== undefined && { dates }),
        ...(weights !== undefined && { qualityWeights: weights }),
      };
      const result = mergeField(values, fieldRule, mergeOpts);
      confidences.push(result.confidence);

      const sourceRowId =
        result.sourceIndex != null && result.sourceIndex < rowIds.length
          ? rowIds[result.sourceIndex]!
          : rowIds[0]!;

      const candidates = rowIds.map((rid, idx) => {
        const q = qualityScores
          ? (qualityScores.get(`${rid}:${col}`) ?? 1.0)
          : 1.0;
        return { row_id: rid, value: values[idx], quality: q };
      });

      fieldProvenance[col] = {
        value: result.value,
        sourceRowId,
        strategy: fieldRule.strategy,
        confidence: result.confidence,
        candidates,
      };

      goldenRow[col] = result.value;
    }

    const goldenConfidence =
      confidences.length > 0
        ? confidences.reduce((a, b) => a + b, 0) / confidences.length
        : 0.0;

    goldenRow.__golden_confidence__ = goldenConfidence;

    goldenRecords.push(
      goldenRow as Row & {
        __cluster_id__: number;
        __golden_confidence__: number;
      },
    );

    provenanceList.push({
      clusterId: cid,
      clusterQuality: cinfo?.clusterQuality ?? "strong",
      clusterConfidence: cinfo?.confidence ?? 0.0,
      fields: fieldProvenance,
    });
  }

  return { goldenRecords, provenance: provenanceList };
}
