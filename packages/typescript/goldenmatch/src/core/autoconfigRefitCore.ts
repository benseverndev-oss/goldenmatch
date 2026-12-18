/**
 * autoconfigRefitCore.ts — route the auto-config controller's decisions
 * through the shared `autoconfig-core` (migration M3).
 *
 * TS twin of Python `goldenmatch/core/autoconfig_refit_core.py`. The refit rules
 * (Python's full `DEFAULT_RULES`, 19 rules) and their guards, the per-iteration
 * stop check, the commit pick and the health rollup are owned by the Rust core
 * (`autoconfig-core/src/refit`). The controller loop stays here (AC-5): it
 * samples, runs the pipeline and keeps the wall clock; it asks the core what to
 * do with what it measured.
 *
 * Boundary (design doc §3): JSON in, JSON out, nothing bulk. The profile and
 * config cross in the core's snake_case wire shape (Python's
 * `dataclasses.asdict` / `model_dump`); `tfFreqs` tables cross as their
 * truthiness. The core never builds a config: it returns a closed list of
 * edits, applied here to the TS config.
 *
 * Reached only when the opt-in autoconfig wasm backend is registered
 * (`enableAutoconfigWasm()`, decision D4) AND the policy runs the default rule
 * table. Otherwise every entry point returns `NOT_ROUTED` and the caller runs
 * its pure-TS path, which stays the fallback (D5).
 *
 * Edge-safe: no `node:` imports, and no value import of the heavy wasm loader
 * (the backend arrives through the lean registry).
 */
import type {
  BlockingKeyConfig,
  GoldenMatchConfig,
  MatchkeyConfig,
  MatchkeyField,
} from "./types.js";
import type { ComplexityProfile, HealthVerdict, StopReason } from "./complexityProfile.js";
import type { HistoryEntry, PolicyDecision, RunHistory } from "./autoconfigHistory.js";
import type { IndicatorContext } from "./indicators.js";
import { getAutoconfigWasmBackend } from "./autoconfigWasmBackend.js";
import { MatchkeyTypeSwap } from "./config-edits.js";

/** Sentinel: the core was not asked; run the pure-TS path. */
export const NOT_ROUTED: unique symbol = Symbol("NOT_ROUTED");
export type NotRouted = typeof NOT_ROUTED;

interface RefitCore {
  decideRefitJson(inputJson: string): string;
  decideStopJson(inputJson: string): string;
  pickCommittedJson(inputJson: string): string;
  profileHealthJson(profileJson: string): string;
}

/** Kernel calls per entry point since the last reset (the proof counts them). */
export const refitCoreCalls = { decideRefit: 0, decideStop: 0, pickCommitted: 0, profileHealth: 0 };

export function resetRefitCoreCalls(): void {
  refitCoreCalls.decideRefit = 0;
  refitCoreCalls.decideStop = 0;
  refitCoreCalls.pickCommitted = 0;
  refitCoreCalls.profileHealth = 0;
}

/** The registered backend when it carries all four refit entry points. */
export function refitCore(): RefitCore | null {
  const b = getAutoconfigWasmBackend();
  if (
    b === null ||
    b.decideRefitJson === undefined ||
    b.decideStopJson === undefined ||
    b.pickCommittedJson === undefined ||
    b.profileHealthJson === undefined
  ) {
    return null;
  }
  return b as RefitCore;
}

// ---------------------------------------------------------------------------
// Rule tables the core owns
// ---------------------------------------------------------------------------

const _coreOwned = new WeakSet<object>();

/** Mark a rule table as the default one the core owns (Python `CORE_OWNED_RULES`).
 *  Called by `autoconfigRules.ts`; a caller-supplied list stays pure TS. */
export function markCoreOwnedRules(rules: readonly unknown[]): void {
  _coreOwned.add(rules);
}

export function isCoreOwnedRules(rules: readonly unknown[]): boolean {
  return _coreOwned.has(rules);
}

// ---------------------------------------------------------------------------
// Serializers (TS -> the core's wire shape)
// ---------------------------------------------------------------------------

