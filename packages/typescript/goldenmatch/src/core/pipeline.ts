/**
 * pipeline.ts — Core pipeline orchestrator for GoldenMatch-JS.
 * Edge-safe: no `node:` imports, pure TypeScript only.
 *
 * Ports goldenmatch/core/pipeline.py.
 * Chains: standardize -> matchkeys -> block -> score -> cluster -> golden.
 */

import type {
  Row,
  GoldenMatchConfig,
  MatchkeyConfig,
  DedupeResult,
  DedupeStats,
  PairKey,
  ScoredPair,
  MatchResult,
  GoldenRulesConfig,
  ClusterInfo,
} from "./types.js";
import { makeGoldenRulesConfig, getMatchkeys, makeBlockingConfig } from "./types.js";
import { computeMatchkeys, addRowIds, addSourceColumn } from "./matchkey.js";
import { applyStandardization } from "./standardize.js";
import { buildBlocks, type BlockingStats } from "./blocker.js";
import { logWarn, type RunContext } from "./outputRun.js";
import {
  findExactMatches,
  scoreBlocksSequential,
} from "./scorer.js";
import { applyNegativeEvidenceToExactPairs } from "./autoconfigNegativeEvidence.js";
import { scoreProbabilistic, trainEM } from "./probabilistic.js";
import { getFsScoreBackend } from "./fsScoreBackend.js";
import { buildClusters, pairKey } from "./cluster.js";
import { buildGoldenRecord } from "./golden.js";
import { postflight } from "./autoconfigVerify.js";
import type {
  PreflightReport,
  PostflightReport,
} from "./autoconfigVerify.js";
import type {
  CorrectionStats,
  MemoryStore,
} from "./memory/types.js";
import { applyCorrections } from "./memory/corrections.js";
import type { ScoredPair as ScoredPairTuple } from "./memory/corrections.js";
import { MemoryLearner } from "./memory/learner.js";

/** What `DedupeOptions.onBlockedScoring` receives. */
export interface BlockedScoringInfo {
  readonly blockSizes: readonly number[];
  readonly scores: readonly number[];
  readonly threshold: number;
}

// ---------------------------------------------------------------------------
// Options
// ---------------------------------------------------------------------------

export interface DedupeOptions {
  readonly outputGolden?: boolean;
  readonly outputReport?: boolean;
  readonly acrossFilesOnly?: boolean;
  /** Optional memory store. Only consulted when `config.memory?.enabled`. */
  readonly memoryStore?: MemoryStore | null;
  /** Dataset label for memory operations. Defaults to "<DataFrame>". */
  readonly derivedDataset?: string;
  /** Collects this run's notices for its summary (ADR 0071). */
  readonly runContext?: RunContext;
  /** Receives, for every blocked (weighted / probabilistic) matchkey, the row
   *  count of each block it built, the scores of the pairs it admitted and the
   *  cut it applied: the auto-config controller's `BlockingProfile` and
   *  `ScoringProfile` inputs (Python's blocker / scorer emitters). The last
   *  blocked matchkey wins, as Python's emitter does. Unset (every
   *  non-controller run) costs nothing. */
  readonly onBlockedScoring?: (info: BlockedScoringInfo) => void;
}

// ---------------------------------------------------------------------------
// Internal helpers
// ---------------------------------------------------------------------------

/** Build a source lookup map from rows (rowId -> source name). */
function buildSourceLookup(rows: readonly Row[]): Map<number, string> {
  const lookup = new Map<number, string>();
  for (const row of rows) {
    const id = row.__row_id__ as number;
    const src = row.__source__ as string | undefined;
    if (id !== undefined && src !== undefined) {
      lookup.set(id, src);
    }
  }
  return lookup;
}

/**
 * Collect comparison fields constrained by the configured blocker.
 */
