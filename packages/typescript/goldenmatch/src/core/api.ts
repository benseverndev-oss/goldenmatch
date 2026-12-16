/**
 * api.ts — High-level API functions wrapping the pipeline.
 * Edge-safe: no `node:` imports, pure TypeScript only.
 *
 * Ports goldenmatch/_api.py convenience functions.
 */

import type {
  Row,
  GoldenMatchConfig,
  DedupeResult,
  MatchResult,
  MatchkeyConfig,
  MatchkeyField,
  BlockingKeyConfig,
  MemoryConfig,
} from "./types.js";
import type { MemoryStore } from "./memory/types.js";
import {
  makeConfig,
  makeMatchkeyConfig,
  makeMatchkeyField,
  makeBlockingConfig,
} from "./types.js";
import { runDedupePipeline, runMatchPipeline } from "./pipeline.js";
import { scoreField, scorePair, asString } from "./scorer.js";
import { applyTransforms } from "./transforms.js";
import { maybeSuggest, heal, serializeSuggestions } from "./suggest.js";
import { RunContext } from "./outputRun.js";
import { autoConfigureRowsIterate } from "./autoconfig.js";
import { recordConfidence } from "./autoconfigConfidence.js";
import { validateColumns } from "./requiredColumns.js";

// ---------------------------------------------------------------------------
// Options
// ---------------------------------------------------------------------------

export interface DedupeOptions {
  /** Full config object -- takes precedence over shorthand options. */
  readonly config?: GoldenMatchConfig;
  /** Columns for exact matching (creates one exact matchkey per column). */
  readonly exact?: readonly string[];
  /** Columns for fuzzy matching with per-field thresholds. */
  readonly fuzzy?: Readonly<Record<string, number>>;
  /** Blocking key columns (lowercase transform applied). */
  readonly blocking?: readonly string[];
  /** Overall fuzzy threshold (default 0.85). */
  readonly threshold?: number;
  /** Enable LLM scorer for borderline pairs. Requires OPENAI_API_KEY or ANTHROPIC_API_KEY in env. */
  readonly llmScorer?: boolean;
  /** Optional memory store. Used only when `memoryConfig.enabled` is true. */
  readonly memoryStore?: MemoryStore | null;
  /** Memory configuration. When omitted or `enabled: false`, memory is no-op. */
  readonly memoryConfig?: Partial<MemoryConfig>;
  /** Dataset label forwarded to memory hooks. Defaults to "<DataFrame>". */
  readonly derivedDataset?: string;
  /** Surface verified config suggestions on the result (healer).
   *  No-op (graceful-empty) unless the suggest-wasm backend is registered
   *  (the batteries `goldenmatch` entry registers it; `goldenmatch/core`
   *  opts in via `goldenmatch/core/suggest-wasm`). */
  readonly suggest?: boolean;
  /** Apply-and-re-run the healer loop; returns the healed config + trail.
   *  Takes precedence over `suggest`. No-op unless wasm is registered. */
  readonly heal?: boolean;
  /** Collect this run's notices here instead of a fresh context (the CLI
   *  passes one with echo off and prints the notices in its summary). */
  readonly runContext?: RunContext;
}

// ---------------------------------------------------------------------------
// Build config from shorthand options
// ---------------------------------------------------------------------------

function buildConfigFromOptions(options?: DedupeOptions): GoldenMatchConfig {
  if (options?.config) {
    if (options.memoryConfig) {
      return mergeMemory(options.config, options.memoryConfig);
    }
    return options.config;
  }

  const matchkeys: MatchkeyConfig[] = [];
  const threshold = options?.threshold ?? 0.85;

  // Exact matchkeys: one per column
  if (options?.exact) {
    for (const col of options.exact) {
      matchkeys.push(
        makeMatchkeyConfig({
          name: `exact_${col}`,
          type: "exact",
          fields: [
            makeMatchkeyField({
              field: col,
              transforms: ["lowercase", "strip"],
              scorer: "exact",
            }),
          ],
        }),
      );
    }
  }

  // Fuzzy matchkey: all fuzzy columns combined into one weighted matchkey
  if (options?.fuzzy) {
    const fuzzyEntries = Object.entries(options.fuzzy);
    if (fuzzyEntries.length > 0) {
      const fields: MatchkeyField[] = fuzzyEntries.map(([col, weight]) =>
        makeMatchkeyField({
          field: col,
          transforms: ["lowercase", "strip"],
          scorer: "jaro_winkler",
          weight,
        }),
      );
      matchkeys.push(
        makeMatchkeyConfig({
          name: "fuzzy_combined",
          type: "weighted",
          fields,
          threshold,
        }),
      );
    }
  }

  // Blocking config
  let blocking = makeBlockingConfig();
  if (options?.blocking && options.blocking.length > 0) {
    const keys: BlockingKeyConfig[] = options.blocking.map((col) => ({
      fields: [col],
      transforms: ["lowercase", "strip"],
    }));
    blocking = makeBlockingConfig({ keys });
  }

  const partial: Partial<GoldenMatchConfig> = {
    blocking,
    threshold,
  };
  if (matchkeys.length > 0) {
    (partial as Record<string, unknown>).matchkeys = matchkeys;
  }
  if (options?.llmScorer) {
    (partial as Record<string, unknown>).llmScorer = {
      enabled: true,
      autoThreshold: 0.9,
      candidateLo: 0.6,
      candidateHi: 0.9,
      batchSize: 10,
      maxWorkers: 4,
      mode: "pairwise",
    };
  }
  if (options?.memoryConfig) {
    (partial as Record<string, unknown>).memory = buildMemoryConfig(
      options.memoryConfig,
    );
  }
  return makeConfig(partial);
}

