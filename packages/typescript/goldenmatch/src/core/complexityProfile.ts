/**
 * complexityProfile.ts — Stage-specific complexity sub-profiles + rollup.
 *
 * TS port of Python ``goldenmatch/core/complexity_profile.py`` (v1.7+v1.8).
 * Emitted by the auto-config controller and consumed by the refit policy /
 * rule table.
 *
 * Edge-safe: no `node:` imports.
 */

import type { Row } from "./types.js";
import { NOT_ROUTED, coreProfileHealth } from "./autoconfigRefitCore.js";

// ---------------------------------------------------------------------------
// Enums (Python parity: string-valued enums)
// ---------------------------------------------------------------------------

/** Health rollup. Matches Python ``HealthVerdict`` string values. */
export const HealthVerdict = {
  GREEN: "green",
  YELLOW: "yellow",
  RED: "red",
} as const;
export type HealthVerdict = (typeof HealthVerdict)[keyof typeof HealthVerdict];

/** Why the controller stopped iterating. Matches Python ``StopReason``. */
export const StopReason = {
  GREEN: "green",
  CONVERGED: "converged",
  BUDGET_ITERATIONS: "budget_iterations",
  BUDGET_TIME: "budget_time",
  POLICY_SATISFIED: "policy_satisfied",
  POLICY_NO_PROGRESS: "policy_no_progress",
  OSCILLATING: "oscillating",
  CANCELLED: "cancelled",
} as const;
export type StopReason = (typeof StopReason)[keyof typeof StopReason];

/** Python ``ColumnType`` literal. */
export type ColumnType =
  | "text"
  | "numeric"
  | "id-like"
  | "date"
  | "geo"
  | "phone"
  | "email"
  | "name"
  | "unknown";

// ---------------------------------------------------------------------------
// Indicator-related types (Wave 1 keeps only Wave-2/3 field shapes; populated
// lazily by Wave-2 indicator context).
// ---------------------------------------------------------------------------

export interface ColumnPrior {
  readonly identityScore: number;
  readonly corruptionScore: number;
}

export interface SparsityVerdict {
  readonly isSparse: boolean;
  readonly estimatedNTruePairs: number;
}

export interface CollisionSignal {
  readonly rate: number;
  readonly witnessUsed: string;
}

export interface IndicatorsProfile {
  readonly fullPopMatchkeyHitRate?: number;
  readonly crossBlockingOverlap?: number;
}

// ---------------------------------------------------------------------------
// Sub-profiles — interfaces + factory functions
// ---------------------------------------------------------------------------

export interface DataProfile {
  readonly nRows: number;
  readonly nCols: number;
  readonly columnTypes: Readonly<Record<string, ColumnType>>;
  readonly cardinalityRatio: Readonly<Record<string, number>>;
  readonly nullRate: Readonly<Record<string, number>>;
  readonly valueLengthP50: Readonly<Record<string, number>>;
  readonly valueLengthP99: Readonly<Record<string, number>>;
  readonly columnPriors?: Readonly<Record<string, ColumnPrior>>;
}

export function makeDataProfile(p: Partial<DataProfile> = {}): DataProfile {
  return {
    nRows: p.nRows ?? 0,
    nCols: p.nCols ?? 0,
    columnTypes: p.columnTypes ?? {},
    cardinalityRatio: p.cardinalityRatio ?? {},
    nullRate: p.nullRate ?? {},
    valueLengthP50: p.valueLengthP50 ?? {},
    valueLengthP99: p.valueLengthP99 ?? {},
    ...(p.columnPriors !== undefined ? { columnPriors: p.columnPriors } : {}),
  };
}

export function dataHealth(dp: DataProfile): HealthVerdict {
  if (dp.nRows === 0) return HealthVerdict.RED;
  // Single-column inputs only. Python dropped the "every column shares one
  // type" clause (2026-05-29): that is the shape of most CSVs, it fired on
  // nearly every dataset, and no config change answers it.
  if (dp.nCols === 1) return HealthVerdict.YELLOW;
  return HealthVerdict.GREEN;
}