/** JSON for the core, or null when a value cannot cross (NaN / +-Infinity). */
function dumps(obj: unknown): string | null {
  let ok = true;
  const s = JSON.stringify(obj, (_k, v: unknown) => {
    if (typeof v === "number" && !Number.isFinite(v)) ok = false;
    return v;
  });
  return ok ? s : null;
}

/**
 * `dataclasses.asdict(profile)` as the core reads it. Signals the TS controller
 * does not measure cross as Python's own defaults for "not measured":
 * `n_full_rows` from the profile meta, `bridge_edge_count` 0 (TS does not split
 * weak bridges), `max_cluster_size` 0 (the cap-saturation test is skipped, as
 * Python skips it when 0), `zero_label` null.
 */
export function profileToCore(p: ComplexityProfile): Record<string, unknown> {
  const perField: Record<string, unknown> = {};
  for (const [name, fs] of Object.entries(p.matchkey.perField)) {
    perField[name] = { post_transform_cardinality_ratio: fs.postTransformCardinalityRatio };
  }
  const nFull = p.meta.nRowsFull > 0 ? p.meta.nRowsFull : null;
  return {
    data: {
      n_rows: p.data.nRows,
      n_cols: p.data.nCols,
      column_types: p.data.columnTypes,
      cardinality_ratio: p.data.cardinalityRatio,
      null_rate: p.data.nullRate,
      n_full_rows: nFull,
    },
    domain: { confidence: p.domain.confidence, derived_columns: p.domain.derivedColumns },
    matchkey: { per_field: perField },
    blocking: {
      n_blocks: p.blocking.nBlocks,
      total_comparisons: p.blocking.totalComparisons,
      reduction_ratio: p.blocking.reductionRatio,
      block_sizes_p50: p.blocking.blockSizesP50,
      block_sizes_p99: p.blocking.blockSizesP99,
      block_sizes_max: p.blocking.blockSizesMax,
      singleton_block_count: p.blocking.singletonBlockCount,
      measured: p.blocking.measured,
    },
    scoring: {
      n_pairs_scored: p.scoring.nPairsScored,
      candidates_compared: p.scoring.candidatesCompared,
      candidates_counted: p.scoring.candidatesCounted,
      dip_statistic: p.scoring.dipStatistic,
      mass_above_threshold: p.scoring.massAboveThreshold,
      mass_in_borderline: p.scoring.massInBorderline,
      random_pair_above_threshold_rate: p.scoring.randomPairAboveThresholdRate ?? null,
      admitted_fraction: p.scoring.admittedFraction ?? null,
    },
    cluster: {
      n_clusters: p.cluster.nClusters,
      cluster_size_max: p.cluster.clusterSizeMax,
      transitivity_rate: p.cluster.transitivityRate,
      oversized_cluster_count: p.cluster.oversizedClusterCount,
      bridge_edge_count: 0,
      max_cluster_size: 0,
    },
    zero_label: null,
  };
}

function fieldToCore(f: MatchkeyField): Record<string, unknown> {
  return {
    field: f.field,
    transforms: [...f.transforms],
    scorer: f.scorer ?? null,
    weight: f.weight ?? null,
    tf_freqs: f.tfFreqs !== undefined && Object.keys(f.tfFreqs).length > 0,
  };
}

function matchkeyToCore(mk: MatchkeyConfig): Record<string, unknown> {
  return {
    name: mk.name,
    type: mk.type,
    threshold: (mk as { threshold?: number }).threshold ?? null,
    fields: mk.fields.map(fieldToCore),
  };
}

function keyToCore(k: BlockingKeyConfig): Record<string, unknown> {
  return {
    fields: [...k.fields],
    transforms: [...k.transforms],
    field_transforms: k.fieldTransforms ?? null,
  };
}

/** What a new `BlockingKeyConfig` carries besides fields / transforms. */
const BLOCKING_KEY_DEFAULTS = { field_transforms: null };

