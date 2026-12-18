/**
 * autoconfigNegativeEvidenceCore.ts — the negative-evidence gate (migration M8).
 * Edge-safe: no `node:` imports.
 *
 * Which identity-prior columns auto-config promotes to negative evidence on
 * each weighted and exact matchkey is owned by `autoconfig-core`
 * (`src/negative_evidence.rs`, `decide_negative_evidence`). With the wasm
 * backend registered (`enableAutoconfigWasm()`) the decision runs in the core;
 * otherwise `decideNegativeEvidencePure` runs, a direct port of the Rust. Both
 * are pinned to the pure-Python reference by the core's golden vectors
 * (`tests/parity/autoconfig-negative-evidence-core.parity.test.ts`).
 *
 * The host measures, the core decides. Two facts read the rows and cross as a
 * `need` round-trip, asked only for the columns that reach them:
 *
 * - the cardinality ratio, `n_unique / n_rows` with nulls counted as ONE value
 *   (Polars `n_unique`; `null` when the rows lack the column);
 * - the numeric-id flag: the first 1,000 values are all whole numbers or digit
 *   strings (`_looks_like_numeric_id`).
 *
 * FD confidence (Python's `fd_identity_scores`, off by default behind
 * `GOLDENMATCH_FD_NEGATIVE_EVIDENCE`) has no TS measurement, so TS sends none:
 * the same input Python sends with the flag off.
 */
import type {
  GoldenMatchConfig,
  MatchkeyConfig,
  NegativeEvidenceField,
  Row,
} from "./types.js";
import { getMatchkeys } from "./types.js";
import type { ColumnPrior } from "./complexityProfile.js";
import { getAutoconfigWasmBackend } from "./autoconfigWasmBackend.js";

// ---------------------------------------------------------------------------
// Wire types (the core's `NeInput` / `NeOutput`, snake_case)
// ---------------------------------------------------------------------------

export interface NeFieldRef {
  field: string | null;
}
export interface NeMatchkey {
  name: string;
  type: string;
  fields: NeFieldRef[];
  negative_evidence: NeFieldRef[] | null;
  threshold: number | null;
}
export interface NeColumn {
  name: string;
  identity_score: number;
  fd_confidence: number;
}
export interface NeInput {
  n_rows: number;
  full_frame: boolean;
  matchkeys: NeMatchkey[];
  /** Any blocking config: only `keys[*].fields` is read. */
  blocking: { keys?: readonly { fields?: readonly string[] | null }[] | null } | null;
  columns: NeColumn[];
  cardinality: Record<string, number | null>;
  numeric_id: Record<string, boolean>;
}
export interface NeFieldOut {
  field: string;
  transforms: string[];
  scorer: string;
  threshold: number;
  penalty: number;
}
export interface NeMatchkeyOut {
  name: string;
  walked: boolean;
  add: NeFieldOut[];
  threshold: number | null;
  row_keys: string[];
}
export type NeOutput =
  | { kind: "need"; cardinality: string[]; numeric_id: string[] }
  | { kind: "decided"; unchanged: boolean; matchkeys: NeMatchkeyOut[] };

/** Kernel calls made in this process (the parity test asserts they move). */
export const negativeEvidenceCoreCalls = { decideNegativeEvidence: 0 };

export function resetNegativeEvidenceCoreCalls(): void {
  negativeEvidenceCoreCalls.decideNegativeEvidence = 0;
}

// ---------------------------------------------------------------------------
// Pure-TS port of `decide_negative_evidence` (transcribed from the Rust)
// ---------------------------------------------------------------------------

const IDENTITY_SCORE_THRESHOLD = 0.75;
const CARDINALITY_THRESHOLD = 0.5;
const DEFAULT_THRESHOLD = 0.4;
const DEFAULT_PENALTY = 0.3;
const FD_ANCHOR_THRESHOLD = 0.95;
const EXACT_DEFAULT_THRESHOLD = 0.5;

/** `pick_ne_scorer`: name-keyed. */
export function pickNeScorer(column: string): { transforms: string[]; scorer: string } {
  const n = column.toLowerCase();
  if (n.includes("phone")) return { transforms: ["digits_only"], scorer: "exact" };
  if (n.includes("email") || n.includes("address") || n.includes("addr")) {
    return { transforms: [], scorer: "token_sort" };
  }
  return { transforms: [], scorer: "ensemble" };
}

const inFields = (col: string, fields: readonly NeFieldRef[]) =>
  fields.some((f) => f.field === col);