export interface DomainProfile {
  readonly detectedDomain?: string;
  readonly confidence: number;
  readonly derivedColumns: readonly string[];
  readonly lowConfidenceRowCount: number;
}

export function makeDomainProfile(p: Partial<DomainProfile> = {}): DomainProfile {
  return {
    ...(p.detectedDomain !== undefined ? { detectedDomain: p.detectedDomain } : {}),
    confidence: p.confidence ?? 0.0,
    derivedColumns: p.derivedColumns ?? [],
    lowConfidenceRowCount: p.lowConfidenceRowCount ?? 0,
  };
}

export function domainHealth(d: DomainProfile): HealthVerdict {
  if (d.confidence < 0.3 && d.derivedColumns.length > 0) return HealthVerdict.YELLOW;
  return HealthVerdict.GREEN;
}

export interface FieldStats {
  readonly postTransformCardinalityRatio: number;
  readonly postTransformNullRate: number;
  readonly postTransformValueLengthP50: number;
}

export interface MatchkeyProfile {
  readonly perField: Readonly<Record<string, FieldStats>>;
}

export function makeMatchkeyProfile(p: Partial<MatchkeyProfile> = {}): MatchkeyProfile {
  return { perField: p.perField ?? {} };
}

export function matchkeyHealth(mk: MatchkeyProfile): HealthVerdict {
  const verdicts: HealthVerdict[] = [];
  for (const fs of Object.values(mk.perField)) {
    if (fs.postTransformCardinalityRatio === 0.0) verdicts.push(HealthVerdict.RED);
    else if (fs.postTransformCardinalityRatio > 0.95) verdicts.push(HealthVerdict.YELLOW);
  }
  return maxSeverity(...verdicts);
}

export interface BlockingProfile {
  readonly keysUsed: readonly (readonly string[])[];
  readonly nBlocks: number;
  readonly totalComparisons: number;
  readonly reductionRatio: number;
  readonly blockSizesP50: number;
  readonly blockSizesP95: number;
  readonly blockSizesP99: number;
  readonly blockSizesMax: number;
  readonly singletonBlockCount: number;
  readonly oversizedBlockCount: number;
  /** False when no blocked matchkey ran (exact-only config): nothing was
   *  measured, so the blocking verdict abstains. Python `BlockingProfile.measured`. */
  readonly measured: boolean;
}

export function makeBlockingProfile(p: Partial<BlockingProfile> = {}): BlockingProfile {
  return {
    keysUsed: p.keysUsed ?? [],
    nBlocks: p.nBlocks ?? 0,
    totalComparisons: p.totalComparisons ?? 0,
    reductionRatio: p.reductionRatio ?? 0.0,
    blockSizesP50: p.blockSizesP50 ?? 0,
    blockSizesP95: p.blockSizesP95 ?? 0,
    blockSizesP99: p.blockSizesP99 ?? 0,
    blockSizesMax: p.blockSizesMax ?? 0,
    singletonBlockCount: p.singletonBlockCount ?? 0,
    oversizedBlockCount: p.oversizedBlockCount ?? 0,
    measured: p.measured ?? true,
  };
}

/** q-th percentile of a sorted list: `xs[ceil(q*n) - 1]`, clamped. Python
 *  `blocker._percentile`, so both surfaces grade the same block sizes alike. */
export function sortedPercentile(xs: readonly number[], q: number): number {
  if (xs.length === 0) return 0;
  const idx = Math.max(0, Math.min(xs.length - 1, Math.ceil(q * xs.length) - 1));
  return xs[idx]!;
}

/** A measured `BlockingProfile` from the rows-per-block of one blocking pass.
 *  Python `blocker._emit_blocking_profile`: comparisons are within-block pairs,
 *  the reduction is against all `nRows` choose 2. */
