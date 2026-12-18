/**
 * autoconfigController.ts — Iterative auto-config controller.
 *
 * Port of Python ``goldenmatch/core/autoconfig_controller.py`` (v1.7/v1.8).
 *
 * Differences from Python by design (per the wave-1 plan):
 *
 * - **Async return.** The TS pipeline is async, so ``run()`` returns a Promise.
 *   The Python pipeline is sync.
 * - **No polars / no ProfileEmitter.** We assemble a ``ComplexityProfile`` from
 *   plain row arrays plus the synchronous ``runDedupePipeline`` outputs
 *   (clusters, scoredPairs). Sub-profile fields not derivable from those
 *   outputs are filled with healthy defaults rather than fabricated.
 * - **No cross-run AutoConfigMemory** (deferred to a later wave).
 * - **No LLM-scorer decoration** (deferred).
 *
 * Edge-safe: no `node:` imports.
 */

import type { ClusterInfo, GoldenMatchConfig, Row } from "./types.js";
import { runDedupePipeline, type BlockedScoringInfo } from "./pipeline.js";
import { hartiganDip } from "./hartiganDip.js";
import { scoreField } from "./scorer.js";
import { applyTransforms } from "./transforms.js";
import { clusterTransitivityRate } from "./transitivity.js";
import {
  type ComplexityProfile,
  type StopReason as StopReasonType,
  HealthVerdict,
  StopReason,
  complexityHealth,
  computeDataProfile,
  makeBlockingProfile,
  makeClusterProfile,
  makeComplexityProfile,
  makeDataProfile,
  makeProfileMeta,
  makeScoringProfile,
  blockingProfileFromSizes,
  type ScoringProfile,
} from "./complexityProfile.js";
import {
  RunHistory,
  RED_PROFILE,
  type HistoryEntry,
} from "./autoconfigHistory.js";
import { HeuristicRefitPolicy, type RefitPolicy } from "./autoconfigPolicy.js";
import { NOT_ROUTED, corePickCommitted, coreStopCheck } from "./autoconfigRefitCore.js";
import type { ExecutionPlan } from "./executionPlan.js";
import type { RuntimeProfile } from "./runtimeProfile.js";
import { makeRuntimeProfile } from "./runtimeProfile.js";
import { applyPlannerRules, type PlannerContext } from "./autoconfigPlanner.js";
import { DEFAULT_PLANNER_RULES } from "./autoconfigPlannerRules.js";
import { autoConfigureRows } from "./autoconfig.js";
import { IndicatorContext } from "./indicators.js";
import { promoteNegativeEvidence } from "./autoconfigNegativeEvidence.js";
import { computeColumnPriors } from "./indicators.js";

// ---------------------------------------------------------------------------
// Public types
// ---------------------------------------------------------------------------

export interface ControllerBudget {
  readonly maxIterations: number;
  readonly maxSeconds: number;
  readonly sampleSizeDefault: number;
  readonly sampleSkipBelow: number;
  readonly convergeEpsilon: number;
  readonly driftThreshold: number;
}

export function makeControllerBudget(p: Partial<ControllerBudget> = {}): ControllerBudget {
  return {
    maxIterations: p.maxIterations ?? 3,
    maxSeconds: p.maxSeconds ?? 30.0,
    sampleSizeDefault: p.sampleSizeDefault ?? 2000,
    sampleSkipBelow: p.sampleSkipBelow ?? 5000,
    convergeEpsilon: p.convergeEpsilon ?? 0.05,
    driftThreshold: p.driftThreshold ?? 0.30,
  };
}

export interface ControllerOptions {
  readonly policy: RefitPolicy;
  readonly budget?: ControllerBudget;
  /** Runtime introspection for the v3 planner. Edge-safe core can't read
   *  psutil; pass a real capture from Node entry points. Defaults to a
   *  conservative 8 GB / 1 CPU profile. */
  readonly runtimeProfile?: RuntimeProfile;
  /** Explicit user backend override (planner Rule 7). */
  readonly userBackend?: string | null;
}

export interface ControllerRunResult {
  readonly committedConfig: GoldenMatchConfig;
  readonly profile: ComplexityProfile;
  readonly history: RunHistory;
}

export class ConfigValidationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ConfigValidationError";
  }
}