function inBlocking(col: string, blocking: NeInput["blocking"]): boolean {
  if (!blocking) return false;
  return (blocking.keys ?? []).some((k) => (k.fields ?? []).includes(col));
}

/** Python `round(x, 4)` (no exact binary ties exist at 4 places). */
const round4 = (x: number) => Number(x.toFixed(4));

const has = (o: object, k: string) => Object.prototype.hasOwnProperty.call(o, k);

export function decideNegativeEvidencePure(input: NeInput): NeOutput {
  if (input.n_rows === 0 || input.columns.length === 0) {
    return { kind: "decided", unchanged: true, matchkeys: [] };
  }
  const exactAnchor = (col: string) =>
    input.matchkeys.some((mk) => mk.type === "exact" && inFields(col, mk.fields));
  const needCard: string[] = [];
  const needNum: string[] = [];
  const out: NeMatchkeyOut[] = [];

  for (const mk of input.matchkeys) {
    if (mk.type !== "weighted" && mk.type !== "exact") {
      out.push({ name: mk.name, walked: false, add: [], threshold: mk.threshold, row_keys: [] });
      continue;
    }
    const existing = mk.negative_evidence ?? [];
    const existingNames = new Set(existing.map((n) => n.field));
    const add: NeFieldOut[] = [];
    const rowKeys: string[] = [];
    for (const c of input.columns) {
      const col = c.name;
      if (existingNames.has(col)) continue;
      const viaFd =
        c.identity_score < IDENTITY_SCORE_THRESHOLD && c.fd_confidence >= FD_ANCHOR_THRESHOLD;
      if (c.identity_score < IDENTITY_SCORE_THRESHOLD && !viaFd) continue;
      if (mk.type === "weighted" && !exactAnchor(col)) continue;
      if (inFields(col, mk.fields)) continue;
      if (inBlocking(col, input.blocking)) continue;
      if (!has(input.cardinality, col)) {
        if (!needCard.includes(col)) needCard.push(col);
        continue;
      }
      const ratio = input.cardinality[col];
      if (ratio === null || ratio === undefined) continue;
      if (ratio < CARDINALITY_THRESHOLD) continue;
      const picked = pickNeScorer(col);
      let scorer = picked.scorer;
      const generic = scorer === "ensemble" && picked.transforms.length === 0;
      if (input.full_frame && ratio >= 1.0 && generic) {
        rowKeys.push(col);
        continue;
      }
      if (generic) {
        if (!has(input.numeric_id, col)) {
          if (!needNum.includes(col)) needNum.push(col);
          continue;
        }
        if (input.numeric_id[col]) scorer = "exact";
      }
      add.push({
        field: col,
        transforms: picked.transforms,
        scorer,
        threshold: DEFAULT_THRESHOLD,
        penalty: viaFd ? round4(DEFAULT_PENALTY * c.fd_confidence) : DEFAULT_PENALTY,
      });
    }
    let threshold = mk.threshold;
    if (
      mk.type === "exact" &&
      existing.length + add.length > existingNames.size &&
      threshold === null
    ) {
      threshold = EXACT_DEFAULT_THRESHOLD;
    }
    out.push({ name: mk.name, walked: true, add, threshold, row_keys: rowKeys });
  }
  if (needCard.length > 0 || needNum.length > 0) {
    return { kind: "need", cardinality: needCard, numeric_id: needNum };
  }
  return { kind: "decided", unchanged: false, matchkeys: out };
}

/**
 * One call of the decision: through the wasm core when the backend is
 * registered (and carries the M8 entry), else the pure-TS port.
 */
export function decideNegativeEvidence(input: NeInput): NeOutput {
  const backend = getAutoconfigWasmBackend();
  const finite =
    input.columns.every((c) => Number.isFinite(c.identity_score) && Number.isFinite(c.fd_confidence)) &&
    input.matchkeys.every((m) => m.threshold === null || Number.isFinite(m.threshold));
  if (backend?.decideNegativeEvidenceJson && finite) {
    negativeEvidenceCoreCalls.decideNegativeEvidence += 1;
    return JSON.parse(backend.decideNegativeEvidenceJson(JSON.stringify(input))) as NeOutput;
  }
  return decideNegativeEvidencePure(input);
}

// ---------------------------------------------------------------------------
// Host measurements (read the rows)
// ---------------------------------------------------------------------------

