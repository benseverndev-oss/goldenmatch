/**
 * autoconfig.ts — Auto-generate a GoldenMatch config from sample data.
 * Edge-safe: no `node:` imports.
 *
 * Ports goldenmatch/core/autoconfig.py. Profiles the rows, classifies
 * columns, and builds exact/weighted matchkeys + blocking config.
 */

import type {
  Row,
  GoldenMatchConfig,
  MatchkeyConfig,
  MatchkeyField,
  BlockingKeyConfig,
  BlockingConfig,
} from "./types.js";
import {
  makeConfig,
  makeMatchkeyConfig,
  makeMatchkeyField,
  makeBlockingConfig,
  makeGoldenRulesConfig,
} from "./types.js";
import { profileRows, type ColumnProfile, type DatasetProfile } from "./profiler.js";
import {
  blockingConfigFromCore,
  decideBlockingPromotion,
  resolveBlocking,
} from "./autoconfigBlockingCore.js";
import { detectDomain } from "./domain.js";
import { preflight, ConfigValidationError } from "./autoconfigVerify.js";
import { resolveFields, type FieldColumnJson } from "./autoconfigFieldsCore.js";
import { buildCompositeMatchkeys } from "./autoconfigCompositeCore.js";

// ---------------------------------------------------------------------------
// Options
// ---------------------------------------------------------------------------

export interface AutoconfigOptions {
  readonly llmProvider?: string;
  readonly llmAuto?: boolean;
  /** If true, stamps `_strictAutoconfig: true` onto the returned config so
   *  postflight skips threshold auto-adjustment. */
  readonly strict?: boolean;
  /** If true, preflight preserves `embedding` / `record_embedding` scorers
   *  instead of demoting them. Use when callers have opted into remote
   *  model downloads. */
  readonly allowRemoteAssets?: boolean;
  /** v0.5.0 (Python v1.7 parity): when ``true``, route the result through the
   *  iterative ``AutoConfigController`` instead of returning the single-pass
   *  heuristic config. Default ``false`` to preserve pre-0.5.0 behavior. */
  readonly iterate?: boolean;
}

// ---------------------------------------------------------------------------
// Column classification: the core's `classify_columns` col_type, verbatim
// ---------------------------------------------------------------------------

/**
 * The classifier's verdict in auto-config's vocabulary: the core's `col_type`
 * with `identifier` spelled `id` and `string` spelled `text`.
 */
export type ClassifiedKind =
  | "email"
  | "phone"
  | "zip"
  | "geo"
  | "date"
  | "year"
  | "name"
  | "multi_name"
  | "id"
  | "address"
  | "description"
  | "numeric"
  | "text";

/**
 * A column's kind. M2: this is `classify_columns` (autoconfig-core, the
 * classifier Python runs), reached through `profileRows`; TS no longer layers
 * its own column-name overrides on top, which is what made biblio `title` and
 * product `description` `string` here where Python says `description`.
 */
export function classifyColumn(profile: ColumnProfile): ClassifiedKind {
  switch (profile.inferredType) {
    case "identifier":
      return "id";
    case "string":
      return "text";
    default:
      return profile.inferredType;
  }
}

// ---------------------------------------------------------------------------
// Heuristic builders
// ---------------------------------------------------------------------------

/** TS classifier kind -> the Python `col_type` the field and composite decisions key on. */
function fieldColTypeFor(kind: ClassifiedKind): string {
  switch (kind) {
    case "id":
      return "identifier";
    case "text":
      return "string";
    default:
      return kind; // email phone zip geo name multi_name address date year numeric
  }
}

/** Python ``_adaptive_threshold`` parity. */
function adaptiveThreshold(fields: readonly MatchkeyField[]): number {
  const exactScorers = new Set(["exact"]);
  const embeddingScorers = new Set(["embedding", "record_embedding"]);
  const scorers = new Set<string>();
  for (const f of fields) if (f.scorer) scorers.add(f.scorer);
  let allExact = scorers.size > 0;
  for (const s of scorers) if (!exactScorers.has(s)) allExact = false;
  if (allExact) return 0.95;
  for (const s of scorers) if (embeddingScorers.has(s)) return 0.7;
  if (fields.length === 1) return 0.85;
  return 0.8;
}

/**
 * The exact matchkeys and the weighted matchkey, from the shared field decision
 * (`decide_fields`, migration M4): the wasm core when `enableAutoconfigWasm()`
 * registered it, else the pure-TS port pinned to it (`autoconfigFieldsCore.ts`).
 * The host keeps the classification (TS's own, until M2), the threshold ladder
 * and the matchkey assembly.
 */