// ---------------------------------------------------------------------------
// Last-run cache (mirrors Python ``_LAST_CONTROLLER_RUN`` ContextVar)
// ---------------------------------------------------------------------------

let _lastControllerRun: RunHistory | null = null;
export function getLastControllerRun(): RunHistory | null {
  return _lastControllerRun;
}
/** Test-only: clear the module-level cache. Internal API. */
export function _resetLastControllerRun(): void {
  _lastControllerRun = null;
}

/**
 * Run the controller-v3 planner over a committed profile. Extrapolates the
 * committed (possibly sample) blocking pair count to full-row scale, then
 * applies DEFAULT_PLANNER_RULES. Mirrors the planner block in Python's
 * AutoConfigController.run.
 */
export function planExecution(
  committedProfile: ComplexityProfile,
  nRowsFull: number,
  runtime: RuntimeProfile,
  context: PlannerContext = {},
): ExecutionPlan {
  let profileForPlanner = committedProfile;
  const meta = committedProfile.meta;
  if (meta.isSample && meta.sampleSize > 0 && nRowsFull > 0) {
    const ratio = nRowsFull / meta.sampleSize;
    profileForPlanner = {
      ...committedProfile,
      blocking: {
        ...committedProfile.blocking,
        nBlocks: Math.trunc(committedProfile.blocking.nBlocks * ratio),
        totalComparisons: Math.trunc(committedProfile.blocking.totalComparisons * ratio),
        singletonBlockCount: Math.trunc(
          committedProfile.blocking.singletonBlockCount * ratio,
        ),
      },
    };
  }
  return applyPlannerRules(
    profileForPlanner,
    runtime,
    nRowsFull,
    DEFAULT_PLANNER_RULES,
    context,
  );
}

// ---------------------------------------------------------------------------
// Controller
// ---------------------------------------------------------------------------

export class AutoConfigController {
  readonly policy: RefitPolicy;
  readonly budget: ControllerBudget;
  readonly runtimeProfile: RuntimeProfile;
  readonly userBackend: string | null;

  constructor(options: ControllerOptions) {
    this.policy = options.policy;
    this.budget = options.budget ?? makeControllerBudget();
    this.runtimeProfile = options.runtimeProfile ?? makeRuntimeProfile();
    this.userBackend = options.userBackend ?? null;
  }

