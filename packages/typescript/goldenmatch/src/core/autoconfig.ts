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
import type { UnionColumn } from "./blockingUnion.js";
import { tryStrongIdUnion } from "./blockingUnionMeasure.js";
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
// Name-based classification patterns (authoritative over data profiling for
// some signals — matches Python's _DATE_PATTERNS / _GEO_PATTERNS behavior).
// ---------------------------------------------------------------------------

const EMAIL_NAME_PATTERNS = [/email/i, /e_mail/i, /e-mail/i];
const PHONE_NAME_PATTERNS = [/phone/i, /tel(?!e)/i, /mobile/i, /cell/i];
const NAME_NAME_PATTERNS = [/name/i, /first/i, /last/i, /full_name/i, /surname/i];
const ZIP_NAME_PATTERNS = [/zip/i, /postal/i, /postcode/i];
const GEO_NAME_PATTERNS = [
  /^city/i,
  /city_desc/i,
  /^state/i,
  /state_cd/i,
  /county/i,
  /country/i,
  /^region/i,
  /province/i,
];
const DATE_NAME_PATTERNS = [
  /date/i,
  /created/i,
  /modified/i,
  /updated/i,
  /_at$/i,
  /birth(?!_year)/i, // "birth" but not "birth_year" — year takes precedence
  /dob/i,
];
const YEAR_NAME_PATTERNS = [/(^|_)(year|yr)(_|$)/i];
const ID_NAME_PATTERNS = [
  /^id$/i,
  /_id$/i,
  /uuid/i,
  /guid/i,
  // v0.3 additions — targeted suffixes + whole-name anchors. Deliberately
  // NOT adding /_(no|num)$/ alone — would false-positive on yes_no, num_kids.
  /_(ref|ref_num|reg_num|account_no|account_num|account)$/i,
  /^(account_no|account_num)$/i,
  /^guid_/i,
  /^uuid_/i,
];

// Re-exported for consumers that wanted the spec-level constants.
export const EMAIL_PATTERNS = EMAIL_NAME_PATTERNS;
export const PHONE_PATTERNS = PHONE_NAME_PATTERNS;
export const NAME_PATTERNS = NAME_NAME_PATTERNS;
export const ZIP_PATTERNS = ZIP_NAME_PATTERNS;
export const GEO_PATTERNS = GEO_NAME_PATTERNS;
export const DATE_PATTERNS = DATE_NAME_PATTERNS;
export const ID_PATTERNS = ID_NAME_PATTERNS;

function nameMatches(name: string, patterns: readonly RegExp[]): boolean {
  return patterns.some((re) => re.test(name));
}

// ---------------------------------------------------------------------------
// Column classification (authoritative: date > geo > name heuristics)
// ---------------------------------------------------------------------------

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
  | "numeric"
  | "text";