function collectBlockingFields(
  config: ReturnType<typeof makeBlockingConfig>,
): string[] {
  const fields = new Set<string>();
  for (const key of config.keys) {
    for (const field of key.fields) fields.add(field);
  }
  for (const key of config.passes ?? []) {
    for (const field of key.fields) fields.add(field);
  }
  for (const key of config.subBlockKeys ?? []) {
    for (const field of key.fields) fields.add(field);
  }
  for (const field of config.sortKey ?? []) fields.add(field.column);
  return [...fields];
}

function scoreProbabilisticBlocks(
  rows: readonly Row[],
  blocks: ReturnType<typeof buildBlocks>,
  mk: Extract<MatchkeyConfig, { type: "probabilistic" }>,
  matchedPairs: Set<PairKey>,
  blockingConfig: ReturnType<typeof makeBlockingConfig>,
  options: {
    readonly acrossFilesOnly: boolean;
    readonly sourceLookup: ReadonlyMap<number, string>;
  },
): { linked: ScoredPair[]; review: ScoredPair[] } {
  const em = trainEM(rows, mk, {
    blockingFields: collectBlockingFields(blockingConfig),
  });
  const linkThreshold = mk.linkThreshold ?? mk.threshold ?? 0.5;
  const reviewThreshold = Math.min(mk.reviewThreshold ?? 0.35, linkThreshold);
  const linked: ScoredPair[] = [];
  const review: ScoredPair[] = [];

  // FS-wasm reroute (fs-default-ts-path PR2): when the shared `fs_core` kernel is
  // registered (via `enableFsWasmScoring()`) AND the matchkey is kernel-
  // expressible, score each block through it — the SAME kernel Python-native
  // runs, so TS FS scoring lands on Python's operating point (FIXED full-field
  // weight range, the #1854 alignment). Otherwise the pure-TS `scoreProbabilistic`
  // (per-pair shrinking-range normalization) is the classified fallback. The
  // kernel path takes no exclude set — the loop's `matchedPairs.has(key)` guard
  // (matchedPairs IS the exclude set) drops already-matched pairs identically.
  const fsBackend = getFsScoreBackend();
  const useKernel = fsBackend !== null && fsBackend.eligible(mk);

  for (const block of blocks) {
    if (options.acrossFilesOnly) {
      const sources = new Set(
        block.rows.map((row) =>
          options.sourceLookup.get(row.__row_id__ as number),
        ),
      );
      sources.delete(undefined);
      if (sources.size < 2) continue;
    }

    let pairs = useKernel
      ? fsBackend!.scoreBlock(block.rows, mk, em, reviewThreshold)
      : scoreProbabilistic(block.rows, mk, em, {
          excludePairs: matchedPairs,
          threshold: reviewThreshold,
        });
    if (options.acrossFilesOnly) {
      pairs = pairs.filter(
        (pair) =>
          options.sourceLookup.get(pair.idA) !==
          options.sourceLookup.get(pair.idB),
      );
    }
    for (const pair of pairs) {
      const key = pairKey(pair.idA, pair.idB);
      if (matchedPairs.has(key)) continue;
      if (pair.score >= linkThreshold) {
        matchedPairs.add(key);
        linked.push(pair);
      } else {
        review.push(pair);
      }
    }
  }
  return { linked, review };
}

function finalizeReviewCandidates(
  review: readonly ScoredPair[],
  linked: readonly ScoredPair[],
): ScoredPair[] {
  const linkedKeys = new Set(linked.map((pair) => pairKey(pair.idA, pair.idB)));
  const best = new Map<PairKey, ScoredPair>();
  for (const pair of review) {
    const key = pairKey(pair.idA, pair.idB);
    if (linkedKeys.has(key)) continue;
    const previous = best.get(key);
    if (previous === undefined || pair.score > previous.score) best.set(key, pair);
  }
  return [...best.values()].sort((a, b) => a.idA - b.idA || a.idB - b.idB);
}