export function blockingProfileFromSizes(
  nRows: number,
  sizes: readonly number[],
  maxBlockSize: number,
): BlockingProfile {
  const sorted = [...sizes].sort((a, b) => a - b);
  let total = 0;
  let singletons = 0;
  let oversized = 0;
  for (const s of sorted) {
    total += (s * (s - 1)) / 2;
    if (s === 1) singletons += 1;
    if (s > maxBlockSize) oversized += 1;
  }
  const maxPairs = (nRows * (nRows - 1)) / 2;
  return makeBlockingProfile({
    nBlocks: sorted.length,
    totalComparisons: total,
    reductionRatio: 1 - total / Math.max(1, maxPairs),
    blockSizesP50: sortedPercentile(sorted, 0.5),
    blockSizesP95: sortedPercentile(sorted, 0.95),
    blockSizesP99: sortedPercentile(sorted, 0.99),
    blockSizesMax: sorted.length > 0 ? sorted[sorted.length - 1]! : 0,
    singletonBlockCount: singletons,
    oversizedBlockCount: oversized,
  });
}

/** Blocking-skew RED thresholds. Parity with the Python
 *  `complexity_profile._LARGEST_BLOCK_*` constants -- both surfaces must grade
 *  the same profile identically. */
const LARGEST_BLOCK_PAIR_SHARE_RED = 0.1;
const LARGEST_BLOCK_FAIR_SHARE_MULTIPLE = 4.0;

/** Fraction of all candidate pairs contributed by the biggest block.
 *
 * Within-block pairs are quadratic in block size, so this measures straggler
 * risk: a block at 0.5 owns half the scoring work of the entire run. */
export function largestBlockPairShare(b: BlockingProfile): number {
  if (b.totalComparisons <= 0 || b.blockSizesMax < 2) return 0.0;
  const biggest = Math.floor((b.blockSizesMax * (b.blockSizesMax - 1)) / 2);
  return biggest / b.totalComparisons;
}

// `nRows` is retained for signature stability with clusterHealth and the
// existing call sites; the skew rule no longer needs it.
export function blockingHealth(b: BlockingProfile, _nRows: number): HealthVerdict {
  if (!b.measured) return HealthVerdict.GREEN;
  if (b.nBlocks === 0) return HealthVerdict.RED;
  // Skew is WORK CONCENTRATION, not a size percentile. The previous rule --
  // `blockSizesP99 > 10 * (nRows / nBlocks)` -- divided a tail percentile by
  // the MEAN block size, which is pinned near 1 whenever blocking is
  // fine-grained, so the bar collapsed toward "any block over ~12 rows".
  // Measured at 100k rows it graded a shape RED whose largest block owned 1.9%
  // of the candidate pairs, and MISSED a single block owning 98.5% (which sits
  // above p99, not at it). See the Python twin and issue #2628.
  const bar = Math.max(
    LARGEST_BLOCK_PAIR_SHARE_RED,
    LARGEST_BLOCK_FAIR_SHARE_MULTIPLE / b.nBlocks,
  );
  if (largestBlockPairShare(b) > bar) return HealthVerdict.RED;
  if (b.reductionRatio < 0.5) return HealthVerdict.RED;
  if (b.singletonBlockCount / b.nBlocks > 0.5) return HealthVerdict.YELLOW;
  return HealthVerdict.GREEN;
}