function buildFieldMatchkeys(profiles: readonly ColumnProfile[]): {
  exact: MatchkeyConfig[];
  weighted: MatchkeyConfig | null;
} {
  const columns: FieldColumnJson[] = profiles.map((p) => ({
    name: p.name,
    col_type: fieldColTypeFor(classifyColumn(p)),
    confidence: p.confidence,
    null_rate: p.nullRate,
    cardinality_ratio: p.cardinalityRatio,
    // TS profiles the whole frame, so the ratio is already the full-frame one.
    full_cardinality_ratio: null,
    avg_len: p.avgLength,
    sample_values: [...p.sampleValues],
  }));
  const decided = resolveFields(columns);

  // Python emits exact MatchkeyField with field+transforms only (scorer and
  // weight default to None on the Pydantic side). TS `MatchkeyField` requires
  // non-optional scorer/weight; stamp "exact"/1.0 (the parity test normalizes).
  const exact = decided.exact.map((f) =>
    makeMatchkeyConfig({
      name: `exact_${f.field}`,
      type: "exact",
      fields: [
        makeMatchkeyField({ field: f.field, transforms: f.transforms, scorer: "exact", weight: 1.0 }),
      ],
    }),
  );

  // `tf` (the per-dataset name-frequency table) is not attached: the TS
  // name_freq_weighted_jw scorer does not read one.
  const fields: MatchkeyField[] = decided.weighted.map((f) =>
    f.field === null
      ? { field: "__record__", scorer: f.scorer, weight: f.weight, transforms: [], columns: f.columns ?? [] }
      : { field: f.field, scorer: f.scorer, weight: f.weight, transforms: f.transforms },
  );
  const weighted =
    fields.length === 0
      ? null
      : makeMatchkeyConfig({
          name: "fuzzy_match",
          type: "weighted",
          fields,
          threshold: adaptiveThreshold(fields),
          rerank: false,
        });
  return { exact, weighted };
}

/**
 * The blocking config auto-config picks. Migration M7: the decision is owned by
 * `autoconfig-core` (`blocking.rs`, Python's `build_blocking`), reached through
 * the wasm backend when registered, else its pure-TS port; this host answers the
 * core's measurement asks over the rows (`autoconfigBlockingCore.ts`). The
 * adaptive / learned promotions follow, as `_legacy_auto_configure_v0` applies
 * them.
 */
function buildBlocking(
  profiles: readonly ColumnProfile[],
  rows: readonly Row[] = [],
): BlockingConfig {
  if (profiles.length === 0 || rows.length === 0) {
    return makeBlockingConfig({ strategy: "static", keys: [], maxBlockSize: 1000, skipOversized: true });
  }
  const { config } = resolveBlocking(rows, profiles);
  let blocking = blockingConfigFromCore(config);
  const promo = decideBlockingPromotion({
    strategy: blocking.strategy,
    has_keys: blocking.keys.length > 0,
    passes: (blocking.passes ?? []).map((p) => ({ fields: [...p.fields] })),
    max_block_size: blocking.maxBlockSize,
    n_rows: rows.length,
    total_rows: rows.length,
    native_scoring: false,
    col_types: Object.fromEntries(profiles.map((p) => [p.name, p.inferredType])),
  });
  if (promo.adaptive) blocking = { ...blocking, strategy: "adaptive" };
  if (promo.learned !== null) {
    blocking = {
      ...blocking,
      strategy: "learned",
      learnedSampleSize: promo.learned.learned_sample_size,
      learnedMinRecall: promo.learned.learned_min_recall,
      skipOversized: true,
      maxBlockSize: promo.learned.max_block_size,
    };
  }
  return blocking;
}

// ---------------------------------------------------------------------------
// Public entry points
// ---------------------------------------------------------------------------

/**
 * Build a GoldenMatchConfig by profiling the provided rows.
 *
 * Mirrors goldenmatch.core.autoconfig.auto_configure_df. Does not apply
 * standardization rules directly — callers can merge them onto the result.
 */