/** Collect all row IDs from rows. */
function collectRowIds(rows: readonly Row[]): number[] {
  return rows.map((r) => r.__row_id__ as number);
}

/** Assign __cluster_id__ to rows based on cluster membership. */
function assignClusterIds(
  rows: readonly Row[],
  clusters: ReadonlyMap<number, ClusterInfo>,
): Row[] {
  // Build rowId -> clusterId lookup
  const rowToCluster = new Map<number, number>();
  for (const [cid, cinfo] of clusters) {
    for (const memberId of cinfo.members) {
      rowToCluster.set(memberId, cid);
    }
  }

  return rows.map((row) => {
    const rowId = row.__row_id__ as number;
    const cid = rowToCluster.get(rowId);
    return cid !== undefined ? { ...row, __cluster_id__: cid } : row;
  });
}

// ---------------------------------------------------------------------------
// Memory integration helpers (Phase 2.2).
// ---------------------------------------------------------------------------

/**
 * Pre-scoring hook: apply learned threshold adjustments to matchkeys.
 *
 * Mutates `matchkeys` in place when the learner has a threshold for a
 * matchkey name (or `_default`). No-op when memory disabled, store missing,
 * or no new corrections since the last learn pass.
 */
async function _applyMemoryPre(
  config: GoldenMatchConfig,
  matchkeys: MatchkeyConfig[],
  store: MemoryStore | null,
): Promise<void> {
  if (!store || !config.memory?.enabled) return;
  try {
    const learner = new MemoryLearner(store, config.memory.learning);
    if (!(await learner.hasNewCorrections())) return;
    const adjustments = await learner.learn();
    for (const adj of adjustments) {
      if (adj.threshold == null) continue;
      for (let i = 0; i < matchkeys.length; i++) {
        const mk = matchkeys[i]!;
        // Only weighted/probabilistic carry a threshold.
        if (mk.type === "exact") continue;
        // Match by matchkey name, "_default", or null/empty.
        if (
          !adj.matchkeyName ||
          adj.matchkeyName === mk.name ||
          adj.matchkeyName === "_default"
        ) {
          // Mutate in place via type-erased rebuild (interface is readonly).
          // eslint-disable-next-line @typescript-eslint/no-explicit-any
          (matchkeys[i] as any) = { ...mk, threshold: adj.threshold };
        }
      }
    }
  } catch (e) {
    // Swallow learner errors; never block scoring.
    logWarn(`Memory learner failed: ${String(e)}`);
  }
}

/**
 * Collect distinct field names referenced by matchkeys -- used for record
 * field-hash recomputation in `applyCorrections`.
 */
function collectMatchkeyFields(
  matchkeys: ReadonlyArray<MatchkeyConfig>,
): string[] {
  const seen = new Set<string>();
  for (const mk of matchkeys) {
    for (const f of mk.fields) {
      seen.add(f.field);
    }
  }
  return Array.from(seen);
}

/**
 * Post-scoring hook: apply stored corrections to scored pairs. Returns
 * `[pairs, stats]`. Stats is null when memory disabled. The translation
 * between the pipeline's object-shaped `ScoredPair` and the corrections
 * tuple `ScoredPairTuple` happens here so callers don't see two shapes.
 */