function buildMemoryConfig(p: Partial<MemoryConfig>): MemoryConfig {
  return {
    enabled: p.enabled ?? false,
    backend: p.backend ?? "memory",
    ...(p.path !== undefined ? { path: p.path } : {}),
    ...(p.dataset !== undefined ? { dataset: p.dataset } : {}),
    ...(p.reanchor !== undefined ? { reanchor: p.reanchor } : {}),
    ...(p.trust !== undefined ? { trust: p.trust } : {}),
    learning: p.learning ?? {
      thresholdMinCorrections: 10,
      weightsMinCorrections: 50,
    },
  };
}

function mergeMemory(
  cfg: GoldenMatchConfig,
  override: Partial<MemoryConfig>,
): GoldenMatchConfig {
  const base = cfg.memory ?? buildMemoryConfig({});
  const merged: MemoryConfig = {
    enabled: override.enabled ?? base.enabled,
    backend: override.backend ?? base.backend,
    ...(override.path ?? base.path
      ? { path: (override.path ?? base.path) as string }
      : {}),
    ...(override.dataset !== undefined
      ? { dataset: override.dataset }
      : base.dataset !== undefined
        ? { dataset: base.dataset }
        : {}),
    ...(override.reanchor !== undefined
      ? { reanchor: override.reanchor }
      : base.reanchor !== undefined
        ? { reanchor: base.reanchor }
        : {}),
    ...(override.trust !== undefined
      ? { trust: override.trust }
      : base.trust !== undefined
        ? { trust: base.trust }
        : {}),
    learning: override.learning ?? base.learning,
  };
  return { ...cfg, memory: merged };
}

/** Zero-config auto-configuration raised. Surfaces map it to `GM-E007`. */
export class AutoConfigFailedError extends Error {
  override readonly name = "AutoConfigFailedError";
  constructor(override readonly cause: unknown) {
    super(cause instanceof Error ? cause.message : String(cause));
  }
}

/** No config, exact or fuzzy fields: auto-configure, as Python's
 *  `dedupe_df` / `match_df` do (#3388). */
function isZeroConfig(options?: DedupeOptions): boolean {
  return (
    !options?.config &&
    !(options?.exact && options.exact.length > 0) &&
    !(options?.fuzzy && Object.keys(options.fuzzy).length > 0)
  );
}

/**
 * The run's config: from the options, or -- zero-config -- from the
 * auto-config controller, whose verdict becomes the run's `confidence`
 * (GM-W002 on RED). Blocking, memory and LLM options still apply on top.
 */
async function resolveConfig(
  rows: readonly Row[],
  options: DedupeOptions | undefined,
  ctx: RunContext,
): Promise<GoldenMatchConfig> {
  if (!isZeroConfig(options)) return buildConfigFromOptions(options);
  let auto: Awaited<ReturnType<typeof autoConfigureRowsIterate>>;
  try {
    auto = await autoConfigureRowsIterate(rows);
  } catch (err) {
    throw new AutoConfigFailedError(err);
  }
  const { config, profile } = auto;
  recordConfidence(ctx, profile);
  const fromOptions = buildConfigFromOptions(options);
  return {
    ...config,
    ...(options?.blocking && options.blocking.length > 0 ? { blocking: fromOptions.blocking } : {}),
    ...(fromOptions.memory !== undefined ? { memory: fromOptions.memory } : {}),
    ...(fromOptions.llmScorer !== undefined ? { llmScorer: fromOptions.llmScorer } : {}),
  };
}

// ---------------------------------------------------------------------------
// Public API: dedupe
// ---------------------------------------------------------------------------

/**
 * Deduplicate an array of row objects.
 *
 * Shorthand usage:
 * ```ts
 * const result = dedupe(rows, {
 *   exact: ["email"],
 *   fuzzy: { name: 0.85, address: 0.7 },
 *   blocking: ["zip"],
 *   threshold: 0.85,
 * });
 * ```
 *
 * Or provide a full config:
 * ```ts
 * const result = dedupe(rows, { config: myConfig });
 * ```
 */