/** `config_dict`: the TS config in the `model_dump(mode="json")` shape the rules read. */
export function configToCore(cfg: GoldenMatchConfig): Record<string, unknown> {
  const b = cfg.blocking;
  return {
    matchkeys: cfg.matchkeys === undefined ? null : cfg.matchkeys.map(matchkeyToCore),
    match_settings:
      cfg.matchSettings === undefined ? null : { matchkeys: cfg.matchSettings.map(matchkeyToCore) },
    blocking:
      b === undefined
        ? null
        : {
            strategy: b.strategy,
            keys: b.keys.map(keyToCore),
            passes: b.passes === undefined ? null : b.passes.map(keyToCore),
            max_block_size: b.maxBlockSize,
          },
    standardization: cfg.standardization === undefined ? null : { rules: cfg.standardization.rules },
    cluster: cfg.cluster === undefined ? null : { split_weak_bridges: cfg.cluster.splitWeakBridges ?? false },
  };
}

function decisionToCore(d: PolicyDecision | null): Record<string, unknown> | null {
  if (d === null) return null;
  return {
    rule_name: d.ruleName,
    rationale: d.rationale,
    predicts: d.predicts ?? null,
    predicts_direction: d.predictsDirection ?? "up",
  };
}

interface Measured {
  fullPop: Record<string, number | null>;
  overlap: { a: string; b: string; value: number | null }[];
}

function ctxToCore(ctx: IndicatorContext | null, m: Measured): Record<string, unknown> | null {
  if (ctx === null) return null;
  const priors: Record<string, unknown> = {};
  for (const [c, p] of Object.entries(ctx.columnPriors)) {
    priors[c] = { identity_score: p.identityScore, corruption_score: p.corruptionScore };
  }
  const sv = ctx.sparsityVerdict;
  return {
    column_priors: priors,
    is_sparse: sv.isSparse,
    estimated_n_true_pairs: Math.trunc(sv.estimatedNTruePairs),
    df_columns: [...ctx.columns],
    fired: ctx.firedNames(),
    full_pop_matchkey_hits: m.fullPop,
    cross_blocking_overlap: m.overlap,
  };
}

// ---------------------------------------------------------------------------
// Edits (the core's closed vocabulary, applied to the TS config)
// ---------------------------------------------------------------------------

type KeyRef = { keys: number } | { passes: number } | { new: { fields: string[]; transforms: string[] } };

type Edit =
  | { op: "blocking"; strategy?: string; keys?: KeyRef[]; passes?: KeyRef[] }
  | { op: "matchkey_threshold"; index: number; threshold: number }
  | { op: "primary_threshold"; threshold: number }
  | { op: "matchkey_fields"; index: number; keep: number[] }
  | { op: "field_scorer"; index: number; fields: number[]; scorer: string }
  | { op: "drop_matchkeys"; indices: number[] }
  | { op: "split_weak_bridges" }
  | { op: "add_standardization"; column: string; rules: string[] }
  | { op: "matchkey_type_swap"; name: string; target_type: string };

class EditRefused extends Error {}

function resolveKey(cfg: GoldenMatchConfig, r: KeyRef): BlockingKeyConfig {
  const b = cfg.blocking!;
  if ("keys" in r) return b.keys[r.keys]!;
  if ("passes" in r) return (b.passes ?? [])[r.passes]!;
  return { fields: [...r.new.fields], transforms: [...r.new.transforms] };
}

