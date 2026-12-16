/**
 * WASM scorer parity vs the Python / rapidfuzz source of truth.
 *
 * The WASM kernel IS rapidfuzz (it wraps the `score-core` crate, the same crate
 * the Python `native` wheel and the DataFusion UDFs wrap), so this gate asserts
 * the opt-in WASM path reproduces the canonical rapidfuzz values to 4 decimals.
 * That proves the whole boundary chain end-to-end: scorer-id mapping (0/1/2/3),
 * the `\x1e`-joined batch marshalling, the row-major NxN layout, and UTF-8
 * round-tripping (incl. the BMP non-ASCII `café`). A wrong id / layout / encoding
 * would shift these values.
 *
 * It deliberately does NOT compare against the pure-TS scorers: the hand-rolled
 * pure-TS Jaro-Winkler has small KNOWN divergences from rapidfuzz on some inputs
 * (the Winkler 0.7 boost threshold; transposition counting on repeated-character
 * words like "saturday"). Those sit well below typical match thresholds, so
 * enabling WASM does not change dedup decisions — but it does shift such
 * borderline scores toward the Python values. Aligning the pure-TS scorers with
 * rapidfuzz is a tracked follow-up, not part of this opt-in-WASM slice.
 *
 * Goldens below are the exact `score_core::score_one` outputs (rapidfuzz 0.5.0),
 * rounded; tolerance is 4 decimals, matching scorer-ground-truth.test.ts.
 *
 * Skipped when the built artifact is absent (default checkout / no toolchain);
 * the CI `wasm_score` lane builds it first and runs this un-skipped.
 */
import { describe, it, expect, beforeAll, afterAll } from "vitest";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { enableWasm, disableWasm, WASM_COVERED_SCORERS } from "../../src/core/wasm/index.js";
import { getScorerBackend } from "../../src/core/wasm/backend.js";
import { scoreWasmBackend } from "../../src/core/scoreWasm.js";
import { enableScoreWasm, disableScoreWasm } from "../../src/core/scoreWasm.js";
import { scoreMatrix, scoreFieldTs } from "../../src/core/scorer.js";

const artifact = fileURLToPath(
  new URL("../../src/core/wasm/artifacts/score_wasm_bg.wasm", import.meta.url),
);
const hasArtifact = existsSync(artifact);
// Every block runs against BOTH ways the score kernel loads:
//  - "inlined": the committed base64 module the batteries `goldenmatch` entry
//    registers by DEFAULT (src/core/scoreWasm.ts). Always available, so these
//    goldens gate the shipped default on every typescript-lane run.
//  - "artifact": the opt-in async `enableWasm()` over the CI-built artifact
//    (skips without it; the wasm_score lane builds it).
interface Backend {
  readonly name: string;
  readonly available: boolean;
  enable(): Promise<boolean>;
  disable(): void;
}
const BACKENDS: readonly Backend[] = [
  {
    name: "inlined",
    available: true,
    enable: async () => {
      enableScoreWasm();
      return true;
    },
    disable: disableScoreWasm,
  },
  { name: "artifact", available: hasArtifact, enable: () => enableWasm(), disable: disableWasm },
];
function d(title: string, body: (backend: Backend) => void): void {
  for (const b of BACKENDS) {
    (b.available ? describe : describe.skip)(`${title} [${b.name}]`, () => body(b));
  }
}

type Golden = readonly [scorer: string, a: string, b: string, expected: number];

// rapidfuzz-verified (cargo: score_one). Covers: high-similarity, low-similarity
// (below the boost threshold), boost applied, repeated-char Jaro ("saturday"),
// and accented BMP ("café" — UTF-8 marshalling across the boundary).
const GOLDENS: readonly Golden[] = [
  ["jaro_winkler", "MARTHA", "MARHTA", 0.9611],
  ["jaro_winkler", "John", "Jon", 0.9333],
  ["jaro_winkler", "sitting", "saturday", 0.5119],
  ["jaro_winkler", "saturday", "sunday", 0.7775],
  ["jaro_winkler", "café", "cafe", 0.8833],
  ["jaro_winkler", "abc", "abd", 0.8222],
  ["levenshtein", "kitten", "sitting", 0.5714],
  ["levenshtein", "café", "cafe", 0.75],
  ["levenshtein", "abc", "abc", 1.0],
  ["levenshtein", "saturday", "sunday", 0.625],
  ["exact", "abc", "abc", 1.0],
  ["exact", "abc", "abd", 0.0],
  // token_sort (id 2) routes through score-core's token_sort_normalized_ratio:
  // lowercase + strip non-alnum + token-sort, then Indel — matching the pure-TS
  // tokenSortRatio. Exercises order-invariance, case + punctuation stripping.
  ["token_sort", "New York Mets", "Mets New York", 1.0],
  ["token_sort", "John Smith", "Smith Johnson", 0.8696],
  ["token_sort", "John SMITH", "smith john", 1.0],
  ["token_sort", "John, Smith!", "smith john.", 1.0],
];