/** `n_unique / n_rows` with nulls as one value; `null` when no row has the column. */
export function neCardinality(rows: readonly Row[], columns: ReadonlySet<string>, col: string): number | null {
  if (!columns.has(col)) return null;
  const seen = new Set<string>();
  let sawNull = false;
  for (const r of rows) {
    const v = (r as Record<string, unknown>)[col];
    if (v === null || v === undefined) sawNull = true;
    else seen.add(typeof v === "string" ? `s:${v}` : `${typeof v}:${String(v)}`);
  }
  return (seen.size + (sawNull ? 1 : 0)) / Math.max(1, rows.length);
}

const NUMERIC_ID_SAMPLE = 1000;
const DIGITS = /^\p{Nd}+$/u;

/** `_looks_like_numeric_id`: the head holds only whole numbers or digit strings. */
export function looksLikeNumericId(rows: readonly Row[], col: string): boolean {
  let seen = false;
  const n = Math.min(rows.length, NUMERIC_ID_SAMPLE);
  for (let i = 0; i < n; i++) {
    const v = (rows[i] as Record<string, unknown>)[col];
    if (v === null || v === undefined) continue;
    if (typeof v === "boolean") return false;
    if (typeof v === "bigint" || (typeof v === "number" && Number.isInteger(v))) {
      seen = true;
      continue;
    }
    if (typeof v === "string" && DIGITS.test(v.trim())) {
      seen = true;
      continue;
    }
    return false;
  }
  return seen;
}

// ---------------------------------------------------------------------------
// Host entry: build the input, answer the needs, apply the decision
// ---------------------------------------------------------------------------

function toNeMatchkey(mk: MatchkeyConfig): NeMatchkey {
  const m = mk as MatchkeyConfig & {
    negativeEvidence?: readonly NegativeEvidenceField[];
    threshold?: number;
  };
  return {
    name: mk.name,
    type: mk.type,
    fields: mk.fields.map((f) => ({ field: (f as { field?: string }).field ?? null })),
    negative_evidence: m.negativeEvidence ? m.negativeEvidence.map((n) => ({ field: n.field })) : null,
    threshold: m.threshold ?? null,
  };
}

const MAX_ROUNDS = 4;

export interface PromoteNegativeEvidenceOptions {
  /** The rows are the full frame (the row-key gate applies). Default true. */
  readonly fullFrame?: boolean;
}

/** `promote_negative_evidence`: the gate from the core, applied to `config`. */
export function promoteNegativeEvidenceCore(
  config: GoldenMatchConfig,
  rows: readonly Row[],
  columnPriors: Readonly<Record<string, ColumnPrior>>,
  opts: PromoteNegativeEvidenceOptions = {},
): GoldenMatchConfig {
  const matchkeys = getMatchkeys(config);
  const columns = new Set<string>();
  for (const r of rows) for (const k of Object.keys(r as object)) columns.add(k);
  const input: NeInput = {
    n_rows: rows.length,
    full_frame: opts.fullFrame ?? true,
    matchkeys: matchkeys.map(toNeMatchkey),
    blocking: config.blocking ?? null,
    columns: Object.entries(columnPriors).map(([name, p]) => ({
      name,
      identity_score: p.identityScore,
      fd_confidence: 0,
    })),
    cardinality: {},
    numeric_id: {},
  };
  let out = decideNegativeEvidence(input);
  for (let round = 1; out.kind === "need"; round++) {
    if (round >= MAX_ROUNDS) throw new Error("decideNegativeEvidence did not converge");
    for (const c of out.cardinality) input.cardinality[c] = neCardinality(rows, columns, c);
    for (const c of out.numeric_id) input.numeric_id[c] = looksLikeNumericId(rows, c);
    out = decideNegativeEvidence(input);
  }
  if (out.unchanged) return config;

  const decided = out.matchkeys;
  const next = matchkeys.map((mk, i): MatchkeyConfig => {
    const d = decided[i]!;
    if (!d.walked) return mk;
    const m = mk as MatchkeyConfig & { negativeEvidence?: readonly NegativeEvidenceField[] };
    const merged: NegativeEvidenceField[] = [...(m.negativeEvidence ?? []), ...d.add];
    const { negativeEvidence: _drop, ...rest } = m;
    const updated: Record<string, unknown> = { ...rest };
    if (merged.length > 0) updated["negativeEvidence"] = merged;
    if (d.threshold !== null) updated["threshold"] = d.threshold;
    return updated as unknown as MatchkeyConfig;
  });
  // Write back under the key the caller used (`matchkeys` / `matchSettings`).
  if (config.matchkeys !== undefined) return { ...config, matchkeys: next };
  if (config.matchSettings !== undefined) return { ...config, matchSettings: next };
  return { ...config, matchkeys: next };
}