export function autoConfigureRows(
  rows: readonly Row[],
  options?: AutoconfigOptions,
): GoldenMatchConfig {
  const profile: DatasetProfile = profileRows(rows);
  const profiles = profile.columns;

  const { exact: exactKeys, weighted: weighted0 } = buildFieldMatchkeys(profiles);
  let weighted = weighted0;

  // Python parity: post-build adaptive threshold adjustment based on data
  // quality of the fuzzy fields.  avg_null > 0.15 → drop by 0.05 (floor 0.5);
  // else avg_len < 5 → raise by 0.05 (cap 0.95).
  if (weighted && weighted.type === "weighted") {
    const profileByName: Record<string, ColumnProfile> = {};
    for (const p of profiles) profileByName[p.name] = p;
    const fuzzyProfiles: ColumnProfile[] = [];
    for (const f of weighted.fields) {
      const pp = profileByName[f.field];
      if (pp !== undefined) fuzzyProfiles.push(pp);
    }
    if (fuzzyProfiles.length > 0) {
      const avgNull =
        fuzzyProfiles.reduce((acc, p) => acc + p.nullRate, 0) /
        fuzzyProfiles.length;
      const avgLen =
        fuzzyProfiles.reduce((acc, p) => acc + p.avgLength, 0) /
        fuzzyProfiles.length;
      const current = weighted.threshold;
      let next = current;
      if (avgNull > 0.15) {
        next = Math.max(current - 0.05, 0.5);
      } else if (avgLen < 5) {
        next = Math.min(current + 0.05, 0.95);
      }
      if (next !== current) {
        weighted = { ...weighted, threshold: +next.toFixed(2) };
      }
    }
  }

  // Composite identity matchkeys (name + date anchor), OR'd after the
  // single-field exact keys as Python's build_matchkeys does (M5:
  // autoconfig-core owns the decision; see autoconfigCompositeCore.ts). It
  // reads the column profiles only, not the field decision above.
  const composites = buildCompositeMatchkeys(
    profiles.map((p) => ({
      name: p.name,
      col_type: fieldColTypeFor(classifyColumn(p)),
      null_rate: p.nullRate,
      cardinality_ratio: p.cardinalityRatio,
    })),
    rows,
  );
  const matchkeys: MatchkeyConfig[] = [...exactKeys, ...composites];
  if (weighted) matchkeys.push(weighted);

  const blocking = buildBlocking(profiles, rows);
  const goldenRules = makeGoldenRulesConfig({ defaultStrategy: "most_complete" });

  const config = makeConfig({
    matchkeys,
    blocking,
    goldenRules,
    threshold: 0.85,
    ...(options?.llmAuto !== undefined ? { llmAuto: options.llmAuto } : {}),
  });

  // Stash domain profile for preflight's domain-extracted column auto-repair
  // (Check 1). Confidence threshold matches Python — below 0.7 we do not
  // trust the detection enough to flip on config.domain automatically.
  const rowColumns = rows.length > 0 ? Object.keys(rows[0] as object) : [];
  const domainProfile = rowColumns.length > 0 ? detectDomain(rowColumns) : null;
  if (domainProfile !== null && domainProfile.confidence > 0.7) {
    (config as GoldenMatchConfig)._domainProfile = domainProfile;
  }

  const { report, config: repaired } = preflight(rows, config, {
    profiles,
    allowRemoteAssets: options?.allowRemoteAssets ?? false,
  });
  if (report.hasErrors) {
    throw new ConfigValidationError(report);
  }
  (repaired as GoldenMatchConfig)._preflightReport = report;
  if (options?.strict === true) {
    (repaired as GoldenMatchConfig)._strictAutoconfig = true;
  }
  return repaired;
}

/**
 * Convenience alias for API parity with the Python function that starts
 * from "files" (which, in edge-safe land, means pre-loaded row arrays).
 */
export function autoConfigure(
  rows: readonly Row[],
  options?: AutoconfigOptions,
): GoldenMatchConfig {
  return autoConfigureRows(rows, options);
}

/**
 * Iterative auto-config (Python v1.7 parity). Runs the
 * ``AutoConfigController`` and returns its committed config, complexity
 * profile, and full run history. Use this when ``options.iterate`` would
 * have been ``true`` but you also want access to the controller telemetry.
 *
 * Returns a Promise — the underlying TS dedupe pipeline is async.
 */
export async function autoConfigureRowsIterate(
  rows: readonly Row[],
  _options?: AutoconfigOptions,
): Promise<{
  config: GoldenMatchConfig;
  profile: import("./complexityProfile.js").ComplexityProfile;
  history: import("./autoconfigHistory.js").RunHistory;
  /** M6: the columns the GoldenCheck preflight detectors took out of the
   *  candidate pool before the controller ran (Python `_LAST_AUTOCONFIG_EXCLUSIONS`). */
  exclusions: import("./autoconfigExclusionsCore.js").ExcludedColumnJson[];
}> {
  const { AutoConfigController } = await import("./autoconfigController.js");
  const { HeuristicRefitPolicy } = await import("./autoconfigPolicy.js");
  const { DEFAULT_RULES_V1_7_V1_8 } = await import("./autoconfigRules.js");
  const { applyAutoconfigExclusions } = await import("./autoconfigExclusionsCore.js");
  // M6: Python's `auto_configure_df` drops the excluded columns before its
  // controller starts, so no iteration or committed config can reference them.
  const { rows: candidates, exclusions } = applyAutoconfigExclusions(rows);
  const controller = new AutoConfigController({
    policy: new HeuristicRefitPolicy(DEFAULT_RULES_V1_7_V1_8),
  });
  const out = await controller.run(candidates);
  return {
    config: out.committedConfig,
    profile: out.profile,
    history: out.history,
    exclusions,
  };
}