  async run(rows: readonly Row[]): Promise<ControllerRunResult> {
    // ---- Pathological gates ---------------------------------------------
    if (rows.length === 0) {
      throw new ConfigValidationError("no data to configure on");
    }
    const firstRow = rows[0] as Record<string, unknown>;
    const userCols = Object.keys(firstRow).filter((c) => !c.startsWith("__"));
    if (userCols.length === 0) {
      throw new ConfigValidationError("no usable columns");
    }
    let allNull = true;
    for (const col of userCols) {
      for (const r of rows) {
        const v = (r as Record<string, unknown>)[col];
        if (v !== null && v !== undefined && v !== "") {
          allNull = false;
          break;
        }
      }
      if (!allNull) break;
    }
    if (allNull) {
      throw new ConfigValidationError("no usable columns (all values null)");
    }

    // Short-circuit: single row or single user column → v0 + YELLOW sentinel
    if (rows.length === 1 || userCols.length === 1) {
      const v0 = autoConfigureRows(rows);
      const yellowProfile = this._yellowSentinelProfile(rows.length, userCols);
      const history = new RunHistory();
      _lastControllerRun = history;
      return { committedConfig: v0, profile: yellowProfile, history };
    }

    // ---- Iteration loop -------------------------------------------------
    let configV0 = autoConfigureRows(rows);
    // v1.11/v1.12: eager NE promotion runs once on the FULL df (not the
    // sample) before iteration, mirroring Python's
    // ``auto_configure_df`` pre-iteration pass. Walks both weighted and
    // exact matchkeys; threshold=None exact MKs get threshold=0.5 when NE
    // is added so Path Y activates.
    try {
      const priorsFull = computeColumnPriors(rows);
      configV0 = promoteNegativeEvidence(configV0, rows, priorsFull);
    } catch {
      // Defensive: if priors fail (e.g. degenerate data), continue with v0.
    }
    // M3: with the autoconfig wasm backend registered and the default rule
    // table, the stop check, the refit decision and the commit pick are asked
    // of the shared core (Python's DEFAULT_RULES). Python builds ONE indicator
    // context per run, on the full frame, before the loop: the core's guards
    // read its one-shot `fired` set and its memoized full-population counts.
    const routed =
      this.policy instanceof HeuristicRefitPolicy && this.policy.routesThroughCore();
    const runCtx = routed ? new IndicatorContext(rows, configV0) : null;
    let sampleSize = this.budget.sampleSizeDefault;
    let sample = this._takeSample(rows, sampleSize);
    const initialSampleHeight = sample.length;
    const history = new RunHistory();
    let configN: GoldenMatchConfig = configV0;
    const start = Date.now();
    // The last profiled (sample, pipeline-relevant config). A refit that only
    // changes what the TS pipeline does not read (`cluster.splitWeakBridges`,
    // recorded by `low_transitivity`, has no TS pipeline port) cannot change
    // the measurement: sample, config and seeds are the same, so the profile is
    // the same. Reuse it instead of rerunning the pipeline on identical input.
    let lastMeasured: { sample: readonly Row[]; key: string; profile: ComplexityProfile } | null =
      null;

    for (let iteration = 0; iteration <= this.budget.maxIterations; iteration++) {
      const elapsedSec = (Date.now() - start) / 1000;
      if (elapsedSec > this.budget.maxSeconds && iteration > 0) {
        history.stopReason = StopReason.BUDGET_TIME;
        break;
      }
      const iterStart = Date.now();
      let profileN: ComplexityProfile;
      try {
        const key = pipelineConfigKey(configN);
        if (lastMeasured !== null && lastMeasured.sample === sample && lastMeasured.key === key) {
          const prev = lastMeasured.profile;
          profileN = { ...prev, meta: { ...prev.meta, iteration } };
        } else {
          profileN = await this._assembleProfile(sample, configN, iteration, rows.length);
          lastMeasured = { sample, key, profile: profileN };
        }
      } catch (err) {
        const entry: HistoryEntry = {
          iteration,
          config: configN,
          profile: RED_PROFILE,
          decision: null,
          error: {
            exceptionType: (err as Error).name || "Error",
            tracebackSummary: ((err as Error).stack ?? String(err)).slice(0, 2000),
          },
          wallClockMs: Date.now() - iterStart,
        };
        history.append(entry);
        continue;
      }
      const entry: HistoryEntry = {
        iteration,
        config: configN,
        profile: profileN,
        decision: null,
        error: null,
        wallClockMs: Date.now() - iterStart,
      };
      history.append(entry);

      if (routed) {
        const stop = coreStopCheck(history, iteration, this.budget.convergeEpsilon);
        if (stop !== NOT_ROUTED) {
          if (stop !== null) {
            history.stopReason = stop;
            break;
          }
          const next = this.policy.propose(profileN, configN, history, runCtx);
          if (next === null) {
            history.stopReason = StopReason.POLICY_SATISFIED;
            break;
          }
          if (this._configsEqual(next, configN)) {
            history.stopReason = StopReason.POLICY_NO_PROGRESS;
            break;
          }
          configN = next;
          // #125 ExpandSample: the rule asked for a larger sample. Capped at
          // 5x the first sample, as Python's controller does.
          const factor = history.entries[history.entries.length - 1]?.decision?.expandSample;
          if (factor !== null && factor !== undefined) {
            const newCap = Math.trunc(sample.length * factor);
            if (newCap <= 5 * initialSampleHeight) {
              sampleSize = newCap;
              sample = this._takeSample(rows, sampleSize);
            }
          }
          continue;
        }
      }
      // Stop check: GREEN
      if (complexityHealth(profileN) === HealthVerdict.GREEN) {
        history.stopReason = StopReason.GREEN;
        break;
      }
      // Convergence guard (only when prior didn't fire a rule)
      if (history.profileDistanceToPrev() < this.budget.convergeEpsilon) {
        const prev =
          history.entries.length >= 2
            ? history.entries[history.entries.length - 2]
            : null;
        if (prev === null || prev === undefined || prev.decision === null) {
          history.stopReason = StopReason.CONVERGED;
          break;
        }
      }
      if (history.isOscillating()) {
        history.stopReason = StopReason.OSCILLATING;
        break;
      }

      // Provision a fresh IndicatorContext for this iteration. Cheap eager
      // indicators (column priors, sparsity) are memoized; the lazy ones
      // remain lazy until a rule reads them.
      const indicators = new IndicatorContext(sample, configN);
      // Ask the policy for the next config
      const next = this.policy.propose(profileN, configN, history, indicators);
      if (next === null) {
        history.stopReason = StopReason.POLICY_SATISFIED;
        break;
      }
      if (this._configsEqual(next, configN)) {
        history.stopReason = StopReason.POLICY_NO_PROGRESS;
        break;
      }
      configN = next;
    }

    history.elapsedMs = Date.now() - start;
    if (history.stopReason === null) {
      history.stopReason = StopReason.BUDGET_ITERATIONS;
    }

    // Append virtual v0 entry (iteration=-1) so pickCommitted can fall back
    // when every real iteration is worse than the v0 starting point.
    const v0Entry = await this._assembleV0Entry(sample, configV0, history, rows.length);
    if (v0Entry !== null) history.append(v0Entry);

    let bestEntry: HistoryEntry | null = null;
    const corePick = routed
      ? corePickCommitted(history, {
          precisionCollapseFloor: 0.9,
          // #1319: demote entries the precision-anchor rule would still flag,
          // when that rule fired this run.
          demotePrecisionAnchor: history.decisions.some(
            (d) => d.ruleName === "precision_anchor_threshold_raise",
          ),
          ctx: runCtx,
        })
      : NOT_ROUTED;
    if (corePick !== NOT_ROUTED) bestEntry = corePick;
    else bestEntry = history.pickCommitted(0.9);
    if (bestEntry === null) {
      _lastControllerRun = history;
      return { committedConfig: configV0, profile: RED_PROFILE, history };
    }

    // ── Controller v3 planner: pick an execution plan from the committed
    // profile + runtime introspection, mirroring Python's wiring in
    // AutoConfigController.run (after pickCommitted, before finalize). The
    // edge-safe core can't read real RAM/CPU (psutil is Node-only), so it
    // captures a conservative default RuntimeProfile; Node entry points may
    // override by setting history.executionPlan with a real capture. The
    // committed sample blocking signal is extrapolated to full rows.
    history.executionPlan = planExecution(
      bestEntry.profile,
      rows.length,
      this.runtimeProfile,
      { userBackend: this.userBackend },
    );

    _lastControllerRun = history;
    return {
      committedConfig: bestEntry.config,
      profile: bestEntry.profile,
      history,
    };
  }