export interface ScoringProfile {
  readonly nPairsScored: number;
  readonly candidatesCompared: number;
  /** Was `candidatesCompared` actually MEASURED? (#2639)
   *
   * Shape parity with Python, where `scorer.py` skips the candidate-count loop
   * above 10,000 blocks and leaves a 0 that means "not counted" -- which two
   * consumers there read as "no candidates". THIS surface has no such skip:
   * `computeScoringProfile` always sets a real `candidatesCompared`, so the
   * rules here are deliberately NOT given the abstain guard the Python ones
   * needed. Mirroring a fix for a bug this surface does not have would change
   * behaviour for a state it never produces. */
  readonly candidatesCounted: boolean;
  readonly scoreHistogram: readonly number[];
  readonly dipStatistic: number;
  readonly massAboveThreshold: number;
  readonly massInBorderline: number;
  readonly perFieldScoreVariance: Readonly<Record<string, number>>;
  readonly randomPairAboveThresholdRate?: number;
  /** Admitted pairs / candidates compared (Python `admitted_fraction`); unset
   *  when nothing was counted. */
  readonly admittedFraction?: number;
}

export function makeScoringProfile(p: Partial<ScoringProfile> = {}): ScoringProfile {
  return {
    nPairsScored: p.nPairsScored ?? 0,
    candidatesCompared: p.candidatesCompared ?? 0,
    candidatesCounted: p.candidatesCounted ?? false,
    scoreHistogram: p.scoreHistogram ?? new Array(20).fill(0),
    dipStatistic: p.dipStatistic ?? 0.0,
    massAboveThreshold: p.massAboveThreshold ?? 0.0,
    massInBorderline: p.massInBorderline ?? 0.0,
    perFieldScoreVariance: p.perFieldScoreVariance ?? {},
    ...(p.randomPairAboveThresholdRate !== undefined
      ? { randomPairAboveThresholdRate: p.randomPairAboveThresholdRate }
      : {}),
    ...(p.admittedFraction !== undefined ? { admittedFraction: p.admittedFraction } : {}),
  };
}

/** Pairs needed before a unimodal score distribution counts. Python `_MIN_DIP_SUPPORT`. */
export const MIN_DIP_SUPPORT = 30;

export function scoringHealth(s: ScoringProfile): HealthVerdict {
  if (s.candidatesCompared === 0 && s.nPairsScored === 0) return HealthVerdict.RED;
  if (s.massAboveThreshold === 0.0 && s.candidatesCompared > 0) return HealthVerdict.RED;
  if (s.massAboveThreshold === 0.0) return HealthVerdict.RED;
  // A dip statistic over a handful of pairs is noise, not signal (Python #1319).
  if (s.dipStatistic < 0.005 && s.nPairsScored >= MIN_DIP_SUPPORT) return HealthVerdict.RED;
  // Borderline mass only matters when it outweighs the admitted tail. Python
  // compares against `admitted_fraction`, falling back to `mass_above_threshold`
  // when unset, which is the only value this profile carries.
  const tail = s.admittedFraction ?? s.massAboveThreshold;
  if (s.massInBorderline > 0.3 && s.massInBorderline > tail) {
    return HealthVerdict.YELLOW;
  }
  return HealthVerdict.GREEN;
}

export interface ClusterProfile {
  readonly nClusters: number;
  readonly clusterSizeP50: number;
  readonly clusterSizeP99: number;
  readonly clusterSizeMax: number;
  readonly transitivityRate: number;
  readonly edgeConfidenceP50: number;
  readonly edgeConfidenceMin: number;
  readonly oversizedClusterCount: number;
}

export function makeClusterProfile(p: Partial<ClusterProfile> = {}): ClusterProfile {
  return {
    nClusters: p.nClusters ?? 0,
    clusterSizeP50: p.clusterSizeP50 ?? 0,
    clusterSizeP99: p.clusterSizeP99 ?? 0,
    clusterSizeMax: p.clusterSizeMax ?? 0,
    transitivityRate: p.transitivityRate ?? 1.0,
    edgeConfidenceP50: p.edgeConfidenceP50 ?? 0.0,
    edgeConfidenceMin: p.edgeConfidenceMin ?? 0.0,
    oversizedClusterCount: p.oversizedClusterCount ?? 0,
  };
}

