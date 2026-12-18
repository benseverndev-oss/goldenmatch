/**
 * backend.ts — opt-in WASM scorer backend registry. Edge-safe: no node:* here.
 *
 * The active backend (if any) is consulted by scorer.ts's `scoreMatrix` for the
 * COVERED scorers only; everything else stays pure-TS. Mirrors the
 * setSyncEmbedder(null) module-singleton pattern for test isolation.
 */

/**
 * Scorer ids understood by the score-wasm kernel. Ids 0..=3 match
 * score-core::score_one; ids 20/21 are the score-wasm-only name scorers (over
 * fs-core's `given_name_aliased_sim` / `name_freq_weighted_sim`, ≥20 to leave
 * headroom above score_one's 0..=8 — see score-wasm/src/lib.rs). The name
 * scorers need their census / alias reference-data tables injected once at
 * `enableWasm()` (the loader does this); until then the kernel degrades them to
 * plain Jaro-Winkler, the same table-absent fallback the pure-TS path takes.
 *
 * `qgram` (id 5) routes through score-core's `qgram_similarity` (char-trigram
 * Jaccard: lowercase, `##`-pad each side, set intersection/union). The pure-TS
 * `qgramScore` computes the identical set math, so the WASM matrix is byte-exact
 * with the fallback on the ASCII/Latin inputs q-gram targets (short codes / SKUs
 * / names) — the same parity bar the four core rapidfuzz scorers hold.
 *
 * `date` (id 4) routes through score-core's `date_similarity`: parse `YYYY-MM-DD`
 * to 8 digits, Damerau-Levenshtein bucketed 0->1.0 / 1->0.90 / 2->0.75 / >=3->0.0,
 * else `levenshtein` on the raw strings. The kernel uses rapidfuzz TRUE DL and the
 * pure-TS `dateSimilarity` uses OSA — but for EQUAL-length inputs (both sides are
 * 8 digits) OSA and true-DL first diverge only at distance 3, which both bucket to
 * 0.0, so the two are byte-exact for every date pair (exhaustively verified; the
 * non-ISO branch is plain `levenshtein`, itself an exact shared kernel).
 *
 * `dice` (id 9) routes through score-core's `dice_similarity` (Sorensen-Dice on two
 * hex bloom filters: `2*popcount(A&B) / (popcount(A)+popcount(B))`). The pure-TS
 * `diceCoefficient` does the identical integer popcount + one f64 divide, so the
 * WASM matrix is byte-exact with the fallback on any valid (even-length) bloom hex —
 * the shape the `bloom_filter` transform always emits (malformed hex is the only
 * divergence, and never reaches a real PPRL/CLK column).
 *
 * `jaccard` (id 10) routes through score-core's `jaccard_similarity` (bloom-filter
 * Jaccard: `popcount(A&B) / popcount(A|B)`). The kernel computes the union by
 * inclusion-exclusion (`popcount(A)+popcount(B)-popcount(A&B)`) while the pure-TS
 * `jaccardSimilarity` popcounts the actual bit-OR — algebraically identical for
 * bloom filters — so the WASM matrix is byte-exact with the fallback on any valid
 * (even-length) bloom hex, same as dice.
 *
 * `soundex_match` (id 6) routes through score-core's `soundex_match` (1.0 iff a
 * NON-EMPTY canonical soundex code is shared, else 0.0 — the empty-code guard means
 * garbage/empty never matches). The kernel's `soundex` and the pure-TS `soundex`
 * transform are the SAME Unicode-folding standard-Soundex spec (separators break the
 * coding run; NFKD folds accents; no-letter -> ""), so the WASM matrix is byte-exact
 * with the pure-TS `soundexMatch` fallback. Like `exact`, the bucket path intercepts
 * soundex_match with an O(n) hash-group specialization (`buildScoreMatrix`), so this
 * id is exercised only when `scoreMatrix` is called directly — but the kernel is
 * reachable and byte-exact, which is the "kernel-backed / shared" contract.
 *
 * `phash` (id 11) is perceptual-hash similarity: `1 - hamming/nbits` over two hex
 * pHash strings. The kernel and the pure-TS `phashSimilarity` do the identical strict
 * hex decode + XOR popcount + one f64 divide, so the WASM matrix is byte-exact with the
 * fallback on any valid hex (a non-hex value -> 0.0 on both). Same integer-popcount
 * shape as dice/jaccard.
 *
 * `ensemble` (id 12) is `max(jaro_winkler, token_sort, 0.8*soundex_match)`. score-wasm
 * OVERRIDES id 12 (like id 2) to recompose it with the TS-parity NORMALIZED token_sort
 * (score_one(12)'s `ensemble_similarity` maxes over the un-normalized score_one(2)),
 * so the WASM matrix matches the pure-TS `ensembleScore` to 4dp — the same tolerance
 * its `jaro_winkler` / `token_sort` components already hold vs rapidfuzz (its
 * soundex_match component is byte-exact). Like exact/soundex_match, `buildScoreMatrix`
 * keeps the O(n) pure-TS `ensembleScoreMatrix` intercept; this id is reached only via a
 * direct `scoreMatrix` call, where the kernel is reachable + parity-proven.
 *
 * `radial` (id 13) is rotation-aligned Pearson of two hex radial-variance profiles
 * (max Pearson over every cyclic shift, clamped to [0,1]). The kernel and the pure-TS
 * `radialSimilarity` do the identical signed-byte parse + left-to-right f64 reductions,
 * but the WASM release build may vectorize the Pearson sums in a different order, so the
 * WASM matrix matches the pure-TS fallback to ~4dp (not byte-exact) — the same 1-ULP
 * reduction-order tolerance the native<->pure Python radial parity carries. A non-hex or
 * mismatched-length profile -> 0.0 on both.
 *
 * `audio_fp` (id 14) is `1 - best BER` over two hex audio fingerprints (the minimum
 * bit-error-rate across every frame offset). Unlike radial, its BER numerator is an
 * INTEGER popcount sum and the rate is a single f64 divide per offset, so the kernel
 * and the pure-TS `audioFpSimilarity` are byte-exact (like phash) -- no reduction-order
 * divergence. A non-hex value on either side -> 0.0.
 *
 * `initialism_match` (id 7) is 1.0 iff one value's derived initialism (acronym of a
 * business name, dropping legal-form tokens) equals the other value, else 0.0. It needs
 * the ~77-entry `legal_forms` table injected into the kernel at `enableWasm()` (a new
 * `set_legal_forms` export, mirroring the name scorers' census/alias table injection);
 * the pure-TS `initialismMatch` uses the SAME ported table (`refdata/business.ts`), so
 * the WASM matrix is byte-exact with the fallback. Until the table is injected the kernel
 * scores against an EMPTY legal-form set (no dropping) -- the loader always injects it.
 *
 * `alias_match` (id 8) is 1.0 iff both values canonicalize to the same non-empty business
 * alias OR the same given-name canonical, else 0.0. It needs TWO tables injected at
 * `enableWasm()`: the business alias table (the FULL 81-entry legal-form variant list,
 * from which the kernel rebuilds the trailing-suffix strip regex, + the surface→canonical
 * alias map — `set_business_aliases`) and the pre-resolved given-name nickname map
 * (`set_given_name_canonicals`). The pure-TS `aliasMatch` uses the SAME ported tables
 * (`refdata/business.ts` + `refdata/givenNames.ts`), so the WASM matrix is byte-exact with
 * the fallback. Until both tables are injected the kernel's `alias_match` returns 0.0 for
 * the un-installed half -- the loader always injects both.
 */