export async function dedupe(
  rows: readonly Row[],
  options?: DedupeOptions,
): Promise<DedupeResult> {
  const ctx = options?.runContext ?? new RunContext();
  const result = await dedupeRun(rows, options, ctx);
  return {
    ...result,
    notices: [...ctx.notices],
    elapsedMs: ctx.elapsedMs(),
    confidence: ctx.confidence,
  };
}

async function dedupeRun(
  rows: readonly Row[],
  options: DedupeOptions | undefined,
  ctx: RunContext,
): Promise<DedupeResult> {
  const config = await resolveConfig(rows, options, ctx);
  // An explicit config is checked against the input first (GM-E006), as Python
  // does; auto-config only picks columns the input has.
  if (!isZeroConfig(options)) validateColumns(rows, config);
  const result = await runDedupePipeline(rows, config, {
    runContext: ctx,
    ...(options?.memoryStore !== undefined
      ? { memoryStore: options.memoryStore }
      : {}),
    ...(options?.derivedDataset !== undefined
      ? { derivedDataset: options.derivedDataset }
      : {}),
  });

  // Healer surface — advisory block. NEVER throws (mirrors _api.py): any
  // failure leaves the base result (with suggestions: []) intact. The default
  // path is the free, trigger-gated, unverified surface; `suggest`/`heal` are
  // the explicit verified paths.
  try {
    if (options?.heal === true) {
      const healed = await heal(rows, config);
      return {
        ...healed.result,
        config: healed.config,
        suggestions: [],
        healTrail: serializeSuggestions(healed.trail, { verified: true }),
      };
    }

    if (options?.suggest === true) {
      const suggestions = await maybeSuggest(result, rows, config, {
        verify: true,
      });
      return {
        ...result,
        suggestions: serializeSuggestions(suggestions, { verified: true }),
      };
    }

    // Default: free trigger-gated, unverified hint (kill-switch + trigger gate
    // live inside maybeSuggest; backend untouched when either says no).
    const suggestions = await maybeSuggest(result, rows, config, {
      verify: false,
    });
    return {
      ...result,
      suggestions: serializeSuggestions(suggestions, { verified: false }),
    };
  } catch {
    return result;
  }
}

// ---------------------------------------------------------------------------
// Public API: match
// ---------------------------------------------------------------------------

/**
 * Match target rows against reference rows.
 *
 * Same options as `dedupe()`. Returns matched/unmatched target rows.
 */
export async function match(
  target: readonly Row[],
  reference: readonly Row[],
  options?: DedupeOptions,
): Promise<MatchResult> {
  const ctx = options?.runContext ?? new RunContext();
  // Zero-config: auto-configure over both inputs, so the matchkeys and
  // blocking apply across the join (Python passes `reference=`).
  const config = await resolveConfig([...target, ...reference], options, ctx);
  // Python checks each input on its own, so a column missing from either side fails.
  if (!isZeroConfig(options)) {
    validateColumns(target, config);
    validateColumns(reference, config);
  }
  const result = await runMatchPipeline(target, reference, config, {
    runContext: ctx,
    ...(options?.memoryStore !== undefined
      ? { memoryStore: options.memoryStore }
      : {}),
    ...(options?.derivedDataset !== undefined
      ? { derivedDataset: options.derivedDataset }
      : {}),
  });
  return {
    ...result,
    notices: [...ctx.notices],
    elapsedMs: ctx.elapsedMs(),
    confidence: ctx.confidence,
  };
}

// ---------------------------------------------------------------------------
// Public API: scoreStrings
// ---------------------------------------------------------------------------

/**
 * Score two strings using the specified scorer algorithm.
 *
 * @param a - First string.
 * @param b - Second string.
 * @param scorer - Scorer name (default: "jaro_winkler").
 *   Valid scorers: exact, jaro_winkler, levenshtein, token_sort,
 *   soundex_match, dice, jaccard, ensemble.
 * @returns Similarity score between 0.0 and 1.0.
 */
export function scoreStrings(
  a: string,
  b: string,
  scorer: string = "jaro_winkler",
): number {
  const result = scoreField(a, b, scorer);
  return result ?? 0.0;
}

// ---------------------------------------------------------------------------
// Public API: scorePairRecord
// ---------------------------------------------------------------------------

/**
 * Score a pair of row objects across specified fields using weighted
 * aggregation.
 *
 * @param rowA - First row.
 * @param rowB - Second row.
 * @param fields - Field configs specifying which fields to compare,
 *   transforms to apply, scorer to use, and weight.
 * @returns Weighted similarity score between 0.0 and 1.0.
 */
export function scorePairRecord(
  rowA: Row,
  rowB: Row,
  fields: readonly MatchkeyField[],
): number {
  return scorePair(rowA, rowB, fields);
}