/** Exported for the cross-engine auto-config conformance test only. */
export function classifyColumn(profile: ColumnProfile): ClassifiedKind {
  const name = profile.name;

  // Cardinality guard (spec §5.2) — a column where virtually every value is
  // unique cannot be a phone, zip, or numeric feature UNLESS its name
  // explicitly asserts it (e.g. "phone" or "zip"). Scoped to samples >= 10
  // to avoid false positives on tiny fixtures. Only overrides data-heuristic
  // classifications; explicit name patterns still win below.
  if (
    profile.totalCount >= 10 &&
    profile.cardinalityRatio >= 0.95 &&
    !nameMatches(name, EMAIL_NAME_PATTERNS) &&
    !nameMatches(name, PHONE_NAME_PATTERNS) &&
    !nameMatches(name, ZIP_NAME_PATTERNS) &&
    !nameMatches(name, NAME_NAME_PATTERNS) &&
    !nameMatches(name, GEO_NAME_PATTERNS) &&
    !nameMatches(name, DATE_NAME_PATTERNS) &&
    !nameMatches(name, YEAR_NAME_PATTERNS) &&
    profile.inferredType !== "year" &&
    (profile.inferredType === "phone" ||
      profile.inferredType === "zip" ||
      profile.inferredType === "numeric")
  ) {
    return "id";
  }

  // Year checked before date so "birth_year" routes to year, not date.
  if (nameMatches(name, YEAR_NAME_PATTERNS)) return "year";
  if (profile.inferredType === "year") return "year";

  // Date is checked first so that date-like columns never get misclassified
  // as phones by the profiler's value heuristic.
  if (nameMatches(name, DATE_NAME_PATTERNS)) return "date";
  if (profile.inferredType === "date") return "date";

  if (nameMatches(name, GEO_NAME_PATTERNS)) return "geo";
  if (profile.inferredType === "geo") return "geo";

  if (nameMatches(name, EMAIL_NAME_PATTERNS) || profile.inferredType === "email") {
    return "email";
  }
  if (nameMatches(name, PHONE_NAME_PATTERNS) || profile.inferredType === "phone") {
    return "phone";
  }
  if (nameMatches(name, ZIP_NAME_PATTERNS) || profile.inferredType === "zip") {
    return "zip";
  }
  // Multi-name (delimited author/entity list) checked before plain name so
  // "authors" column with comma-separated values routes to token_sort, not
  // jaro_winkler.
  if (profile.inferredType === "multi_name") return "multi_name";
  if (nameMatches(name, NAME_NAME_PATTERNS) || profile.inferredType === "name") {
    return "name";
  }
  if (nameMatches(name, ID_NAME_PATTERNS) || profile.inferredType === "identifier") {
    return "id";
  }
  // Address routes to its own kind (token_sort @ 0.8) rather than collapsing
  // into the free-text bucket (token_sort @ 0.5). Description stays free-text.
  if (profile.inferredType === "address") return "address";
  if (profile.inferredType === "numeric") return "numeric";
  return "text";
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

/** Default block-size ceiling for scale-safety, matching TS blocking configs. */
const BLOCKING_MAX_SAFE_BLOCK = 1000;

function buildBlocking(
  profiles: readonly ColumnProfile[],
  rows: readonly Row[] = [],
): BlockingConfig {
  // Python parity (Gap #1): exact-pool gates (null + cardinality) apply ONLY
  // to exact candidates, NOT to name columns. Python DEFAULT_BLOCKING_MAX_RATIO=0.5.
  const MAX_NULL = 0.2;
  const MAX_EXACT_CARD = 0.5; // Python DEFAULT_BLOCKING_MAX_RATIO
  const exactEligible: ColumnProfile[] = [];
  const nameCols: ColumnProfile[] = [];

  for (const p of profiles) {
    const kind = classifyColumn(p);
    if (kind === "email" || kind === "phone" || kind === "zip" || kind === "id" || kind === "year") {
      // exact pool: null + cardinality gated (Python applies BOTH only here)
      if (p.nullRate <= MAX_NULL && p.cardinalityRatio <= MAX_EXACT_CARD) {
        exactEligible.push(p);
      }
    } else if (kind === "name") {
      // name pool: NO null gate, NO cardinality gate (Python parity — required for sparse_people)
      nameCols.push(p);
    }
  }

  if (exactEligible.length > 0) {
    // Pick highest-cardinality.
    const sorted = exactEligible
      .slice()
      .sort((a, b) => b.cardinalityRatio - a.cardinalityRatio);
    const best = sorted[0]!;
    const kind = classifyColumn(best);
    const transforms: string[] =
      kind === "email" ? ["lowercase", "strip"] : ["strip"];
    return makeBlockingConfig({
      strategy: "static",
      keys: [{ fields: [best.name], transforms }],
      maxBlockSize: 1000,
      skipOversized: true,
    });
  }

  // #1207 (via #1317): per-identifier blocking UNION. Reached only when no single
  // exact key cleared the null ceiling (exactEligible empty) — the null-sparse
  // multi-source strong-id shape where a name-only fallback silently loses recall
  // vs Python. Prefer a UNION of one pass per strong id + name+geo, whose
  // OR-coverage restores the population the single key drops. Emitted before the
  // name fallback so it wins; falls through unchanged when it can't reach the
  // coverage target or < 2 passes survive. Decision lives in the shared core
  // (`blockingUnion.ts`); the host measures coverage + per-pass scale-safety
  // (`blockingUnionMeasure.ts`). Needs the rows (aggregates alone can't carry
  // OR-coverage), so this only fires when `buildBlocking` was given rows.
  if (rows.length > 0) {
    const unionCols: UnionColumn[] = profiles.map((p) => ({
      name: p.name,
      colType: p.inferredType,
      nullRate: p.nullRate,
      cardinalityRatio: p.cardinalityRatio,
    }));
    const union = tryStrongIdUnion(unionCols, rows, BLOCKING_MAX_SAFE_BLOCK);
    if (union !== null) {
      return makeBlockingConfig({
        strategy: "multi_pass",
        keys: union.keys.map((k) => ({ fields: [...k.fields], transforms: [...k.transforms] })),
        passes: union.passes.map((p) => ({ fields: [...p.fields], transforms: [...p.transforms] })),
        maxBlockSize: union.maxBlockSize,
        skipOversized: true,
      });
    }
  }

  if (nameCols.length > 0) {
    // Python parity (Gap #2): secondary-name passes added when >= 2 name columns.
    // Python prefers a column matching strict _NAME_PATTERNS, else name_cols[0].
    const bestName = nameCols[0]!.name;

    let secondaryName: string | null = null;
    if (nameCols.length >= 2) {
      const sec = nameCols.find((p) => p.name !== bestName);
      if (sec) secondaryName = sec.name;
    }

    const passes: BlockingKeyConfig[] = [
      { fields: [bestName], transforms: ["lowercase", "substring:0:5"] },
      { fields: [bestName], transforms: ["lowercase", "soundex"] },
      { fields: [bestName], transforms: ["lowercase", "token_sort", "substring:0:8"] },
    ];
    if (secondaryName !== null) {
      passes.push({ fields: [secondaryName], transforms: ["lowercase", "soundex"] });
      passes.push({ fields: [secondaryName], transforms: ["lowercase", "substring:0:5"] });
    }

    return makeBlockingConfig({
      strategy: "multi_pass",
      keys: [{ fields: [bestName], transforms: ["lowercase", "soundex"] }],
      passes,
      maxBlockSize: 1000,
      skipOversized: true,
    });
  }

  // Last-resort fallback: first usable column.
  for (const p of profiles) {
    if (p.nullRate > MAX_NULL) continue;
    if (p.cardinalityRatio >= 0.95) continue;
    if (p.cardinalityRatio < 0.01) continue;
    return makeBlockingConfig({
      strategy: "static",
      keys: [{ fields: [p.name], transforms: ["lowercase", "substring:0:5"] }],
      maxBlockSize: 1000,
      skipOversized: true,
    });
  }

  return makeBlockingConfig({
    strategy: "static",
    keys: profiles.length > 0
      ? [{ fields: [profiles[0]!.name], transforms: [] }]
      : [],
    maxBlockSize: 1000,
    skipOversized: true,
  });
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
}> {
  const { AutoConfigController } = await import("./autoconfigController.js");
  const { HeuristicRefitPolicy } = await import("./autoconfigPolicy.js");
  const { DEFAULT_RULES_V1_7_V1_8 } = await import("./autoconfigRules.js");
  const controller = new AutoConfigController({
    policy: new HeuristicRefitPolicy(DEFAULT_RULES_V1_7_V1_8),
  });
  const out = await controller.run(rows);
  return { config: out.committedConfig, profile: out.profile, history: out.history };
}