export const SCORER_ID: Readonly<Record<string, number>> = {
  jaro_winkler: 0,
  levenshtein: 1,
  token_sort: 2,
  exact: 3,
  date: 4,
  qgram: 5,
  soundex_match: 6,
  initialism_match: 7,
  alias_match: 8,
  dice: 9,
  jaccard: 10,
  phash: 11,
  ensemble: 12,
  radial: 13,
  audio_fp: 14,
  date_diff: 17,
  geo_haversine: 18,
  // Bare (jaccard-default) form only -> score_one id 19. `array_intersect:overlap`
  // is NOT a key: the mode rides the scorer string, which the fixed-id wasm
  // score_matrix can't carry, so it stays pure-TS (like the Python native decline).
  array_intersect: 19,
  // Bare (pct:0.1-default) form only -> score_one id 22. Parameterized
  // `numeric_diff:abs|pct:<band>` forms ride the scorer string (fixed-id
  // score_matrix can't carry the band) and stay pure-TS. (ids 20/21 = name scorers.)
  numeric_diff: 22,
  // Vector cosine over two precomputed float-vector columns -> score_one id 23.
  // No mode/param, so the fixed id covers it fully (the score-wasm score_matrix
  // catch-all dispatches score_one(23) with zero Rust change).
  cosine: 23,
  given_name_aliased_jw: 20,
  name_freq_weighted_jw: 21,
};