/** Apply the core's edits in order, as Python's `apply_edits` does with `model_copy`. */
export function applyEdits(cfg: GoldenMatchConfig, edits: readonly Edit[]): GoldenMatchConfig {
  let out: GoldenMatchConfig = cfg;
  let mks: MatchkeyConfig[] = [...(cfg.matchkeys ?? [])];
  let mksTouched = false;
  for (const e of edits) {
    switch (e.op) {
      case "blocking": {
        const b = cfg.blocking!;
        out = {
          ...out,
          blocking: {
            ...b,
            ...(e.strategy !== undefined ? { strategy: e.strategy as typeof b.strategy } : {}),
            ...(e.keys !== undefined ? { keys: e.keys.map((r) => resolveKey(cfg, r)) } : {}),
            ...(e.passes !== undefined ? { passes: e.passes.map((r) => resolveKey(cfg, r)) } : {}),
          },
        };
        break;
      }
      case "matchkey_threshold":
        mks[e.index] = { ...mks[e.index]!, threshold: e.threshold } as MatchkeyConfig;
        mksTouched = true;
        break;
      case "primary_threshold": {
        const gm = cfg.matchkeys !== undefined && cfg.matchkeys.length > 0 ? cfg.matchkeys : (cfg.matchSettings ?? []);
        mks = [{ ...gm[0]!, threshold: e.threshold } as MatchkeyConfig, ...gm.slice(1)];
        mksTouched = true;
        break;
      }
      case "matchkey_fields": {
        const mk = mks[e.index]!;
        mks[e.index] = { ...mk, fields: e.keep.map((j) => mk.fields[j]!) } as MatchkeyConfig;
        mksTouched = true;
        break;
      }
      case "field_scorer": {
        const mk = mks[e.index]!;
        const which = new Set(e.fields);
        mks[e.index] = {
          ...mk,
          fields: mk.fields.map((f, j) => (which.has(j) ? { ...f, scorer: e.scorer } : f)),
        } as MatchkeyConfig;
        mksTouched = true;
        break;
      }
      case "drop_matchkeys": {
        const drop = new Set(e.indices);
        mks = mks.filter((_m, j) => !drop.has(j));
        mksTouched = true;
        break;
      }
      case "split_weak_bridges":
        out = { ...out, cluster: { ...(cfg.cluster ?? {}), splitWeakBridges: true } };
        break;
      case "add_standardization":
        out = {
          ...out,
          standardization: { rules: { ...(cfg.standardization?.rules ?? {}), [e.column]: [...e.rules] } },
        };
        break;
      case "matchkey_type_swap": {
        const swapped = new MatchkeyTypeSwap(e.name, e.target_type).apply(cfg);
        if (swapped === null) throw new EditRefused(e.name);
        return swapped;
      }
      default:
        throw new Error(`unknown refit edit op ${JSON.stringify(e)}`);
    }
  }
  return mksTouched ? { ...out, matchkeys: mks } : out;
}

// ---------------------------------------------------------------------------
// decide_refit
// ---------------------------------------------------------------------------

/** The policy state the core route reads and writes (#127 `last_fire`). */
export interface RefitPolicyState {
  lastFire: readonly [string, string] | null;
}

type RefitOut =
  | { kind: "need"; indicator: string; args: string[] }
  | { kind: "satisfied"; mark_fired: string[] }
  | {
      kind: "propose";
      rule_index: number;
      targets: string[];
      rule_name: string;
      rationale: string;
      config_diff: Record<string, unknown>;
      predicts: string | null;
      predicts_direction: "up" | "down";
      expand_sample: number | null;
      edits: Edit[];
      mark_fired: string[];
    };

/**
 * `HeuristicRefitPolicy.propose` through the core. Returns the next config,
 * `null` (satisfied), or `NOT_ROUTED`.
 */
export function corePropose(
  state: RefitPolicyState,
  profile: ComplexityProfile,
  current: GoldenMatchConfig,
  history: RunHistory,
  ctx: IndicatorContext | null,
): GoldenMatchConfig | null | NotRouted {
  const core = refitCore();
  if (core === null) return NOT_ROUTED;
  const measured: Measured = { fullPop: {}, overlap: [] };
  const base = {
    profile: profileToCore(profile),
    config: configToCore(current),
    blocking_key_defaults: BLOCKING_KEY_DEFAULTS,
    history: history.entries.map((e) => ({
      profile: profileToCore(e.profile),
      decision: decisionToCore(e.decision),
    })),
    last_fire: state.lastFire === null ? null : [...state.lastFire],
  };
  const skip: string[] = [];
  // Each round-trip finishes, or adds one measurement or one refused rule.
  for (let round = 0; round < 64; round++) {
    const payload = dumps({ ...base, ctx: ctxToCore(ctx, measured), skip_rules: skip });
    if (payload === null) return NOT_ROUTED;
    refitCoreCalls.decideRefit += 1;
    const out = JSON.parse(core.decideRefitJson(payload)) as RefitOut;
    if (out.kind === "need") {
      if (ctx === null) throw new Error("autoconfig-core asked for an indicator without a context");
      if (out.indicator === "full_pop_matchkey_hits") {
        const col = out.args[0]!;
        measured.fullPop[col] = ctx.fullPopHits(col);
      } else {
        const [a, b] = out.args as [string, string];
        measured.overlap.push({ a, b, value: ctx.crossBlockingOverlap(a, b) });
      }
      continue;
    }
    for (const name of out.mark_fired) ctx?.markFired(name);
    if (out.kind === "satisfied") return null;
    let next: GoldenMatchConfig;
    try {
      next = applyEdits(current, out.edits);
    } catch (err) {
      if (err instanceof EditRefused) {
        skip.push(out.rule_name);
        continue;
      }
      throw err;
    }
    const decision: PolicyDecision = {
      ruleName: out.rule_name,
      rationale: out.rationale,
      configDiff: out.config_diff,
      predicts: out.predicts,
      predictsDirection: out.predicts_direction,
      targets: out.targets,
      expandSample: out.expand_sample,
    };
    state.lastFire = [decision.ruleName, decision.rationale];
    if (history.entries.length > 0) history.entries[history.entries.length - 1]!.decision = decision;
    return next;
  }
  throw new Error("autoconfig_decide_refit did not settle");
}

