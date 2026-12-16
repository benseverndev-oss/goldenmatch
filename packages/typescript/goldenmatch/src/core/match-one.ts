/**
 * match-one.ts — Single-record matching primitive.
 * Edge-safe: no Node.js imports, pure TypeScript only.
 *
 * Ports goldenmatch/core/match_one.py.
 */

import type { Row, MatchkeyConfig, MatchkeyField } from "./types.js";
import { scorePair, scoreField, asString } from "./scorer.js";
import { applyTransforms } from "./transforms.js";
import { getScorerBackend, WASM_COVERED_SCORERS, type ScorerBackend } from "./wasm/backend.js";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface MatchOneHit {
  readonly rowId: number;
  readonly score: number;
}

// ---------------------------------------------------------------------------
// matchOne
// ---------------------------------------------------------------------------

/**
 * Match a single record against a dataset using a weighted matchkey.
 *
 * Threshold defaults to 0 (return everything). For exact matchkeys use
 * {@link findExactMatchesOne}.
 *
 * Returns hits sorted by descending score. Rows are expected to carry
 * `__row_id__`.
 */
export function matchOne(
  record: Row,
  rows: readonly Row[],
  mk: MatchkeyConfig,
): readonly MatchOneHit[] {
  // Exact matchkeys require perfect match (score 1.0).
  const threshold = mk.type === "exact" ? 1.0 : (mk.threshold ?? 0);
  const backend = getScorerBackend();
  const scores =
    backend?.scorePairs !== undefined && rows.length > 0
      ? batchedScores(record, rows, mk.fields, backend)
      : rows.map((row) => scorePair(record, row, mk.fields));
  const matches: MatchOneHit[] = [];
  for (let k = 0; k < rows.length; k++) {
    const score = scores[k]!;
    if (score >= threshold) {
      matches.push({ rowId: rows[k]!["__row_id__"] as number, score });
    }
  }
  matches.sort((a, b) => b.score - a.score);
  return matches;
}

/**
 * `scorePair(record, row, fields)` for every row, with each covered field
 * scored as ONE kernel batch (probe vs all non-null candidates) instead of one
 * boundary crossing per pair. Same weighted aggregation as `scorePair`: a field
 * whose value is null on either side drops out of that row's weight.
 * Measured 2026-12-16 (3 fields, 5 fresh processes, kernel compiled): 2.6x /
 * 2.6x / 1.9x faster than the per-pair loop at 100 / 1k / 10k candidates.
 * Scoring the probe and the candidates as one NxN `scoreMatrix` block was 35x
 * SLOWER at 1k (it scores every candidate pair too), so it is not used here.
 */
function batchedScores(
  record: Row,
  rows: readonly Row[],
  fields: readonly MatchkeyField[],
  backend: ScorerBackend,
): number[] {
  const n = rows.length;
  const weighted = new Float64Array(n);
  const weights = new Float64Array(n);
  for (const f of fields) {
    const probe = applyTransforms(asString(record[f.field]), f.transforms);
    if (probe === null) continue;
    const covered = WASM_COVERED_SCORERS.has(f.scorer);
    const idx: number[] = [];
    const vals: string[] = [];
    for (let k = 0; k < n; k++) {
      const v = applyTransforms(asString(rows[k]![f.field]), f.transforms);
      if (v === null) continue;
      if (covered) {
        idx.push(k);
        vals.push(v);
      } else {
        const s = scoreField(probe, v, f.scorer);
        if (s !== null) {
          weighted[k]! += s * f.weight;
          weights[k]! += f.weight;
        }
      }
    }
    if (idx.length === 0) continue;
    const out = backend.scorePairs!(new Array<string>(idx.length).fill(probe), vals, f.scorer);
    for (let t = 0; t < idx.length; t++) {
      const k = idx[t]!;
      weighted[k]! += out[t]! * f.weight;
      weights[k]! += f.weight;
    }
  }
  const scores = new Array<number>(n);
  for (let k = 0; k < n; k++) scores[k] = weights[k] === 0 ? 0 : weighted[k]! / weights[k]!;
  return scores;
}

// ---------------------------------------------------------------------------
// findExactMatchesOne
// ---------------------------------------------------------------------------

/**
 * Find exact matches for a single record against a dataset.
 *
 * Builds the composite matchkey for the probe record, then scans the rows
 * and returns any that share the same composite key (score 1.0). Null
 * transformed fields disqualify the comparison.
 */
export function findExactMatchesOne(
  record: Row,
  rows: readonly Row[],
  mk: MatchkeyConfig,
): readonly MatchOneHit[] {
  // Build composite key for probe
  const probeParts: string[] = [];
  for (const f of mk.fields) {
    const t = applyTransforms(asString(record[f.field]), f.transforms);
    if (t === null) return [];
    probeParts.push(t);
  }
  const probeKey = probeParts.join("\x00");

  const hits: MatchOneHit[] = [];
  for (const row of rows) {
    const parts: string[] = [];
    let hasNull = false;
    for (const f of mk.fields) {
      const t = applyTransforms(asString(row[f.field]), f.transforms);
      if (t === null) {
        hasNull = true;
        break;
      }
      parts.push(t);
    }
    if (hasNull) continue;
    if (parts.join("\x00") === probeKey) {
      hits.push({ rowId: row["__row_id__"] as number, score: 1.0 });
    }
  }
  return hits;
}