d("WASM scorer matches rapidfuzz/Python goldens", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [scorer, a, b, expected] of GOLDENS) {
    it(`${scorer}("${a}","${b}") ≈ ${expected}`, () => {
      // The covered scorer routes through the WASM backend (one boundary
      // crossing); the off-diagonal cell is the pair score.
      const m = scoreMatrix([a, b], scorer);
      expect(m[0]![1]!).toBeCloseTo(expected, 4);
    });
  }
});

// The two fs-core name scorers (ids 20/21) score over the census / alias tables
// the loader injects at enableWasm(). Their reference is the pure-TS `scoreFieldTs`
// name branch (NOT a rapidfuzz golden), matched to 4dp — the surface bar (WASM
// rapidfuzz JW vs the pure-TS JW differ within tolerance; #879 aligned them).
// These cases also PROVE injection ran: without the census table the borderline
// common-surname pair would score plain JW (~0.90) instead of the down-weighted
// value (~0.56), and without the alias table William/Bill would score ~0.55
// instead of 1.0 — both far outside 4dp.
type NameCase = readonly [scorer: string, a: string, b: string, note: string];
const NAME_CASES: readonly NameCase[] = [
  ["given_name_aliased_jw", "William", "Bill", "alias -> 1.0 (proves alias inject)"],
  ["given_name_aliased_jw", "Robert", "Bob", "alias -> 1.0"],
  ["given_name_aliased_jw", "William", "Walter", "non-alias -> plain JW"],
  ["name_freq_weighted_jw", "Smith", "Smyth", "borderline common -> down-weighted (proves census inject)"],
  ["name_freq_weighted_jw", "Smith", "Smith", "exact (jw>=0.95) -> plain JW = 1.0"],
  ["name_freq_weighted_jw", "Xzzyqwb", "Xzzyqwc", "OOV borderline -> plain JW"],
];

d("WASM name scorers match the pure-TS scoreFieldTs reference (4dp)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [scorer, a, b, note] of NAME_CASES) {
    it(`${scorer}("${a}","${b}") ${note}`, () => {
      // scoreFieldTs never consults the WASM backend: it is the pure-TS
      // reference regardless of enable state (scoreField itself routes to the
      // kernel once a backend is registered).
      const ref = scoreFieldTs(a, b, scorer);
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], scorer);
      expect(m[0]![1]!).toBeCloseTo(ref!, 4);
    });
  }
});

// qgram (score_one id 5) is char-trigram Jaccard: WASM `qgram_similarity` and the
// pure-TS `qgramScore` compute the identical set math (lowercase, `##`-pad each
// side, |A∩B|/|A∪B|, with an a===b -> 1.0 short-circuit), so the WASM matrix
// equals the pure-TS fallback exactly (not merely to tolerance — it is rational
// set arithmetic, no rapidfuzz float divergence). This is the parity that lets
// qgram move to the `scorer_kernels` SHARED partition (kernel-backed on both
// Python arrow-native AND TS WASM). Reference is the pure-TS `scoreFieldTs`.
type QgramCase = readonly [a: string, b: string, note: string];
const QGRAM_CASES: readonly QgramCase[] = [
  ["hello", "hello", "identical -> 1.0"],
  ["SKU123", "sku123", "case-insensitive -> 1.0"],
  ["abcdef", "abcxyz", "partial trigram overlap"],
  ["cat", "dog", "disjoint -> low"],
  ["café", "cafe", "accented BMP, partial overlap"],
  ["ab", "abc", "short (n=3 padding still forms grams)"],
  ["", "", "both empty -> identical short-circuit"],
];

