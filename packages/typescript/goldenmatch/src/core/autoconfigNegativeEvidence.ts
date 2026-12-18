/**
 * autoconfigNegativeEvidence.ts — v1.11 + v1.12 negative evidence port.
 *
 * Mirrors ``packages/python/goldenmatch/goldenmatch/core/autoconfig_negative_evidence.py``
 * plus the two helpers from ``core/scorer.py``:
 *
 * - ``applyNegativeEvidence`` — compute disagreement penalty for a pair on a
 *   matchkey with ``negativeEvidence`` set (v1.11).
 * - ``applyNegativeEvidenceToExactPairs`` — Path Y post-filter for exact
 *   matches (v1.12). Subtracts penalties from the binary 1.0 emit; pairs
 *   whose adjusted score falls below the matchkey threshold are dropped.
 * - ``promoteNegativeEvidence`` — eager rule that walks BOTH weighted and
 *   exact matchkeys (v1.12 change), populating NE fields from identity-prior
 *   columns. The v1.11 `_is_exact_matchkey_field` gate is selectively
 *   applied (only on the weighted branch — see Python note).
 *
 * Edge-safe: no `node:` imports.
 */

import type {
  GoldenMatchConfig,
  MatchkeyConfig,
  ExactMatchkey,
  WeightedMatchkey,
  ProbabilisticMatchkey,
  NegativeEvidenceField,
  Row,
} from "./types.js";
import { getMatchkeys } from "./types.js";
import type { ColumnPrior } from "./complexityProfile.js";
import { applyTransforms } from "./transforms.js";
import { scoreField, asString } from "./scorer.js";
import {
  promoteNegativeEvidenceCore,
  type PromoteNegativeEvidenceOptions,
} from "./autoconfigNegativeEvidenceCore.js";

// ---------------------------------------------------------------------------
// Scorer picker (mirrors Python _pick_scorer_for_column — name-keyed, since
// Polars dtype names don't match the ColumnType vocabulary)
// ---------------------------------------------------------------------------

/**
 * Pick (transforms, scorer) tuple for negative-evidence on a column.
 * Name-keyed: substring-matches col name. The col_type branch is reserved
 * for future callers that pass a typed string ("email", "phone", etc.).
 * Default: ([], "ensemble").
 */
export function pickScorerForColumn(
  colName: string,
  colType = "",
): { transforms: string[]; scorer: string } {
  const nameLower = colName.toLowerCase();
  const typeLower = (colType ?? "").toLowerCase();

  if (nameLower.includes("phone") || typeLower === "phone") {
    return { transforms: ["digits_only"], scorer: "exact" };
  }
  if (nameLower.includes("email") || typeLower === "email") {
    return { transforms: [], scorer: "token_sort" };
  }
  if (
    nameLower.includes("address") ||
    nameLower.includes("addr") ||
    typeLower === "address"
  ) {
    return { transforms: [], scorer: "token_sort" };
  }
  if (typeLower === "date" || typeLower === "datetime") {
    return { transforms: [], scorer: "exact" };
  }
  return { transforms: [], scorer: "ensemble" };
}

// ---------------------------------------------------------------------------
// applyNegativeEvidence (per-pair penalty; weighted matchkey scoring loop)
// ---------------------------------------------------------------------------

/**
 * Compute the total negative-evidence penalty for a pair on a matchkey.
 * Returns the sum of penalties for NE fields whose similarity score falls
 * below the field's threshold. Returns 0 when matchkey has no NE list.
 *
 * The caller subtracts the result from the positive score:
 *     finalScore = max(0, positiveScore - penalty)
 */
export function applyNegativeEvidence(
  matchkey: MatchkeyConfig,
  rowA: Row,
  rowB: Row,
): number {
  const ne = getNegativeEvidence(matchkey);
  if (!ne || ne.length === 0) return 0;

  let total = 0;
  for (const f of ne) {
    const rawA = asString((rowA as Record<string, unknown>)[f.field]);
    const rawB = asString((rowB as Record<string, unknown>)[f.field]);
    const valA = applyTransforms(rawA, f.transforms);
    const valB = applyTransforms(rawB, f.transforms);
    let sim: number | null;
    try {
      sim = scoreField(valA, valB, f.scorer);
    } catch {
      // Unknown scorer → skip defensively (Python parity)
      continue;
    }
    if (sim === null) continue;
    // The loader validation matrix guarantees `penalty` is set on
    // weighted/exact NE (this function's only callers). `?? 0` covers
    // hand-built configs that bypassed the loader — previously such a
    // penalty-less entry would have produced NaN via `total += undefined`;
    // the load-time matrix closes that window for parsed configs.
    if (sim < f.threshold) total += f.penalty ?? 0;
  }
  return total;
}