async function _applyMemoryPost(
  config: GoldenMatchConfig,
  scoredPairs: ReadonlyArray<ScoredPair>,
  df: ReadonlyArray<Row>,
  matchkeyFields: ReadonlyArray<string>,
  store: MemoryStore | null,
  derivedDataset: string,
): Promise<readonly [ScoredPair[], CorrectionStats | null]> {
  if (!store || !config.memory?.enabled) {
    return [scoredPairs.map((p) => ({ ...p })), null];
  }
  // Explicit null/string in config wins; undefined falls back to derived.
  const dataset =
    config.memory.dataset !== undefined ? config.memory.dataset : derivedDataset;
  // Translate pipeline object shape -> corrections tuple shape.
  const tuples: ScoredPairTuple[] = scoredPairs.map(
    (p) => [p.idA, p.idB, p.score] as ScoredPairTuple,
  );
  try {
    const [adjustedTuples, stats] = await applyCorrections(
      tuples,
      store,
      df,
      matchkeyFields,
      { dataset, reanchor: config.memory.reanchor ?? true },
    );
    const adjusted: ScoredPair[] = adjustedTuples.map((t) => ({
      idA: t[0],
      idB: t[1],
      score: t[2],
    }));
    return [adjusted, stats];
  } catch (e) {
    const msg = String(e);
    logWarn(`Memory applyCorrections failed: ${msg}`);
    return [
      scoredPairs.map((p) => ({ ...p })),
      {
        applied: 0,
        stale: 0,
        staleAmbiguous: 0,
        staleUnanchorable: 0,
        stalePairs: [],
        totalPairs: scoredPairs.length,
        failed: true,
        error: msg,
      },
    ];
  }
}

// ---------------------------------------------------------------------------
// Postflight integration (mirrors Python _apply_postflight).
// ---------------------------------------------------------------------------

/**
 * Lax guard: shape drift would slip through. Acceptable for v0.3 since only
 * autoConfigureRows sets this field. Tighten (e.g. brand check) if another
 * producer appears.
 */
function isPreflightReport(v: unknown): v is PreflightReport {
  return (
    typeof v === "object" &&
    v !== null &&
    "findings" in v &&
    Array.isArray((v as PreflightReport).findings)
  );
}

function applyPostflight(
  rows: readonly Row[],
  config: GoldenMatchConfig,
  pairScores: readonly ScoredPair[],
): {
  readonly pairScores: readonly ScoredPair[];
  readonly report: PostflightReport | undefined;
} {
  const pre = config._preflightReport;
  if (!isPreflightReport(pre)) {
    return { pairScores, report: undefined };
  }
  const report = postflight(rows, config, {
    pairScores: pairScores.map((p) => ({
      idA: p.idA,
      idB: p.idB,
      score: p.score,
    })),
  });

  let filtered: readonly ScoredPair[] = pairScores;
  if (config._strictAutoconfig !== true) {
    for (const adj of report.adjustments) {
      if (adj.field === "threshold") {
        const newThreshold = adj.toValue as number;
        const prev = filtered.length;
        filtered = filtered.filter((p) => p.score >= newThreshold);
        if (prev > 0 && filtered.length === 0) {
          (report.advisories as string[]).push(
            `threshold adjustment to ${newThreshold.toFixed(3)} dropped all ${prev} pairs`,
          );
        }
      }
    }
  }
  return { pairScores: filtered, report };
}

// ---------------------------------------------------------------------------
// runDedupePipeline
// ---------------------------------------------------------------------------

/**
 * Run the full deduplication pipeline.
 *
 * Steps:
 * 1. Add __row_id__ and __source__ if not present
 * 2. Apply standardization
 * 3. Compute matchkeys
 * 4. Phase 1: Exact matchkeys (hash-based grouping)
 * 5. Phase 2: Fuzzy matchkeys (block + score)
 * 6. Phase 3: Cluster (Union-Find with MST splitting)
 * 7. Phase 4: Build golden records for multi-member clusters
 * 8. Classify dupes vs unique
 * 9. Compute stats
 * 10. Return DedupeResult
 */