/** The small-frame giant-cluster test also needs this many members: `0.1 * nRows`
 *  alone made ANY duplicate pair "giant" below 20 rows. Python
 *  `_GIANT_CLUSTER_MIN_SIZE`. (Python's cap-saturation bar reads a
 *  `max_cluster_size` this profile does not carry; Python skips it when 0.) */
export const GIANT_CLUSTER_MIN_SIZE = 10;

export function clusterHealth(c: ClusterProfile, nRows: number): HealthVerdict {
  if (nRows > 0 && c.clusterSizeMax > 0.1 * nRows && c.clusterSizeMax >= GIANT_CLUSTER_MIN_SIZE) {
    return HealthVerdict.RED;
  }
  if (c.transitivityRate < 0.85) return HealthVerdict.RED;
  if (c.oversizedClusterCount > 0) return HealthVerdict.YELLOW;
  return HealthVerdict.GREEN;
}

export interface ProfileMeta {
  readonly iteration: number;
  readonly isSample: boolean;
  readonly sampleSize: number;
  readonly nRowsFull: number;
  readonly wallClockMs: number;
  readonly seed: number;
}

export function makeProfileMeta(p: Partial<ProfileMeta> = {}): ProfileMeta {
  return {
    iteration: p.iteration ?? 0,
    isSample: p.isSample ?? true,
    sampleSize: p.sampleSize ?? 0,
    nRowsFull: p.nRowsFull ?? 0,
    wallClockMs: p.wallClockMs ?? 0,
    seed: p.seed ?? 0,
  };
}

// ---------------------------------------------------------------------------
// Top-level ComplexityProfile
// ---------------------------------------------------------------------------

export interface ComplexityProfile {
  readonly data: DataProfile;
  readonly domain: DomainProfile;
  readonly matchkey: MatchkeyProfile;
  readonly blocking: BlockingProfile;
  readonly scoring: ScoringProfile;
  readonly cluster: ClusterProfile;
  readonly meta: ProfileMeta;
  readonly indicators?: IndicatorsProfile;
}

export function makeComplexityProfile(p: Partial<ComplexityProfile> = {}): ComplexityProfile {
  return {
    data: p.data ?? makeDataProfile(),
    domain: p.domain ?? makeDomainProfile(),
    matchkey: p.matchkey ?? makeMatchkeyProfile(),
    blocking: p.blocking ?? makeBlockingProfile(),
    scoring: p.scoring ?? makeScoringProfile(),
    cluster: p.cluster ?? makeClusterProfile(),
    meta: p.meta ?? makeProfileMeta(),
    ...(p.indicators !== undefined ? { indicators: p.indicators } : {}),
  };
}

/**
 * Scoring health in the context of the whole profile. The scoring profile
 * counts only pairs a weighted matchkey scored, so a run whose matches all came
 * from exact matchkeys read "nothing scored" -- RED -- while it had clustered
 * records. A multi-member cluster proves some matchkey admitted pairs, so those
 * two RED reasons are overruled by it. Python `ComplexityProfile.scoring_health`.
 */
export function profileScoringHealth(p: ComplexityProfile): HealthVerdict {
  const s = p.scoring;
  const nothingScored =
    (s.candidatesCompared === 0 && s.nPairsScored === 0) || s.massAboveThreshold === 0.0;
  if (nothingScored && p.cluster.clusterSizeMax >= 2) return HealthVerdict.GREEN;
  return scoringHealth(s);
}

export function complexityHealth(p: ComplexityProfile): HealthVerdict {
  // M3: the rollup is owned by autoconfig-core when the wasm backend is
  // registered; the expression below is the pure-TS fallback.
  const routed = coreProfileHealth(p);
  if (routed !== NOT_ROUTED) return routed;
  return maxSeverity(
    dataHealth(p.data),
    domainHealth(p.domain),
    matchkeyHealth(p.matchkey),
    blockingHealth(p.blocking, p.data.nRows),
    profileScoringHealth(p),
    clusterHealth(p.cluster, p.data.nRows),
  );
}