// ---------------------------------------------------------------------------
// applyNegativeEvidenceToExactPairs (v1.12 Path Y post-filter)
// ---------------------------------------------------------------------------

export interface ExactPair {
  readonly idA: number;
  readonly idB: number;
  readonly score: number;
}

/**
 * v1.12 Path Y: filter exact-matchkey pairs by NE disagreement penalty.
 *
 * Input ``pairs`` is the output of ``findExactMatches`` (score 1.0 per pair,
 * pair shares the matchkey value). For each pair, subtract NE penalties.
 * Emit only pairs whose adjusted score meets the matchkey threshold
 * (default 0.5 when NE is set but ``threshold`` is undefined).
 *
 * Returns pairs unchanged when matchkey has no NE (preserves binary
 * 1.0/0.0 behavior).
 */
export function applyNegativeEvidenceToExactPairs<P extends ExactPair>(
  pairs: readonly P[],
  matchkey: MatchkeyConfig,
  allRows: readonly Row[],
): P[] {
  const ne = getNegativeEvidence(matchkey);
  if (!ne || ne.length === 0) return [...pairs];
  const threshold = exactThresholdForNe(matchkey);

  // Build row_id -> row lookup
  const lookup = new Map<number, Row>();
  for (const r of allRows) {
    const rid = (r as Record<string, unknown>)["__row_id__"] as number | undefined;
    if (rid !== undefined) lookup.set(rid, r);
  }

  const out: P[] = [];
  for (const p of pairs) {
    const rowA = lookup.get(p.idA);
    const rowB = lookup.get(p.idB);
    if (rowA === undefined || rowB === undefined) continue;
    const penalty = applyNegativeEvidence(matchkey, rowA, rowB);
    const finalScore = Math.max(0, 1.0 - penalty);
    if (finalScore >= threshold) {
      out.push({ ...p, score: finalScore });
    }
  }
  return out;
}

// ---------------------------------------------------------------------------
// promoteNegativeEvidence (eager rule, controller pre-iteration pass)
// ---------------------------------------------------------------------------

/**
 * Add NE fields to weighted AND exact matchkeys (v1.12) based on column
 * priors. Probabilistic matchkeys are skipped. Returns a new config; does
 * not mutate input. No-op when rows, column priors or matchkeys are empty.
 *
 * M8: the gate is decided by `autoconfig-core` (`decide_negative_evidence`),
 * through autoconfig-wasm when its backend is registered, else the pure-TS
 * port in `autoconfigNegativeEvidenceCore.ts`. Per column and matchkey:
 * identity score >= 0.75; weighted keys also need the column to back an exact
 * matchkey; not one of the matchkey's fields; not in a blocking key;
 * cardinality ratio >= 0.5 (nulls count as one value); a generic column unique
 * on every row is a row key and is skipped (#2986); a generic column of whole
 * numbers compares `exact` (#3012). An exact matchkey that gains negative
 * evidence with no threshold gets 0.5.
 */
export function promoteNegativeEvidence(
  config: GoldenMatchConfig,
  rows: readonly Row[],
  columnPriors: Readonly<Record<string, ColumnPrior>>,
  opts: PromoteNegativeEvidenceOptions = {},
): GoldenMatchConfig {
  if (rows.length === 0) return config;
  if (Object.keys(columnPriors).length === 0) return config;
  if (getMatchkeys(config).length === 0) return config;
  return promoteNegativeEvidenceCore(config, rows, columnPriors, opts);
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function getNegativeEvidence(
  mk: MatchkeyConfig,
): readonly NegativeEvidenceField[] | undefined {
  if (mk.type === "weighted") return (mk as WeightedMatchkey).negativeEvidence;
  if (mk.type === "exact") return (mk as ExactMatchkey).negativeEvidence;
  if (mk.type === "probabilistic")
    return (mk as ProbabilisticMatchkey).negativeEvidence;
  return undefined;
}

function exactThresholdForNe(mk: MatchkeyConfig): number {
  if (mk.type === "exact") {
    const t = (mk as ExactMatchkey).threshold;
    return t ?? 0.5;
  }
  if (mk.type === "weighted") return (mk as WeightedMatchkey).threshold;
  if (mk.type === "probabilistic") {
    return (mk as ProbabilisticMatchkey).threshold ?? 0.5;
  }
  return 0.5;
}