export async function runDedupePipeline(
  rows: readonly Row[],
  config: GoldenMatchConfig,
  options?: DedupeOptions,
): Promise<DedupeResult> {
  if (rows.length === 0) {
    return _emptyDedupeResult(config);
  }

  // Mutable copy: _applyMemoryPre may rewrite thresholds in place.
  const matchkeys: MatchkeyConfig[] = [...getMatchkeys(config)];
  const goldenRules = config.goldenRules ?? makeGoldenRulesConfig();
  const blockingConfig = config.blocking ?? makeBlockingConfig();
  // Blocks dropped as oversized, reported once per run (GM-W004).
  const blockingStats: BlockingStats = { skippedOversized: 0 };
  const acrossFilesOnly = options?.acrossFilesOnly ?? false;
  const memoryStore = options?.memoryStore ?? null;
  const derivedDataset = options?.derivedDataset ?? "<DataFrame>";

  // ---- Memory pre-hook: learner adjustments ----
  await _applyMemoryPre(config, matchkeys, memoryStore);

  // ---- Step 1: Add __row_id__ and __source__ ----
  let processed: Row[] = rows.map((r, i) => {
    const extra: Record<string, unknown> = {};
    if (r.__row_id__ === undefined) extra.__row_id__ = i;
    if (r.__source__ === undefined) extra.__source__ = "default";
    return Object.keys(extra).length > 0 ? { ...r, ...extra } : (r as Row);
  });

  // ---- Step 2: Apply standardization ----
  if (config.standardization) {
    processed = applyStandardization(processed, config.standardization.rules);
  }

  // ---- Step 3: Compute matchkeys ----
  processed = computeMatchkeys(processed, matchkeys);

  // ---- Step 4 & 5: Score exact + fuzzy matchkeys ----
  const allPairs: ScoredPair[] = [];
  const reviewCandidates: ScoredPair[] = [];
  const matchedPairKeys = new Set<PairKey>();
  const sourceLookup = buildSourceLookup(processed);

  for (const mk of matchkeys) {
    if (mk.type === "exact") {
      // Phase 1: Exact matching via hash grouping
      let pairs = findExactMatches(processed, mk);

      // v1.12 Path Y: post-filter exact pairs through negative evidence.
      // No-op when mk.negativeEvidence is undefined/empty.
      if (mk.negativeEvidence !== undefined && mk.negativeEvidence.length > 0) {
        pairs = applyNegativeEvidenceToExactPairs(pairs, mk, processed);
      }

      // Cross-file filter
      if (acrossFilesOnly) {
        pairs = pairs.filter((p) => {
          const srcA = sourceLookup.get(p.idA);
          const srcB = sourceLookup.get(p.idB);
          return srcA !== srcB;
        });
      }

      for (const p of pairs) {
        const key = pairKey(p.idA, p.idB);
        if (!matchedPairKeys.has(key)) {
          matchedPairKeys.add(key);
          allPairs.push(p);
        }
      }
    } else if (mk.type === "weighted") {
      // Phase 2: weighted fuzzy matching — block then score
      const blocks = buildBlocks(processed, blockingConfig, blockingStats);
      const pairs = scoreBlocksSequential(blocks, mk, matchedPairKeys, {
        acrossFilesOnly,
        sourceLookup,
      });
      options?.onBlockedScoring?.({
        blockSizes: blocks.map((b) => b.rows.length),
        scores: pairs.map((p) => p.score),
        threshold: mk.threshold,
      });

      for (const p of pairs) {
        allPairs.push(p);
      }
    } else {
      // Phase 2b: genuine Fellegi-Sunter training + blocked scoring.
      const blocks = buildBlocks(processed, blockingConfig, blockingStats);
      const probabilistic = scoreProbabilisticBlocks(
        processed,
        blocks,
        mk,
        matchedPairKeys,
        blockingConfig,
        { acrossFilesOnly, sourceLookup },
      );
      if (options?.onBlockedScoring) {
        const scores = probabilistic.linked.map((p) => p.score);
        // Python `profile_threshold`: a probabilistic matchkey has no fuzzy
        // threshold, so the lowest admitted score is the operative cut.
        let cut = Infinity;
        for (const x of scores) if (x < cut) cut = x;
        options.onBlockedScoring({
          blockSizes: blocks.map((b) => b.rows.length),
          scores,
          threshold: scores.length > 0 ? cut : 0,
        });
      }
      allPairs.push(...probabilistic.linked);
      reviewCandidates.push(...probabilistic.review);
    }
  }

  // ---- Step 5.5: Postflight verification ----
  const { pairScores: postflightPairs, report: postflightReport } =
    applyPostflight(processed, config, allPairs);

  // ---- Step 5.7: Memory post-hook (apply stored corrections) ----
  const matchkeyFields = collectMatchkeyFields(matchkeys);
  const [memoryAdjustedPairs, memoryStats] = await _applyMemoryPost(
    config,
    postflightPairs,
    processed,
    matchkeyFields,
    memoryStore,
    derivedDataset,
  );
  const finalPairs: readonly ScoredPair[] = memoryAdjustedPairs;

  // ---- Step 6: Cluster ----
  const allIds = collectRowIds(processed);
  const pairTuples: [number, number, number][] = finalPairs.map((p) => [
    p.idA,
    p.idB,
    p.score,
  ]);

  const clusters = buildClusters(pairTuples, allIds, {
    maxClusterSize: goldenRules.maxClusterSize,
    weakClusterThreshold: goldenRules.weakClusterThreshold,
    autoSplit: goldenRules.autoSplit,
  });

  // ---- Step 7: Build golden records ----
  const rowsWithClusters = assignClusterIds(processed, clusters);
  const goldenRecords: Row[] = [];

  if (options?.outputGolden !== false) {
    // Each multi-member cluster's rows, in row order, from ONE pass over the
    // rows. Filtering all rows once per cluster was O(clusters x rows): 19M
    // closure calls at 10k rows, the largest cost in the golden stage.
    const rowsByCluster = new Map<number, Row[]>();
    for (const [cid, cinfo] of clusters) {
      if (cinfo.size >= 2) rowsByCluster.set(cid, []);
    }
    for (const r of rowsWithClusters) {
      rowsByCluster.get(r.__cluster_id__ as number)?.push(r);
    }
    for (const [cid, cinfo] of clusters) {
      if (cinfo.size < 2) continue; // Only build golden for multi-member clusters

      const clusterRows = rowsByCluster.get(cid)!;
      const golden = buildGoldenRecord(clusterRows, goldenRules);

      const goldenRow: Record<string, unknown> = {
        __cluster_id__: cid,
        __golden_confidence__: golden.goldenConfidence,
      };
      for (const [col, info] of Object.entries(golden.fields)) {
        goldenRow[col] = info.value;
      }
      goldenRecords.push(goldenRow as Row);
    }
  }

  // ---- Step 8: Classify dupes vs unique ----
  const multiMemberClusterIds = new Set<number>();
  for (const [cid, cinfo] of clusters) {
    if (cinfo.size >= 2) multiMemberClusterIds.add(cid);
  }

  const dupeRowIds = new Set<number>();
  for (const [, cinfo] of clusters) {
    if (cinfo.size >= 2) {
      for (const m of cinfo.members) {
        dupeRowIds.add(m);
      }
    }
  }

  const dupes: Row[] = [];
  const unique: Row[] = [];
  for (const row of rowsWithClusters) {
    const rowId = row.__row_id__ as number;
    if (dupeRowIds.has(rowId)) {
      dupes.push(row);
    } else {
      unique.push(row);
    }
  }

  if (blockingStats.skippedOversized > 0) {
    options?.runContext?.notice("GM-W004", { blocks: blockingStats.skippedOversized });
  }

  // ---- Step 9: Compute stats ----
  const totalRecords = processed.length;
  const totalClusters = clusters.size;
  const matchedRecords = dupes.length;
  const uniqueRecords = unique.length;
  const matchRate = totalRecords > 0 ? matchedRecords / totalRecords : 0;

  const stats: DedupeStats = {
    totalRecords,
    totalClusters,
    matchRate,
    matchedRecords,
    uniqueRecords,
  };

  // ---- Step 10: Return result ----
  return {
    goldenRecords,
    clusters,
    dupes,
    unique,
    stats,
    scoredPairs: finalPairs,
    reviewCandidates: finalizeReviewCandidates(reviewCandidates, finalPairs),
    config,
    ...(postflightReport !== undefined ? { postflightReport } : {}),
    memoryStats,
    suggestions: [],
  };
}