// ---------------------------------------------------------------------------
// decide_stop / pick_committed / profile_health
// ---------------------------------------------------------------------------

/** The controller's GREEN / CONVERGED / OSCILLATING check: a `StopReason`,
 *  `null` (ask the policy), or `NOT_ROUTED`. */
export function coreStopCheck(
  history: RunHistory,
  iteration: number,
  convergeEpsilon: number,
): StopReason | null | NotRouted {
  const core = refitCore();
  if (core === null) return NOT_ROUTED;
  const payload = dumps({
    iteration,
    converge_epsilon: convergeEpsilon,
    entries: history.entries.map((e) => ({
      profile: profileToCore(e.profile),
      // RunHistory.isOscillating's own config identity.
      config_sig: JSON.stringify(e.config),
      rule_name: e.decision?.ruleName ?? null,
    })),
  });
  if (payload === null) return NOT_ROUTED;
  refitCoreCalls.decideStop += 1;
  const out = JSON.parse(core.decideStopJson(payload)) as { stop: StopReason | null };
  return out.stop;
}

/** `RunHistory.pickCommitted` through the core: the entry, `null` (every entry
 *  errored), or `NOT_ROUTED`. */
export function corePickCommitted(
  history: RunHistory,
  opts: {
    precisionCollapseFloor: number | null;
    demotePrecisionAnchor: boolean;
    ctx: IndicatorContext | null;
  },
): HistoryEntry | null | NotRouted {
  const core = refitCore();
  if (core === null) return NOT_ROUTED;
  const f = opts.precisionCollapseFloor;
  if (f !== null && !(f >= 0 && f <= 1)) return NOT_ROUTED; // the pure path throws
  const payload = dumps({
    entries: history.entries.map((e) => ({
      iteration: e.iteration,
      errored: e.error !== null,
      profile: profileToCore(e.profile),
      config: opts.demotePrecisionAnchor ? configToCore(e.config) : null,
    })),
    precision_collapse_floor: f,
    // Python's default-on zero-label commit; TS profiles carry no zero_label,
    // so the core falls through to the -mass_separation tiebreak.
    use_zero_label_confidence: true,
    demote_precision_anchor: opts.demotePrecisionAnchor,
    ctx: opts.demotePrecisionAnchor ? ctxToCore(opts.ctx, { fullPop: {}, overlap: [] }) : null,
  });
  if (payload === null) return NOT_ROUTED;
  refitCoreCalls.pickCommitted += 1;
  const idx = (JSON.parse(core.pickCommittedJson(payload)) as { index: number | null }).index;
  return idx === null ? null : history.entries[idx]!;
}

/** `ComplexityProfile.health()` through the core, or `NOT_ROUTED`. */
export function coreProfileHealth(p: ComplexityProfile): HealthVerdict | NotRouted {
  const core = refitCore();
  if (core === null) return NOT_ROUTED;
  const payload = dumps(profileToCore(p));
  if (payload === null) return NOT_ROUTED;
  refitCoreCalls.profileHealth += 1;
  return (JSON.parse(core.profileHealthJson(payload)) as { health: HealthVerdict }).health;
}