  // -------------------------------------------------------------------------
  // Internals
  // -------------------------------------------------------------------------

  private _yellowSentinelProfile(nRows: number, userCols: readonly string[]): ComplexityProfile {
    return makeComplexityProfile({
      data: makeDataProfile({
        nRows,
        nCols: userCols.length,
        columnTypes: Object.fromEntries(userCols.map((c) => [c, "unknown" as const])),
      }),
      blocking: makeBlockingProfile({
        nBlocks: Math.max(nRows, 1),
        totalComparisons: Math.max(nRows, 1),
        reductionRatio: 0.9,
        blockSizesP50: 1,
        blockSizesP95: 1,
        blockSizesP99: 1,
        blockSizesMax: 1,
        singletonBlockCount: 0,
        oversizedBlockCount: 0,
      }),
      scoring: makeScoringProfile({
        nPairsScored: 0,
        candidatesCompared: 1,
        dipStatistic: 0.01,
        massAboveThreshold: 0.01,
        massInBorderline: 0.0,
      }),
    });
  }

  private _takeSample(rows: readonly Row[], sampleSize: number): readonly Row[] {
    if (rows.length < this.budget.sampleSkipBelow) return rows;
    const seed = this._seedFor(rows);
    const n = Math.min(sampleSize, rows.length);
    // Deterministic Fisher-Yates-lite based on a fast hash-derived rng.
    const arr = rows.slice();
    const rand = mulberry32(seed);
    for (let i = arr.length - 1; i > 0; i--) {
      const j = Math.floor(rand() * (i + 1));
      const tmp = arr[i]!;
      arr[i] = arr[j]!;
      arr[j] = tmp;
    }
    return arr.slice(0, n);
  }

