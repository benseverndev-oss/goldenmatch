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
  /** Aligned pairs (see `ScorerBackend.scorePairs`). Optional: an artifact
   * built before it existed leaves `scorePairs` off the backend. */
  score_pairs?: (left: string, right: string, sep: string, scorerId: number) => Float64Array;
  set_surname_idf?: (names: string[], counts: Float64Array) => void;
  set_name_aliases?: (forms: string[], canonicals: string[]) => void;
  set_legal_forms?: (forms: string[]) => void;
  set_business_aliases?: (
    variants: string[],
    surfaceForms: string[],
    canonicals: string[],
  ) => void;
  set_given_name_canonicals?: (normalized: string[], canonicals: string[]) => void;
  /** transforms-core's refdata transforms (AC-4); optional on older artifacts. */
  refdata_transform_batch?: (values: string[], transform: string) => string[];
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

/** Adapt the kernel's batch entries to the `ScorerBackend` the scorer registry
 * holds. `score` / `scorePairs` receive the kernel inputs; the sync module
 * passes ones that run `ensureInit()` first, so registering the backend never
 * compiles the wasm. Omit `scorePairs` for an artifact without `score_pairs`. */
export function scorerBackendFrom(
  score: (values: string, sep: string, scorerId: number) => Float64Array,
  scorePairs?: (left: string, right: string, sep: string, scorerId: number) => Float64Array,
  refdataTransformBatch?: (values: string[], transform: string) => string[],
): ScorerBackend {
  // SCORER_ID is the single source of truth (shared with the backend registry
  // and the Rust score_one discriminant): never re-literal it.
  const idOf = (scorerName: string): number => {
    const id = SCORER_ID[scorerName];
    if (id === undefined) throw new Error(`uncovered scorer: ${scorerName}`);
    return id;
  };
  const backend: ScorerBackend = {
    scoreMatrix(values: readonly string[], scorerName: string): Float64Array {
      return score(values.join(SEP), SEP, idOf(scorerName));
    },
  };
  if (scorePairs !== undefined) {
    backend.scorePairs = (left, right, scorerName) => {
      if (left.length !== right.length || left.length === 0) {
        throw new Error("scorePairs: sides must be equal and non-empty");
      }
      // The kernel splits on SEP, so a value carrying it would shift every
      // later pair: strip it (as `scoreMatrix` does). Length-1 joins are free.
      const l = left.length === 1 ? left[0]!.replaceAll(SEP, "") : left.map(stripSep).join(SEP);
      const r = right.length === 1 ? right[0]!.replaceAll(SEP, "") : right.map(stripSep).join(SEP);
      return scorePairs(l, r, SEP, idOf(scorerName));
    };
  }
  if (refdataTransformBatch !== undefined) {
    // No separator join here: the kernel takes the array, so a value holding
    // any character (U+001E included) round-trips unchanged.
    backend.refdataTransformBatch = (values, transform) =>
      refdataTransformBatch([...values], transform);
  }
  return backend;
}

function stripSep(v: string): string {
  return v.replaceAll(SEP, "");
}