d("WASM qgram matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of QGRAM_CASES) {
    it(`qgram("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "qgram");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "qgram");
      // Set-Jaccard is rational on both surfaces -> byte-exact, not just 4dp.
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// date (score_one id 4) parses YYYY-MM-DD -> 8 digits and buckets the
// Damerau-Levenshtein distance (0->1.0, 1->0.90, 2->0.75, >=3->0.0), else falls
// back to plain levenshtein. The WASM kernel uses rapidfuzz TRUE DL; the pure-TS
// `dateSimilarity` uses OSA. For EQUAL-length inputs (both 8 digits) OSA and
// true-DL first diverge only at distance 3 -- which both bucket to 0.0 -- so the
// two surfaces are byte-exact on every date pair (exhaustively verified over the
// distance-<=2 region). The non-ISO branch is plain levenshtein (an exact shared
// kernel). Reference is the pure-TS `scoreFieldTs`; asserted byte-exact.
type DateCase = readonly [a: string, b: string, note: string];
const DATE_CASES: readonly DateCase[] = [
  ["1990-05-12", "1990-05-12", "same date -> 1.0"],
  ["1990-05-12", "1990-05-21", "adjacent-digit transposition -> DL 1 -> 0.90"],
  ["1990-05-12", "1990-06-12", "one digit typo -> 0.90"],
  ["1990-05-12", "1991-06-12", "two edits -> 0.75"],
  ["1990-05-12", "2003-11-28", "unrelated -> DL>=3 -> 0.0"],
  ["2001-02-13", "2010-02-31", "multi-transposition, DL still bucketed"],
  ["1990-05-12", "not-a-date", "non-ISO b -> levenshtein fallback"],
  ["12 May 1990", "12 May 1991", "both non-ISO -> levenshtein fallback"],
];

d("WASM date matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of DATE_CASES) {
    it(`date("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "date");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "date");
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// dice (score_one id 9) is Sorensen-Dice on two hex bloom filters:
// 2*popcount(A&B)/(popcount(A)+popcount(B)). WASM `dice_similarity` and the pure-TS
// `diceCoefficient` do the identical integer popcount + one f64 divide, so the WASM
// matrix equals the pure-TS fallback byte-exact on any valid (even-length) bloom hex
// -- the shape the `bloom_filter` transform always emits (varied byte lengths handled
// by the min-length intersection; malformed hex is the only divergence and never
// reaches a real CLK column). Inputs are valid CLK-style hex; asserted byte-exact.
type DiceCase = readonly [a: string, b: string, note: string];
const DICE_CASES: readonly DiceCase[] = [
  ["ffff", "ffff", "identical -> 1.0"],
  ["ff00", "00ff", "disjoint bits -> 0.0"],
  ["deadbeef", "deadbe", "different byte lengths (min-len intersection)"],
  ["ABCD", "abcd", "uppercase hex parses same -> 1.0"],
  ["0000", "ffff", "one side all-zero -> 0.0"],
  ["0000", "0000", "both all-zero -> total 0 -> 0.0"],
  ["f0f0a5", "a5f0f0", "partial overlap"],
];

d("WASM dice matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of DICE_CASES) {
    it(`dice("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "dice");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "dice");
      // Integer popcount + one f64 divide on both surfaces -> byte-exact.
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// jaccard (score_one id 10) is bloom-filter Jaccard: popcount(A&B)/popcount(A|B).
// The kernel derives the union by inclusion-exclusion (pcA+pcB-inter) and the pure-TS
// `jaccardSimilarity` popcounts the actual bit-OR -- algebraically identical for bloom
// filters -- so the WASM matrix is byte-exact with the fallback on any valid
// even-length bloom hex (the min-length intersection covers differing byte lengths;
// malformed hex is the only divergence and never reaches a real CLK column). Asserted
// byte-exact.
type JaccardCase = readonly [a: string, b: string, note: string];
const JACCARD_CASES: readonly JaccardCase[] = [
  ["ffff", "ffff", "identical -> 1.0"],
  ["ff00", "00ff", "disjoint bits -> 0.0"],
  ["deadbeef", "deadbe", "different byte lengths (union over the longer)"],
  ["ABCD", "abcd", "uppercase hex parses same -> 1.0"],
  ["0000", "ffff", "one side all-zero -> union>0, inter 0 -> 0.0"],
  ["0000", "0000", "both all-zero -> union 0 -> 0.0"],
  ["f0f0a5", "a5f0f0", "partial overlap"],
];

d("WASM jaccard matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of JACCARD_CASES) {
    it(`jaccard("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "jaccard");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "jaccard");
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// soundex_match (score_one id 6): 1.0 iff a NON-EMPTY canonical soundex code is
// shared, else 0.0 (empty-code guard). The kernel `soundex` and the pure-TS
// `soundex` transform are the SAME Unicode-folding standard-Soundex spec
// (separators break the coding run; NFKD folds accents; no-letter -> ""), so the
// WASM matrix is byte-exact with the pure-TS `soundexMatch` fallback -- including
// the multi-token separator cases the strip variant regressed. Asserted byte-exact.
type SoundexCase = readonly [a: string, b: string, note: string];
const SOUNDEX_CASES: readonly SoundexCase[] = [
  ["Robert", "Rupert", "collide on R163 -> 1.0"],
  ["Smith", "Smyth", "collide on S530 -> 1.0"],
  ["Robert", "Smith", "different codes -> 0.0"],
  ["joseph bradshaw", "joseph bradshaw", "multi-token J211 -> 1.0 (separator-aware)"],
  ["Muñoz", "Munoz", "accent folds to M520 -> 1.0"],
  ["123", "456", "both no-letter -> '' -> empty-guard 0.0"],
  ["123", "123", "identical garbage -> '' -> 0.0 (never self-matches)"],
  ["", "", "both empty -> 0.0"],
  ["café", "cafe", "accented vowel folds -> collide"],
];

d("WASM soundex_match matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of SOUNDEX_CASES) {
    it(`soundex_match("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "soundex_match");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "soundex_match");
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// ensemble (score_one id 12, overridden in score_matrix_impl): max of jaro_winkler,
// the NORMALIZED token_sort, and 0.8*soundex_match -- the same three the pure-TS
// `ensembleScore` maxes. The soundex component is byte-exact; jw and token_sort are
// rapidfuzz (kernel) vs the hand-rolled pure-TS, which agree to 4dp -- so ensemble is
// asserted to 4dp vs the pure-TS reference (the same bar jaro_winkler / token_sort
// hold individually), each case chosen so a different component dominates the max.
type EnsembleCase = readonly [a: string, b: string, note: string];
const ENSEMBLE_CASES: readonly EnsembleCase[] = [
  ["John SMITH", "smith john", "normalized token_sort dominates -> 1.0"],
  ["Robert", "Rupert", "soundex R163 bonus 0.8 dominates lowish jw"],
  ["MARTHA", "MARHTA", "jaro_winkler dominates (0.9611)"],
  ["New York Mets", "Mets New York", "token_sort reorder -> 1.0"],
  ["abc", "abd", "jw dominates a no-soundex-match pair"],
  ["café", "cafe", "jw on accented input"],
];

// phash (score_one id 11): perceptual-hash similarity 1 - hamming/nbits over two hex
// pHashes. The kernel and the pure-TS `phashSimilarity` do the identical strict hex
// decode + XOR popcount + one f64 divide (nbits over the LONGER hash), so the WASM
// matrix is byte-exact with the fallback on any valid hex (non-hex -> 0.0 both). Same
// integer-popcount shape as dice/jaccard. Asserted byte-exact.
type PhashCase = readonly [a: string, b: string, note: string];
const PHASH_CASES: readonly PhashCase[] = [
  ["ffffffffffffffff", "ffffffffffffffff", "identical -> 1.0"],
  ["0000000000000000", "ffffffffffffffff", "all 64 bits differ -> 0.0"],
  ["ff00ff00ff00ff00", "ff00ff00ff00ff01", "one bit differs over 64 -> 63/64"],
  ["0x1234", "1234", "0x prefix stripped -> 1.0"],
  ["abc", "0abc", "odd length left-pads to even -> 1.0"],
  ["ff", "ffff", "different lengths: tail of the longer counts -> 0.5"],
  ["zzzz", "1234", "non-hex -> 0.0"],
];

d("WASM phash matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of PHASH_CASES) {
    it(`phash("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "phash");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "phash");
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// radial (score_one id 13): rotation-aligned Pearson of two hex radial-variance
// profiles (max Pearson over every cyclic shift, clamped to [0,1]). The kernel and
// the pure-TS `radialSimilarity` do the identical signed-byte parse + left-to-right
// f64 Pearson reductions, but the WASM release build may vectorize the sums in a
// different order, so parity is ~4dp (not byte-exact) -- the 1-ULP reduction-order
// tolerance the native<->pure Python radial parity also carries. Non-hex / mismatched
// length -> 0.0 on both.
type RadialCase = readonly [a: string, b: string, note: string];
const RADIAL_CASES: readonly RadialCase[] = [
  ["0a1b2c3d", "0a1b2c3d", "identical -> 1.0"],
  ["0a1b2c3d", "2c3d0a1b", "cyclic rotation aligns -> 1.0"],
  ["0a1b2c3d", "3d0a1b2c", "another cyclic rotation -> 1.0"],
  ["01020304", "04030201", "reversed profile (partial correlation)"],
  ["ff01ff01", "01ff01ff", "signed bytes (0xff = -1) rotation"],
  ["0a0a0a0a", "01020304", "constant profile -> 0.0 (zero variance)"],
  ["0a1b2c3d", "0a1b", "length mismatch -> 0.0"],
  ["zz", "0102", "non-hex -> 0.0"],
];

d("WASM radial matches the pure-TS scoreFieldTs reference (4dp)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of RADIAL_CASES) {
    it(`radial("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "radial");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "radial");
      expect(m[0]![1]!).toBeCloseTo(ref!, 9);
    });
  }
});

// audio_fp (score_one id 14): 1 - best BER over two hex audio fingerprints (min
// bit-error-rate across every frame offset). The BER numerator is an INTEGER popcount
// sum and the rate is one f64 divide per offset, so -- unlike radial -- the kernel and
// the pure-TS `audioFpSimilarity` are byte-exact (like phash). 8 hex chars per u32 word;
// non-hex -> 0.0. Asserted byte-exact.
type AudioFpCase = readonly [a: string, b: string, note: string];
const AUDIO_FP_CASES: readonly AudioFpCase[] = [
  ["0000000000000000", "0000000000000000", "identical (8 words) -> 1.0"],
  ["ffffffffffffffff", "0000000000000000", "all bits differ at best offset"],
  ["deadbeefcafebabe", "deadbeefcafebabe", "identical multi-word -> 1.0"],
  ["11111111222222223333333344444444", "2222222233333333", "shorter slides to a matching offset"],
  ["0x0102030405060708", "0102030405060708", "0x prefix stripped -> 1.0"],
  ["12345678", "87654321", "single-word BER"],
  ["nothex00", "12345678", "non-hex -> 0.0"],
];

d("WASM audio_fp matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of AUDIO_FP_CASES) {
    it(`audio_fp("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "audio_fp");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "audio_fp");
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// initialism_match (score_one id 7): 1.0 iff one value's derived initialism (business
// acronym, dropping legal-form tokens) equals the other value, else 0.0. The kernel
// needs the ~77-entry legal-form table injected at enableWasm() (set_legal_forms); the
// loader seeds it with the SAME table the pure-TS `initialismMatch` uses, so the WASM
// matrix is byte-exact with the fallback (this also verifies the injection round-trips --
// "Apple Inc." derives "" only if the kernel dropped "Inc" as a legal form).
type InitialismCase = readonly [a: string, b: string, note: string];
const INITIALISM_CASES: readonly InitialismCase[] = [
  ["International Business Machines Corp", "IBM", "acronym match (Corp dropped) -> 1.0"],
  ["IBM", "International Business Machines Corp", "reverse direction -> 1.0"],
  ["General Electric Company", "GE", "Company dropped -> 1.0"],
  ["Hewlett Packard", "HP", "two tokens -> HP"],
  ["Acme Industries LLC", "AI", "Industries kept, LLC dropped -> AI"],
  ["Apple Inc.", "AI", "Inc dropped -> Apple stays lowercase -> no match 0.0"],
  ["National Aeronautics and Space Administration", "NASA", "stopword kept -> NAASA != NASA -> 0.0"],
  ["IBM", "IBM", "identical acronym -> 1.0"],
  ["Acme", "Acme", "no derivable initialism -> 0.0"],
];

d("WASM initialism_match matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of INITIALISM_CASES) {
    it(`initialism_match("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "initialism_match");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "initialism_match");
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// alias_match (score_one id 8): 1.0 iff both values canonicalize to the same non-empty
// business alias OR the same given-name canonical, else 0.0. The kernel needs TWO tables
// injected at enableWasm() -- the business alias table (set_business_aliases: the FULL
// legal-form variant list, from which the kernel rebuilds the strip regex, + the
// surface->canonical map) and the given-name nickname map (set_given_name_canonicals).
// The loader seeds both with the SAME tables the pure-TS `aliasMatch` uses, so the WASM
// matrix is byte-exact with the fallback (this also verifies both injections round-trip:
// "Google"->"alphabet" needs the alias map, "Acme Group"->"acme" needs the strip regex,
// "Bob"<->"Robert" needs the given-name map).
type AliasCase = readonly [a: string, b: string, note: string];
const ALIAS_CASES: readonly AliasCase[] = [
  ["Acme Inc", "Acme Incorporated", "legal-form strip -> shared 'acme' -> 1.0"],
  ["Google", "Alphabet Inc.", "surface->canonical alias map -> 'alphabet' -> 1.0"],
  ["IBM", "International Business Machines", "alias map both directions -> 1.0"],
  ["FedEx", "Federal Express", "brand alias -> 'federal express' -> 1.0"],
  ["Acme Group", "Acme", "descriptor variant stripped -> shared 'acme' -> 1.0"],
  ["Acme Holdings Inc.", "Acme", "compound suffix peels -> 'acme' -> 1.0"],
  ["Bob", "Robert", "given-name nickname map -> 'robert' -> 1.0"],
  ["Kate", "Catherine", "given-name lex-first canonical -> 1.0"],
  ["Acme", "Globex", "different OOV companies -> 0.0"],
  ["William", "Walter", "unrelated given names -> 0.0"],
  ["", "", "empty canonical never matches -> 0.0"],
];

d("WASM alias_match matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of ALIAS_CASES) {
    it(`alias_match("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "alias_match");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "alias_match");
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// date_diff (score_one id 17): day-distance banded date similarity. Both the
// WASM kernel and the pure-TS `dateDiffSimilarity` parse to a proleptic-Gregorian
// day ordinal (Hinnant days_from_civil) and assign a DISCRETE band, so the WASM
// matrix is byte-exact with the pure-TS fallback on every parseable pair; the
// unparseable branch is the `date` edit-distance scorer (already byte-exact, id 4
// above). Reference is the pure-TS `scoreFieldTs`; asserted byte-exact.
type DateDiffCase = readonly [a: string, b: string, note: string];
const DATE_DIFF_CASES: readonly DateDiffCase[] = [
  ["1990-05-12", "1990-05-12", "same -> 1.0"],
  ["1990-01-01", "1990-01-02", "1 day -> 0.92"],
  ["1990-01-01", "1990-01-15", "14 days -> 0.80"],
  ["1990-01-01", "1990-06-01", "~151 days -> 0.60"],
  ["1990-01-01", "1993-01-01", "~3 y -> 0.30"],
  ["1990-01-01", "2000-01-01", "10 y -> 0.0"],
  ["1990-01-02", "1990-02-01", "MM/DD transposition -> floored 0.80"],
  ["1990", "1991", "bare year, 365 d -> 0.60"],
  ["19900101", "19900103", "compact YYYYMMDD, 2 d -> 0.80"],
  ["1990-13-40", "1990-13-40", "invalid -> date edit-dist fallback -> 1.0"],
  ["1990-05-12", "not-a-date", "one side unparseable -> fallback"],
];

d("WASM date_diff matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of DATE_DIFF_CASES) {
    it(`date_diff("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "date_diff");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "date_diff");
      // Discrete band on both surfaces -> byte-exact, not merely 4dp.
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// geo_haversine (score_one id 18): great-circle km banded to a DISCRETE value.
// The haversine float itself differs by ULPs between Rust libm and JS Math, but
// every case here sits well inside a band, so the band assignment — and thus the
// output — is identical across surfaces. Reference is the pure-TS `scoreFieldTs`;
// asserted to 4dp (the discrete bands make that effectively exact away from edges).
type GeoCase = readonly [a: string, b: string, note: string];
const GEO_CASES: readonly GeoCase[] = [
  ["40.0,-73.0", "40.0,-73.0", "same -> 1.0"],
  ["40.0,-73.0", "40.0003,-73.0", "~0.033 km -> 1.0"],
  ["40.0,-73.0", "40.004,-73.0", "~0.44 km -> 0.85"],
  ["40.0,-73.0", "40.05,-73.0", "~5.6 km -> 0.5"],
  ["40.0,-73.0", "40.5,-73.0", "~55.6 km -> 0.2"],
  ["40.0,-73.0", "45.0,-73.0", "~556 km -> 0.0"],
  ["40.0;-73.0", "40.05;-73.0", "semicolon sep -> 0.5"],
  ["abc", "abc", "unparseable equal -> exact 1.0"],
  ["abc", "def", "unparseable unequal -> 0.0"],
  ["40.0,-73.0", "notcoords", "one side unparseable -> 0.0"],
];

d("WASM geo_haversine matches the pure-TS scoreFieldTs reference (4dp)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of GEO_CASES) {
    it(`geo_haversine("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "geo_haversine");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "geo_haversine");
      expect(m[0]![1]!).toBeCloseTo(ref!, 4);
    });
  }
});

// array_intersect (score_one id 19, jaccard default): token-set Jaccard over a
// delimited string. Both the WASM kernel and the pure-TS `arrayIntersectSimilarity`
// do identical set arithmetic (|A∩B|/|A∪B|), so the WASM matrix is byte-exact with
// the pure-TS fallback. Only the BARE form is WASM-covered — `array_intersect:overlap`
// rides the scorer string (mode) which the fixed-id score_matrix can't carry, so it
// stays pure-TS and is covered by scorer-domain-comparators.test.ts, not here.
// Reference is the pure-TS `scoreFieldTs`; asserted byte-exact.
type ArrayIntersectCase = readonly [a: string, b: string, note: string];
const ARRAY_INTERSECT_CASES: readonly ArrayIntersectCase[] = [
  ["a|b|c", "a|b|c", "identical -> 1.0"],
  ["a|b|c", "b|c|d", "2/4 jaccard -> 0.5"],
  ["a|b", "c|d", "disjoint -> 0.0"],
  ["a|b|c", "a", "subset 1/3"],
  ["x;y;z", "y;z", "semicolon sep -> 2/3"],
  ["p,q,r", "q,r,s", "comma sep -> 0.5"],
  ["solo", "solo", "single token no sep -> 1.0"],
  [" a | b ", "b|a", "whitespace-stripped, reorder -> 1.0"],
  ["", "", "both empty -> exact fallback 1.0"],
  ["a|b", "", "one empty -> exact fallback 0.0"],
];

d("WASM array_intersect matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of ARRAY_INTERSECT_CASES) {
    it(`array_intersect("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "array_intersect");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "array_intersect");
      // Rational set arithmetic on both surfaces -> byte-exact.
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// numeric_diff (score_one id 22, pct:0.1 default): magnitude-aware numeric ramp.
// Both the WASM kernel and the pure-TS `numericDiffSimilarity` do identical float
// arithmetic, so the WASM matrix is byte-exact with the pure-TS fallback. Only the
// BARE (default pct:0.1) form is WASM-covered — parameterized `numeric_diff:abs|pct`
// forms ride the scorer string (fixed-id score_matrix can't carry the band) and stay
// pure-TS (covered by scorer-domain-comparators.test.ts). Reference: pure-TS scoreField.
type NumericDiffCase = readonly [a: string, b: string, note: string];
const NUMERIC_DIFF_CASES: readonly NumericDiffCase[] = [
  ["100", "100", "identical -> 1.0"],
  ["100", "105", "pct 5/105 < 0.1 -> partial"],
  ["100", "900", "pct 0.888 >= 0.1 -> 0.0"],
  ["0", "0", "both zero (pct eps guard) -> 1.0"],
  ["-5", "-5", "negatives identical -> 1.0"],
  ["1.5e2", "150", "scientific notation -> 1.0"],
  ["abc", "abc", "unparseable equal -> 1.0"],
  ["abc", "def", "unparseable unequal -> 0.0"],
];

d("WASM numeric_diff matches the pure-TS scoreFieldTs reference (exact)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of NUMERIC_DIFF_CASES) {
    it(`numeric_diff("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "numeric_diff");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "numeric_diff");
      // Identical float arithmetic on both surfaces -> byte-exact.
      expect(m[0]![1]!).toBe(ref!);
    });
  }
});

// cosine (score_one id 23): vector cosine over two precomputed float-vector
// columns. Both the WASM kernel and the pure-TS `vectorCosineSimilarity` parse
// the same way and do identical dot/norm arithmetic; sqrt is IEEE-754
// correctly-rounded on both surfaces, so the matrix matches the pure-TS fallback
// to full double precision. No mode/param — the fixed id covers it fully.
type CosineCase = readonly [a: string, b: string, note: string];
const COSINE_CASES: readonly CosineCase[] = [
  ["1,0,0", "1,0,0", "identical -> 1.0"],
  ["1,0", "0,1", "orthogonal -> 0.0"],
  ["1,0", "-1,0", "opposite -> clamped 0.0"],
  ["1,0", "1,1", "45 deg -> ~0.7071"],
  ["2,0,0", "1,0,0", "magnitude-invariant -> 1.0"],
  ["1 0 0", "[1, 0, 0]", "whitespace + bracketed -> 1.0"],
  ["1,0", "1,0,0", "length mismatch -> exact fallback 0.0"],
  ["0,0", "0,0", "zero-norm equal strings -> 1.0"],
  ["x,y", "x,y", "unparseable equal -> 1.0"],
  ["x,y", "a,b", "unparseable unequal -> 0.0"],
];

d("WASM cosine matches the pure-TS scoreFieldTs reference (12dp)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of COSINE_CASES) {
    it(`cosine("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "cosine");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "cosine");
      // Correctly-rounded sqrt + identical accumulation order -> full precision.
      expect(m[0]![1]!).toBeCloseTo(ref!, 12);
    });
  }
});

d("WASM ensemble matches the pure-TS scoreFieldTs reference (4dp)", (B) => {
  beforeAll(async () => {
    const ok = await B.enable();
    if (!ok) throw new Error(`${B.name}: enable failed`);
  });
  afterAll(() => B.disable());

  for (const [a, b, note] of ENSEMBLE_CASES) {
    it(`ensemble("${a}","${b}") ${note}`, () => {
      const ref = scoreFieldTs(a, b, "ensemble");
      expect(ref).not.toBeNull();
      const m = scoreMatrix([a, b], "ensemble");
      expect(m[0]![1]!).toBeCloseTo(ref!, 4);
    });
  }
});

// The batteries default runs committed inlined bytes; the artifact is built from
// the CURRENT score-core by the wasm_score lane. Same source, no fast-math, so the
// two must agree bit-for-bit on every covered scorer. A score-core change that
// was not followed by `node scripts/build_score_wasm.mjs` fails here.
const STALENESS_VALUES: readonly string[] = [
  "Jonathan Smith", "Jonathon Smyth", "smith, john", "William", "Bill", "Robert", "Bob",
  "Acme Corp Inc.", "ACME Corporation", "IBM", "International Business Machines",
  "123 Main St", "123 Main Street Apt 4", "café", "cafe", "", "  ", "2024-01-15", "2024-15-01",
  "40.7128,-74.0060", "40.7306,-73.9352", "a;b;c", "b;c;d", "10.5", "11", "1.0,0.0,2.0", "0.5,0.5,1.0",
  "ffd8a0b1c2d3e4f5", "ffd8a0b1c2d3e4f4", "Müller", "Mueller", "李小龙", "Smith-Jones",
];
(hasArtifact ? describe : describe.skip)("committed inlined score kernel == freshly built artifact", () => {
  beforeAll(async () => {
    const ok = await enableWasm({ require: true });
    if (!ok) throw new Error("artifact present but enableWasm() failed");
  });
  afterAll(() => disableWasm());

  for (const scorer of [...WASM_COVERED_SCORERS].sort()) {
    it(`${scorer}: bit-identical score matrix`, () => {
      const fresh = getScorerBackend()!.scoreMatrix(STALENESS_VALUES, scorer);
      const inlined = scoreWasmBackend.scoreMatrix(STALENESS_VALUES, scorer);
      expect(Array.from(inlined)).toEqual(Array.from(fresh));
    });
  }
});
