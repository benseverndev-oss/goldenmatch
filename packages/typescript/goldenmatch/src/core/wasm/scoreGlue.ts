/**
 * scoreGlue.ts — the ONE adapter from score-wasm's wasm-bindgen exports to a
 * `ScorerBackend`, shared by both ways the kernel gets loaded:
 *   - the opt-in async loader (`loader.ts`, `enableWasm()`), and
 *   - the synchronous inlined module the batteries entry registers by default
 *     (`../scoreWasm.ts`, `enableScoreWasm()`).
 * Owning the reference-data injection and the SCORER_ID dispatch here keeps the
 * two paths from drifting (a table injected on one path and not the other would
 * silently change `name_freq_weighted_jw` / `given_name_aliased_jw` /
 * `alias_match` / `initialism_match` scores).
 *
 * Edge-safe: no `node:*`, no wasm bytes.
 */
import { SCORER_ID, type ScorerBackend } from "./backend.js";
import { censusInjectionData } from "../refdata/surnames.js";
import { aliasInjectionEdges, canonicalInjectionPairs } from "../refdata/givenNames.js";
import { legalFormsInjectionData, businessAliasInjectionData } from "../refdata/business.js";

/** The score-wasm exports the adapter uses. The setters are optional so an
 * older artifact without them degrades gracefully (the kernel then scores the
 * name scorers as plain JW); every artifact built from this repo carries them. */
export interface ScoreGlue {
  score_matrix: (values: string, sep: string, scorerId: number) => Float64Array;
  set_surname_idf?: (names: string[], counts: Float64Array) => void;
  set_name_aliases?: (forms: string[], canonicals: string[]) => void;
  set_legal_forms?: (forms: string[]) => void;
  set_business_aliases?: (
    variants: string[],
    surfaceForms: string[],
    canonicals: string[],
  ) => void;
  set_given_name_canonicals?: (normalized: string[], canonicals: string[]) => void;
}

/**
 * Inject the census / alias / legal-form reference data into a freshly
 * instantiated module (mirrors the native `set_name_reference_data` pattern) so
 * the kernel scores over the SAME tables the pure-TS path uses: fs-core and
 * score-core bundle no data. The kernel's OnceLocks are first-wins, so call this
 * exactly once per module instance, before the first `score_matrix`.
 */
export function injectScoreReferenceData(glue: ScoreGlue): void {
  if (typeof glue.set_surname_idf === "function") {
    const census = censusInjectionData();
    if (census !== null) glue.set_surname_idf(census.names, Float64Array.from(census.counts));
  }
  if (typeof glue.set_name_aliases === "function") {
    const aliases = aliasInjectionEdges();
    if (aliases !== null) glue.set_name_aliases(aliases.forms, aliases.canonicals);
  }
  // `initialism_match` (id 7) drops the SAME legal-form variants the pure-TS
  // `initialismMatch` does.
  if (typeof glue.set_legal_forms === "function") {
    glue.set_legal_forms([...legalFormsInjectionData()]);
  }
  // Both `alias_match` (id 8) tables: the business alias table (FULL legal-form
  // variant list, from which the kernel rebuilds the strip regex, plus the
  // surface -> canonical map) and the pre-resolved given-name nickname map.
  if (typeof glue.set_business_aliases === "function") {
    const biz = businessAliasInjectionData();
    glue.set_business_aliases([...biz.variants], biz.surfaceForms, biz.canonicals);
  }
  if (typeof glue.set_given_name_canonicals === "function") {
    const given = canonicalInjectionPairs();
    if (given !== null) glue.set_given_name_canonicals(given.normalized, given.canonicals);
  }
}

const SEP = "\x1e";

/** Adapt a score function to the `ScorerBackend` the scorer registry holds.
 * `score` receives the kernel inputs; the sync module passes one that runs
 * `ensureInit()` first, so registering the backend never compiles the wasm. */
export function scorerBackendFrom(
  score: (values: string, sep: string, scorerId: number) => Float64Array,
): ScorerBackend {
  return {
    scoreMatrix(values: readonly string[], scorerName: string): Float64Array {
      // SCORER_ID is the single source of truth (shared with the backend
      // registry and the Rust score_one discriminant): never re-literal it.
      // id 2 (token_sort) is intentionally absent (deferred, see backend.ts).
      const id = SCORER_ID[scorerName];
      if (id === undefined) throw new Error(`uncovered scorer: ${scorerName}`);
      return score(values.join(SEP), SEP, id);
    },
  };
}