  private _seedFor(rows: readonly Row[]): number {
    if (rows.length === 0) return 0;
    const cols = Object.keys(rows[0] as object).join(",");
    const key = `${rows.length}|${cols}`;
    let h = 0x811c9dc5;
    for (let i = 0; i < key.length; i++) {
      h ^= key.charCodeAt(i);
      h = Math.imul(h, 0x01000193);
    }
    return h >>> 0;
  }

  private _configsEqual(a: GoldenMatchConfig, b: GoldenMatchConfig): boolean {
    return JSON.stringify(a) === JSON.stringify(b);
  }

  /**
   * Run a sample through the dedupe pipeline and synthesize a
   * ``ComplexityProfile``. Unlike Python this does not use a ProfileEmitter
   * — we derive sub-profile fields directly from the dedupe result.
   */
  private async _assembleProfile(
    sample: readonly Row[],
    config: GoldenMatchConfig,
    iteration: number,
    nRowsFull: number,
  ): Promise<ComplexityProfile> {
    const data = computeDataProfile(sample);
    let scoring = makeScoringProfile();
    let blocking = makeBlockingProfile({ measured: false });
    let cluster = makeClusterProfile();
    // The last blocked matchkey's blocks and admitted scores (Python's blocker
    // and scorer emitters: last write wins). Exact-only configs block nothing,
    // so blocking stays unmeasured and scoring empty, as in Python.
    let blocked: BlockedScoringInfo | null = null;
    const result = await runDedupePipeline(sample, config, {
      onBlockedScoring: (info) => {
        blocked = info;
      },
    });
    if (blocked !== null) {
      const b: BlockedScoringInfo = blocked;
      blocking = blockingProfileFromSizes(
        sample.length,
        b.blockSizes,
        config.blocking?.maxBlockSize ?? 5000,
      );
      scoring = scoringProfileFromScores(b.scores, b.threshold, blocking.totalComparisons);
    }
    if (iteration >= 0) {
      const probe = recallProbe(sample, config, this._seedFor(sample));
      if (probe !== null) scoring = { ...scoring, randomPairAboveThresholdRate: probe };
    }
    cluster = this._clusterFromResult(result.clusters);
    return makeComplexityProfile({
      data,
      blocking,
      scoring,
      cluster,
      meta: makeProfileMeta({
        iteration,
        isSample: true,
        sampleSize: sample.length,
        // The full row count (Python stamps `DataProfile.n_full_rows`): the
        // core's Chao1 cardinality and high-cardinality demotion read it.
        nRowsFull,
      }),
    });
  }

  private _clusterFromResult(
    clusters: ReadonlyMap<number, ClusterInfo>,
  ): ReturnType<typeof makeClusterProfile> {
    const sizes: number[] = [];
    let max = 0;
    for (const c of clusters.values()) {
      sizes.push(c.size);
      if (c.size > max) max = c.size;
    }
    sizes.sort((a, b) => a - b);
    const p50 = sizes[Math.floor(sizes.length / 2)] ?? 0;
    const p99 = sizes[Math.max(0, Math.floor(0.99 * sizes.length) - 1)] ?? 0;
    return makeClusterProfile({
      nClusters: sizes.length,
      clusterSizeP50: p50,
      clusterSizeP99: p99,
      clusterSizeMax: max,
      transitivityRate: clusterTransitivityRate(clusters),
      oversizedClusterCount: 0,
    });
  }