/**
 * Scorers the WASM matrix path accelerates. token_sort (id 2) routes through
 * score-core's `token_sort_normalized_ratio` (the TS-parity lowercase + strip +
 * token-sort normalize), so the WASM result matches the pure-TS `tokenSortRatio`
 * (NOT score-core's un-normalized `score_one(2)`). The two name scorers
 * (ids 20/21) reproduce the pure-TS `scoreField` name branches to 4dp (WASM
 * rapidfuzz JW vs the pure-TS JW differ within the surface's tolerance).
 */
export const WASM_COVERED_SCORERS: ReadonlySet<string> = new Set(
  Object.keys(SCORER_ID),
);

/** A WASM-backed (or stub) NxN matrix scorer. Null handling is the caller's. */
export interface ScorerBackend {
  /**
   * Similarity matrix for `values` under `scorerName`.
   *
   * CONTRACT: the returned `Float64Array` MUST be a FULL row-major NxN matrix
   * (length `values.length ** 2`) and symmetric — the caller reads only the
   * upper triangle (`flat[i * n + j]`, j > i) and mirrors it, so a packed
   * upper-triangle buffer would silently yield wrong scores for the lower half.
   * The diagonal is ignored. The caller masks null cells to 0 (this never sees
   * nulls — `values` is already non-null strings).
   */
  scoreMatrix(values: readonly string[], scorerName: string): Float64Array;
  /**
   * Aligned pairs: `out[k] = score(left[k], right[k])`, one boundary crossing
   * for the whole batch. Optional so a stub backend (tests) or an artifact built
   * before it existed keeps working: without it, `scoreField` / `matchOne` stay
   * on the pure-TS scorers. CONTRACT: `left.length === right.length >= 1`, no
   * nulls (the caller filters them).
   */
  scorePairs?(
    left: readonly string[],
    right: readonly string[],
    scorerName: string,
  ): Float64Array;
  /**
   * `legal_form_strip` / `address_normalize` over a column of non-null values,
   * from their owner `transforms-core` (AC-4). Optional: an artifact built
   * before it existed leaves the pure port in `refdata/refdataTransforms.ts`.
   */
  refdataTransformBatch?(values: readonly string[], transform: string): string[];
}

import { kernelSlot } from "../kernelSlot.js";

// Process-wide slot, not a per-bundle module variable: see kernelSlot.ts.
const _slot = kernelSlot<ScorerBackend>("scorer");

export function setScorerBackend(b: ScorerBackend | null): void {
  _slot.set(b);
}

export function getScorerBackend(): ScorerBackend | null {
  return _slot.get();
}
