// Pattern-type scorer — detects semantic types from sample values via regex.
// Mirrors infermap/scorers/pattern_type.py.
//
// All Python regexes are compatible with JS RegExp as-is: they use ^...$
// anchors with no multiline flag, so full-string matching is identical.
import type { FieldInfo, ScorerResult } from "../types.js";
import { makeScorerResult } from "../types.js";
import type { Scorer } from "./base.js";
import { getInfermapBackend } from "../wasm/backend.js";

/**
 * Ordered registry — iteration order matches insertion order, so earlier
 * entries take precedence on ambiguous samples. Matches the Python dict order.
 */
export const SEMANTIC_TYPES: Record<string, RegExp> = {
  email: /^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$/,
  uuid: /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/,
  date_iso: /^\d{4}-\d{2}-\d{2}$/,
  ip_v4: /^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$/,
  url: /^https?:\/\/[^\s]+$/,
  phone: /^[\+\d]?(\d[\s\-\.]?){7,14}\d$/,
  zip_us: /^\d{5}(-\d{4})?$/,
  currency: /^[\$\£\€]\s?\d[\d,]*(\.\d{1,2})?$/,
};

const cleanSamples = (samples: readonly string[]): string[] =>
  samples.filter((s) => s != null && String(s).trim() !== "");

/** Bitmask oracle: bit i set iff s matches SEMANTIC_TYPES[i] (insertion order).
 *  s is expected pre-stripped by the caller. Mirrors the Rust pattern_match_types. */
export function _matchTypesPure(s: string): number {
  let mask = 0;
  let i = 0;
  for (const pattern of Object.values(SEMANTIC_TYPES)) {
    if (pattern.test(s)) mask |= 1 << i;
    i++;
  }
  return mask;
}

function _matchTypesBatch(stripped: string[]): number[] {
  const backend = getInfermapBackend();
  return backend
    ? backend.patternMatchTypes(stripped)
    : stripped.map(_matchTypesPure);
}

// Per-sample-list mask cache. The scorer classifies BOTH fields of every
// (source, target) pair, so an M x N map asked for 2*M*N classifications of only
// M+N distinct sample lists; on the kernel path each one carried every sample
// across the wasm boundary (7200 crossings of 1000 strings at 60 x 60 columns,
// ~75% of the map wall). Keyed by the sampleValues array itself (FieldInfo
// treats it as immutable; map() builds fresh ones per call), so the masks are
// computed once per field per map. A WeakMap: nothing outlives the FieldInfo.
const _maskCache = new WeakMap<readonly string[], { masks: number[]; n: number }>();

function _fieldMasks(sampleValues: readonly string[]): { masks: number[]; n: number } {
  let hit = _maskCache.get(sampleValues);
  if (hit === undefined) {
    const samples = cleanSamples(sampleValues).map((s) => String(s).trim());
    hit = { masks: samples.length === 0 ? [] : _matchTypesBatch(samples), n: samples.length };
    _maskCache.set(sampleValues, hit);
  }
  return hit;
}

function classifyWithPct(
  field: FieldInfo,
  threshold = 0.6
): { type: string | null; pct: number } {
  const { masks, n } = _fieldMasks(field.sampleValues);
  if (n === 0) return { type: null, pct: 0 };
  const names = Object.keys(SEMANTIC_TYPES);
  let bestType: string | null = null;
  let bestPct = 0;
  for (let i = 0; i < names.length; i++) {
    let matches = 0;
    for (const m of masks) if (m & (1 << i)) matches++;
    const pct = matches / n;
    if (pct > bestPct) {
      bestPct = pct;
      bestType = names[i]!;
    }
  }
  if (bestType !== null && bestPct >= threshold) {
    return { type: bestType, pct: bestPct };
  }
  return { type: null, pct: 0 };
}

export function classifyField(
  field: FieldInfo,
  threshold = 0.6
): string | null {
  return classifyWithPct(field, threshold).type;
}

const pctStr = (p: number): string => `${Math.round(p * 100)}%`;

export class PatternTypeScorer implements Scorer {
  readonly name = "PatternTypeScorer";
  readonly weight = 0.7;

  score(source: FieldInfo, target: FieldInfo): ScorerResult | null {
    const srcSamples = cleanSamples(source.sampleValues);
    const tgtSamples = cleanSamples(target.sampleValues);

    if (srcSamples.length === 0 || tgtSamples.length === 0) return null;

    const { type: srcType, pct: srcPct } = classifyWithPct(source);
    const { type: tgtType, pct: tgtPct } = classifyWithPct(target);

    if (srcType === null && tgtType === null) {
      return makeScorerResult(
        0.0,
        "No semantic type detected in either field's samples"
      );
    }

    if (srcType !== tgtType) {
      return makeScorerResult(
        0.0,
        `Semantic type mismatch: source='${srcType ?? "None"}' vs target='${tgtType ?? "None"}'`
      );
    }

    const combined = Math.min(srcPct, tgtPct);
    return makeScorerResult(
      combined,
      `Both fields classified as '${srcType}' (src=${pctStr(srcPct)}, tgt=${pctStr(tgtPct)})`
    );
  }
}