// ---------------------------------------------------------------------------
// runMatchPipeline
// ---------------------------------------------------------------------------

/**
 * Run the match pipeline: match target rows against reference rows.
 *
 * - Assigns __row_id__ with offset for reference rows
 * - Assigns __source__ ("target" / "reference")
 * - Runs same pipeline but filters to cross-source pairs only
 */
export async function runMatchPipeline(
  targetRows: readonly Row[],
  referenceRows: readonly Row[],
  config: GoldenMatchConfig,
  options?: DedupeOptions,
): Promise<MatchResult> {
  if (targetRows.length === 0 || referenceRows.length === 0) {
    return {
      matched: [],
      unmatched: [...targetRows],
      stats: {
        totalTarget: targetRows.length,
        totalReference: referenceRows.length,
        matchedCount: 0,
        unmatchedCount: targetRows.length,
        matchRate: 0,
      },
      reviewCandidates: [],
    };
  }

  // Add row IDs and source labels
  const target = addSourceColumn(addRowIds(targetRows, 0), "target");
  const reference = addSourceColumn(
    addRowIds(referenceRows, targetRows.length),
    "reference",
  );

  // Combine and run dedupe pipeline with cross-file filter
  const combined = [...target, ...reference];
  const result = await runDedupePipeline(combined, config, {
    acrossFilesOnly: true,
    outputGolden: false,
    ...(options?.memoryStore !== undefined
      ? { memoryStore: options.memoryStore }
      : {}),
    ...(options?.derivedDataset !== undefined
      ? { derivedDataset: options.derivedDataset }
      : {}),
  });

  // Track which target row IDs got matched
  const targetIds = new Set<number>(
    target.map((r) => r.__row_id__ as number),
  );
  const matchedTargetIds = new Set<number>();

  for (const pair of result.scoredPairs) {
    if (targetIds.has(pair.idA)) matchedTargetIds.add(pair.idA);
    if (targetIds.has(pair.idB)) matchedTargetIds.add(pair.idB);
  }

  // Build matched/unmatched from original target rows
  const matched: Row[] = [];
  const unmatched: Row[] = [];
  for (const row of target) {
    const rowId = row.__row_id__ as number;
    if (matchedTargetIds.has(rowId)) {
      matched.push(row);
    } else {
      unmatched.push(row);
    }
  }

  return {
    matched,
    unmatched,
    stats: {
      totalTarget: targetRows.length,
      totalReference: referenceRows.length,
      matchedCount: matched.length,
      unmatchedCount: unmatched.length,
      matchRate:
        targetRows.length > 0 ? matched.length / targetRows.length : 0,
    },
    ...(result.postflightReport !== undefined
      ? { postflightReport: result.postflightReport }
      : {}),
    memoryStats: result.memoryStats ?? null,
    reviewCandidates: result.reviewCandidates ?? [],
  };
}

// ---------------------------------------------------------------------------
// Internal: empty result
// ---------------------------------------------------------------------------

function _emptyDedupeResult(config: GoldenMatchConfig): DedupeResult {
  return {
    goldenRecords: [],
    clusters: new Map(),
    dupes: [],
    unique: [],
    stats: {
      totalRecords: 0,
      totalClusters: 0,
      matchRate: 0,
      matchedRecords: 0,
      uniqueRecords: 0,
    },
    scoredPairs: [],
    reviewCandidates: [],
    config,
    suggestions: [],
  };
}