  private async _assembleV0Entry(
    sample: readonly Row[],
    configV0: GoldenMatchConfig,
    history: RunHistory,
    nRowsFull: number,
  ): Promise<HistoryEntry | null> {
    // Re-stamp iter-0 if it already profiled v0.
    if (
      history.entries.length > 0 &&
      history.entries[0]!.error === null &&
      this._configsEqual(history.entries[0]!.config, configV0)
    ) {
      const e0 = history.entries[0]!;
      return {
        iteration: -1,
        config: e0.config,
        profile: e0.profile,
        decision: null,
        error: null,
        wallClockMs: e0.wallClockMs,
      };
    }
    // Slow path: run the v0 config through the sample pipeline.
    const start = Date.now();
    try {
      const profile = await this._assembleProfile(sample, configV0, -1, nRowsFull);
      return {
        iteration: -1,
        config: configV0,
        profile,
        decision: null,
        error: null,
        wallClockMs: Date.now() - start,
      };
    } catch {
      return null;
    }
  }
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * The config as the TS dedupe pipeline sees it: everything but `cluster`,
 * which only records a decision (no TS weak-bridge split). When TS ports the
 * split, drop the exclusion so a split refit is measured again.
 */
function pipelineConfigKey(config: GoldenMatchConfig): string {
  const { cluster: _ignored, ...rest } = config;
  return JSON.stringify(rest);
}

/** Mulberry32 PRNG — pure-JS, no deps, deterministic per seed. */
function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/**
 * The sample's `ScoringProfile` from the last blocked matchkey's admitted
 * scores. Python `scorer._emit_scoring_profile`: the masses and the dip are
 * over the admitted pairs (so `massAboveThreshold` is 1.0 for any non-empty
 * result, the #2673 tautology Python keeps deliberately), `candidatesCompared`
 * is every within-block pair, and `admittedFraction` is the honest share.
 */
export function scoringProfileFromScores(
  scores: readonly number[],
  threshold: number,
  candidatesCompared: number,
): ScoringProfile {
  const histogram = new Array<number>(20).fill(0);
  let above = 0;
  let borderline = 0;
  for (const x of scores) {
    const idx = Math.min(19, Math.max(0, Math.trunc(x * 20)));
    histogram[idx] = histogram[idx]! + 1;
    if (x >= threshold) above += 1;
    if (x >= threshold - 0.1 && x <= threshold + 0.1) borderline += 1;
  }
  const n = scores.length;
  return makeScoringProfile({
    nPairsScored: n,
    candidatesCompared,
    candidatesCounted: true,
    scoreHistogram: histogram,
    dipStatistic: hartiganDip(scores),
    massAboveThreshold: n > 0 ? above / n : 0,
    massInBorderline: n > 0 ? borderline / n : 0,
    ...(candidatesCompared > 0 ? { admittedFraction: Math.min(1, n / candidatesCompared) } : {}),
  });
}

/**
 * Python `AutoConfigController._compute_recall_probe`: score up to 100 random
 * sample pairs with the first weighted matchkey's field scorers and return the
 * share at or above its threshold (`null` when there is no weighted matchkey or
 * fewer than 4 rows). Draws come from mulberry32 rather than CPython's Mersenne
 * Twister, so the rate is numerically equivalent to Python's, not identical.
 */
export function recallProbe(
  sample: readonly Row[],
  config: GoldenMatchConfig,
  seed: number,
  nSamples = 100,
): number | null {
  const mk = (config.matchkeys ?? []).find((m) => m.type === "weighted");
  if (mk === undefined || sample.length < 4) return null;
  const threshold = (mk as { threshold?: number }).threshold || 0.7;
  const rand = mulberry32(seed);
  const n = sample.length;
  const target = Math.min(nSamples, (n * (n - 1)) / 2);
  let above = 0;
  let total = 0;
  let attempts = 0;
  while (total < target && attempts < target * 4) {
    attempts += 1;
    const i = Math.floor(rand() * n);
    const j = Math.floor(rand() * n);
    if (i === j) continue;
    let wsum = 0;
    let wtot = 0;
    for (const f of mk.fields) {
      if (!f.scorer || !f.field) continue;
      const scorer = f.scorer === "ensemble" ? "jaro_winkler" : f.scorer;
      const raw = (r: Row) => {
        const v = (r as Record<string, unknown>)[f.field];
        return v === null || v === undefined ? null : String(v);
      };
      let sc: number | null;
      try {
        sc = scoreField(
          applyTransforms(raw(sample[i]!), f.transforms),
          applyTransforms(raw(sample[j]!), f.transforms),
          scorer,
        );
      } catch {
        continue;
      }
      if (sc === null) continue;
      const w = f.weight || 1.0;
      wsum += sc * w;
      wtot += w;
    }
    if (wtot > 0) {
      total += 1;
      if (wsum / wtot >= threshold) above += 1;
    }
  }
  return total > 0 ? above / total : null;
}

// Re-export StopReason for convenience.
export type { StopReasonType };