/** L1-distance vector for convergence detection. 8 normalized signals. */
export function normalizedSignalVector(p: ComplexityProfile): readonly number[] {
  return [
    Math.min(p.blocking.reductionRatio, 1.0),
    Math.min(p.blocking.blockSizesP99 / Math.max(p.data.nRows, 1), 1.0),
    Math.min(p.scoring.dipStatistic / 0.1, 1.0),
    p.scoring.massAboveThreshold,
    p.scoring.massInBorderline,
    p.cluster.transitivityRate,
    Math.min(p.cluster.clusterSizeMax / Math.max(p.data.nRows, 1), 1.0),
    p.cluster.nClusters > 0 ? 1.0 : 0.0,
  ];
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function maxSeverity(...verdicts: HealthVerdict[]): HealthVerdict {
  if (verdicts.includes(HealthVerdict.RED)) return HealthVerdict.RED;
  if (verdicts.includes(HealthVerdict.YELLOW)) return HealthVerdict.YELLOW;
  return HealthVerdict.GREEN;
}

// ---------------------------------------------------------------------------
// Compute a DataProfile from a row array (TS-only utility — Python computes
// this from a polars DataFrame; we mirror the calculation on plain rows so
// the controller can populate a real DataProfile pre-loop).
// ---------------------------------------------------------------------------

/**
 * Build a Python-shape ``DataProfile`` from plain row dicts.
 *
 * Skips columns whose name starts with ``__`` (internal/derived).
 * Column-type inference is a simplified mirror of
 * ``AutoConfigController._compute_data_profile``:
 * looks at JS typeof on the first non-null value (string/number/Date)
 * and classifies as ``text``/``numeric``/``date``/``unknown``.
 */
export function computeDataProfile(rows: readonly Row[]): DataProfile {
  if (rows.length === 0) {
    return makeDataProfile();
  }
  const firstRow = rows[0] as Record<string, unknown>;
  const userCols = Object.keys(firstRow).filter((c) => !c.startsWith("__"));
  const nRows = rows.length;

  const columnTypes: Record<string, ColumnType> = {};
  const cardinalityRatio: Record<string, number> = {};
  const nullRate: Record<string, number> = {};
  const valueLengthP50: Record<string, number> = {};
  const valueLengthP99: Record<string, number> = {};

  for (const col of userCols) {
    const distinct = new Set<unknown>();
    let nonNullCount = 0;
    const textLengths: number[] = [];
    let sampleNonNull: unknown = null;
    for (const r of rows) {
      const v = (r as Record<string, unknown>)[col];
      if (v === null || v === undefined || v === "") continue;
      nonNullCount += 1;
      distinct.add(v);
      if (sampleNonNull === null) sampleNonNull = v;
      if (typeof v === "string") textLengths.push(v.length);
    }
    cardinalityRatio[col] = nonNullCount > 0 ? distinct.size / nonNullCount : 0.0;
    nullRate[col] = nRows > 0 ? 1 - nonNullCount / nRows : 0.0;

    let kind: ColumnType = "unknown";
    if (sampleNonNull !== null) {
      if (typeof sampleNonNull === "string") kind = "text";
      else if (typeof sampleNonNull === "number") kind = "numeric";
      else if (sampleNonNull instanceof Date) kind = "date";
    }
    columnTypes[col] = kind;

    if (kind === "text" && textLengths.length > 0) {
      textLengths.sort((a, b) => a - b);
      const p50Idx = Math.floor(textLengths.length / 2);
      const p99Idx = Math.max(0, Math.floor(0.99 * textLengths.length) - 1);
      valueLengthP50[col] = textLengths[p50Idx] ?? 0;
      valueLengthP99[col] = textLengths[p99Idx] ?? 0;
    }
  }

  return makeDataProfile({
    nRows,
    nCols: userCols.length,
    columnTypes,
    cardinalityRatio,
    nullRate,
    valueLengthP50,
    valueLengthP99,
  });
}
