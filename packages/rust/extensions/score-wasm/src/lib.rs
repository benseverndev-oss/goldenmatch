//! wasm-bindgen wrapper over `goldenmatch-score-core`. The TS analogue of the
//! `native` pyo3 crate: thin shims delegating to `score-core` so the scorers
//! are byte-identical across Python, the FFI UDFs, and TS WASM.
//!
//! Covered scorer ids (must match the TS backend): 0=jaro_winkler,
//! 1=levenshtein, 2=token_sort, 3=exact, 4=date. id=2 routes through score-core's
//! `token_sort_normalized_ratio` (the TS-parity lowercase+strip normalize), NOT
//! the un-normalized `score_one(2)` (which the FFI/native path depends on); every
//! other id (incl. 4=date, the #1858 date-aware scorer) delegates to `score_one`.
//! ids 20/21 are the score-wasm-only name scorers over `fs-core` (`given_name_-
//! aliased_jw` / `name_freq_weighted_jw`), scoring against reference-data tables
//! the TS loader injects once at `enableWasm()`.
//!
//! Boundary design: the batch `score_matrix` entry crosses the JS<->WASM boundary
//! ONCE per NxN block (values arrive as one separator-joined string), never per
//! pair -- per the perf-audit lesson that boundary cost dwarfs a single scorer.

use goldenmatch_fs_core::{
    given_name_aliased_sim, name_freq_weighted_sim, AliasTable, SurnameIdfTable,
};
use goldenmatch_score_core::{score_one, token_sort_normalized_ratio};
use std::sync::OnceLock;

// Injected reference-data tables for the two name scorers (ids 20/21). The TS
// loader passes the SAME census / alias data the pure path uses into the setters
// once at `enableWasm()`; fs-core bundles no data, so nothing is embedded in the
// wasm bundle. `OnceLock` first-wins; the data is deterministic.
static SURNAME_IDF: OnceLock<SurnameIdfTable> = OnceLock::new();
static NAME_ALIASES: OnceLock<AliasTable> = OnceLock::new();

// Name-scorer ids, distinct from `score_one`'s 0..=8 (>= 20 leaves headroom for
// score_one growth) so `score_matrix_impl` can branch on them.
const ID_GIVEN_NAME_ALIASED_JW: u8 = 20;
const ID_NAME_FREQ_WEIGHTED_JW: u8 = 21;

/// Install the surname-IDF table from host-shipped census `(name, count)` pairs
/// (`SurnameIdfTable::from_counts` computes the idf with the shared
/// `surnames.surname_idf` formula). Shared by the wasm setter + native tests.
pub fn install_surname_idf(names: Vec<String>, counts: Vec<f64>) {
    let _ = SURNAME_IDF.set(SurnameIdfTable::from_counts(names.into_iter().zip(counts)));
}

/// Install the given-name alias table from parallel `(form, canonical)` EDGE
/// arrays (`forms[i]` is a member of canonical `canonicals[i]`) -- grouped by
/// form into `AliasTable::from_forms`. Two flat arrays keep the wasm-bindgen
/// boundary simple (no nested Vec).
pub fn install_name_aliases(forms: Vec<String>, canonicals: Vec<String>) {
    let mut grouped: std::collections::HashMap<String, Vec<String>> =
        std::collections::HashMap::new();
    for (form, canon) in forms.into_iter().zip(canonicals) {
        grouped.entry(form).or_default().push(canon);
    }
    let _ = NAME_ALIASES.set(AliasTable::from_forms(grouped));
}

/// Install the legal-form variant set for `initialism_match` (id 7). Delegates to
/// score-core's process-global `set_legal_forms` OnceLock (first-wins) so
/// `score_one(7, ...)` drops the SAME legal forms the pure-TS path does. Shared by
/// the wasm setter + native tests.
pub fn install_legal_forms(forms: Vec<String>) {
    let _ = goldenmatch_score_core::set_legal_forms(forms.into_iter().collect());
}

/// Install the business alias table for `alias_match` (id 8). Delegates to
/// score-core's process-global `set_business_aliases` OnceLock (first-wins).
/// `variants` are the normalized legal-form variants (score-core rebuilds them
/// into the SAME trailing-suffix regex Python compiles); `surface_forms[i]` maps
/// to `canonicals[i]` (parallel arrays keep the wasm-bindgen boundary flat -- no
/// nested `Vec<(String, String)>`). Shared by the wasm setter + native tests.
pub fn install_business_aliases(
    variants: Vec<String>,
    surface_forms: Vec<String>,
    canonicals: Vec<String>,
) {
    let pairs: Vec<(String, String)> = surface_forms.into_iter().zip(canonicals).collect();
    let _ = goldenmatch_score_core::set_business_aliases(variants, pairs);
}

/// Install the given-name canonical map for `alias_match` (id 8) from parallel
/// `(normalized, canonical)` arrays (`normalized[i]` -> `canonicals[i]`, the
/// pre-resolved lex-first `min(canonical set)` computed host-side). Delegates to
/// score-core's process-global `set_given_name_canonicals` OnceLock (first-wins).
pub fn install_given_name_canonicals(normalized: Vec<String>, canonicals: Vec<String>) {
    let pairs: Vec<(String, String)> = normalized.into_iter().zip(canonicals).collect();
    let _ = goldenmatch_score_core::set_given_name_canonicals(pairs);
}

/// One pair under `scorer_id`: the single dispatch both batch entries share, so
/// the matrix and the aligned-pairs paths can never score a pair differently.
pub fn score_pair_by_id(scorer_id: u8, a: &str, b: &str) -> f64 {
    match scorer_id {
        // id=2 (token_sort) uses the TS-parity normalized path (lowercase +
        // strip + token-sort), NOT score_one(2)'s un-normalized fuzz::ratio.
        2 => token_sort_normalized_ratio(a, b),
        // id=12 (ensemble) mirrors id=2's override: score_one(12)'s
        // `ensemble_similarity` maxes over the UN-normalized score_one(2),
        // but the pure-TS `ensembleScore` uses the normalized `tokenSortRatio`
        // -- so the WASM arm recomposes ensemble with the TS-parity normalized
        // token_sort (jw + normalized token_sort + 0.8*soundex) to stay 4dp
        // parity with the pure-TS fallback (soundex byte-exact; jw/token_sort
        // to 4dp, the same bar those scorers hold individually vs rapidfuzz).
        12 => {
            let jw = score_one(0, a, b);
            let ts = token_sort_normalized_ratio(a, b);
            let sx = score_one(6, a, b);
            jw.max(ts).max(0.8 * sx)
        }
        // ids 20/21 = the fs-core name scorers over the installed tables; if a
        // table isn't installed the sim degrades to plain JW -- the same
        // table-absent fallback the pure TS path takes.
        ID_GIVEN_NAME_ALIASED_JW => match NAME_ALIASES.get() {
            Some(t) => given_name_aliased_sim(a, b, t),
            None => score_one(0, a, b),
        },
        ID_NAME_FREQ_WEIGHTED_JW => match SURNAME_IDF.get() {
            Some(t) => name_freq_weighted_sim(a, b, t),
            None => score_one(0, a, b),
        },
        _ => score_one(scorer_id, a, b),
    }
}

/// Full row-major NxN similarity matrix for `values` under `scorer_id`.
/// Diagonal = 0.0 and the matrix is symmetric, matching the pure-TS
/// `scoreMatrix` (which fills the upper triangle, mirrors it, and leaves the
/// diagonal 0). NULL handling is done JS-side (this sees only strings).
pub fn score_matrix_impl(values: &[&str], scorer_id: u8) -> Vec<f64> {
    let n = values.len();
    let mut out = vec![0.0_f64; n * n];
    for i in 0..n {
        for j in (i + 1)..n {
            let s = score_pair_by_id(scorer_id, values[i], values[j]);
            out[i * n + j] = s;
            out[j * n + i] = s;
        }
    }
    out
}

/// Aligned pairs: `out[k] = score(left[k], right[k])`. The batch shape for
/// callers whose pairs are not a block's full NxN (one probe against N
/// candidates, EM's random sample, negative evidence over scored pairs).
/// Panics if the two sides differ in length (the TS caller guarantees it).
/// The reference-data matchkey transforms (`legal_form_strip`,
/// `address_normalize`) over a column, from their owner `transforms-core`
/// (decision AC-4). The data is embedded in that crate, so nothing is injected.
/// An unknown name returns `None` (the TS caller falls back to the pure port).
pub fn refdata_transform_batch_impl(values: &[String], transform: &str) -> Option<Vec<String>> {
    let f: fn(&str) -> String = match transform {
        "legal_form_strip" => goldenmatch_transforms_core::legal_form_strip,
        "address_normalize" => goldenmatch_transforms_core::address_normalize,
        _ => return None,
    };
    Some(values.iter().map(|v| f(v)).collect())
}

pub fn score_pairs_impl(left: &[&str], right: &[&str], scorer_id: u8) -> Vec<f64> {
    assert_eq!(left.len(), right.len(), "score_pairs: unequal sides");
    left.iter()
        .zip(right.iter())
        .map(|(a, b)| score_pair_by_id(scorer_id, a, b))
        .collect()
}

/// Domain feature extraction for the TS host: `texts` is the text column
/// joined by `sep` (a separator the caller guarantees is absent from every
/// value; `n` rows, so `n == 0` is passed explicitly since `""` is one empty
/// row). Returns one `sep`-joined string per derived column, in
/// `DomainKind::text_columns()` order with null as `""` (extracted values are
/// never empty), then, for the product kinds, the `__extract_confidence__`
/// values as shortest round-trip decimals. `None` for an unknown kind.
pub fn domain_extract_impl(kind: &str, texts: &str, sep: &str, n: usize) -> Option<Vec<String>> {
    use goldenmatch_score_core::domain::{extract_domain_columns, DomainKind};
    let kind = DomainKind::parse(kind)?;
    let parts: Vec<&str> = if n == 0 {
        Vec::new()
    } else {
        texts.split(sep).collect()
    };
    let cols = extract_domain_columns(kind, &parts);
    let mut out: Vec<String> = cols
        .text
        .into_iter()
        .map(|c| {
            c.iter()
                .map(|v| v.as_deref().unwrap_or(""))
                .collect::<Vec<_>>()
                .join(sep)
        })
        .collect();
    if let Some(conf) = cols.confidence {
        out.push(
            conf.iter()
                .map(|c| format!("{c:?}"))
                .collect::<Vec<_>>()
                .join(sep),
        );
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matrix_is_symmetric_zero_diagonal() {
        // jaro_winkler id=0. "abc"/"abc" on the diagonal stays 0 (diagonal is
        // never scored); off-diagonal is the real score and mirrored.
        let vals = ["abc", "abd", "xyz"];
        let m = score_matrix_impl(&vals, 0);
        assert_eq!(m.len(), 9);
        assert_eq!(m[0], 0.0); // diagonal
        assert_eq!(m[1], m[3]); // symmetric (0,1)==(1,0)
        assert!(m[1] > 0.0 && m[1] < 1.0); // abc~abd is a partial match
    }

    #[test]
    fn score_pairs_matches_the_matrix_cell_for_every_id() {
        // The aligned-pairs entry must score (a, b) exactly as the matrix does,
        // for every dispatch arm (incl. the 2 / 12 overrides), in pair order.
        let left = ["John SMITH", "MARTHA", "1990-05-12", "abc"];
        let right = ["smith john", "MARHTA", "1990-05-21", "xyz"];
        for id in [0u8, 1, 2, 3, 4, 5, 6, 12] {
            let got = score_pairs_impl(&left, &right, id);
            assert_eq!(got.len(), 4);
            for k in 0..4 {
                let m = score_matrix_impl(&[left[k], right[k]], id);
                assert_eq!(got[k], m[1], "id {id} pair {k}");
            }
        }
    }

    #[test]
    fn exact_id3_is_one_or_zero() {
        let vals = ["a", "a", "b"];
        let m = score_matrix_impl(&vals, 3);
        assert_eq!(m[1], 1.0); // (0,1) a==a
        assert_eq!(m[2], 0.0); // (0,2) a!=b
    }

    #[test]
    fn date_id4_separates_typo_from_unrelated() {
        // #1858: id=4 delegates to score_one -> date_similarity. Unrelated ISO
        // dates -> 0.0 (jaro_winkler would give 0.80+); a 1-digit typo stays high.
        let vals = ["1980-01-01", "1980-01-02", "1975-11-30"];
        let m = score_matrix_impl(&vals, 4);
        assert!((m[1] - 0.90).abs() < 1e-9); // (0,1) typo
        assert_eq!(m[2], 0.0); // (0,2) unrelated
    }

    #[test]
    fn name_scorer_ids_20_21_dispatch_to_fs_core() {
        // The ONLY test that installs the process-global name-scorer tables
        // (OnceLock first-wins), so it never races a different-content setter.
        install_name_aliases(
            vec![
                "william".into(),
                "bill".into(),
                "robert".into(),
                "bob".into(),
            ],
            vec![
                "william".into(),
                "william".into(),
                "robert".into(),
                "robert".into(),
            ],
        );
        // Tiny census table: smith common, smyth rare, jones mid.
        install_surname_idf(
            vec!["smith".into(), "smyth".into(), "jones".into()],
            vec![2_000_000.0, 100.0, 500_000.0],
        );

        // id 20 = given_name_aliased_jw: William/Bill share a canonical -> 1.0.
        let m = score_matrix_impl(&["William", "Bill"], ID_GIVEN_NAME_ALIASED_JW);
        assert_eq!(m[1], 1.0);
        // Non-alias falls back to plain JW.
        let m2 = score_matrix_impl(&["William", "Walter"], ID_GIVEN_NAME_ALIASED_JW);
        assert_eq!(m2[1], score_one(0, "William", "Walter"));

        // id 21 = name_freq_weighted_jw: dispatches to the fs-core sim over the
        // installed table (byte-identical to calling the sim directly).
        let table = SURNAME_IDF.get().unwrap();
        let m3 = score_matrix_impl(&["smith", "smyth"], ID_NAME_FREQ_WEIGHTED_JW);
        assert_eq!(m3[1], name_freq_weighted_sim("smith", "smyth", table));
    }

    #[test]
    fn alias_match_id8_dispatches_to_score_core() {
        // The ONLY test that installs the process-global alias tables (business +
        // given-name OnceLocks, first-wins), so it never races a different-content
        // setter. id 8 flows through score_matrix_impl's `_ => score_one` arm.
        install_business_aliases(
            // A tiny legal-form variant list (strip_re alternation) + a
            // surface->canonical alias map (google/alphabet inc -> alphabet).
            vec!["inc".into(), "llc".into(), "corp".into()],
            vec![
                "alphabet".into(),
                "google".into(),
                "google".into(),
                "alphabet".into(),
            ],
            vec![
                "alphabet".into(),
                "alphabet".into(),
                "alphabet".into(),
                "alphabet".into(),
            ],
        );
        install_given_name_canonicals(
            vec![
                "bob".into(),
                "robert".into(),
                "bill".into(),
                "william".into(),
            ],
            vec![
                "robert".into(),
                "robert".into(),
                "william".into(),
                "william".into(),
            ],
        );

        // Business: "Google LLC" and "Alphabet Inc." both canonicalize to
        // "alphabet" (legal form stripped, surface mapped) -> 1.0.
        let m = score_matrix_impl(&["Google LLC", "Alphabet Inc."], 8);
        assert_eq!(m[1], 1.0);
        // Given-name: "Bob" and "Robert" share canonical "robert" -> 1.0.
        let m2 = score_matrix_impl(&["Bob", "Robert"], 8);
        assert_eq!(m2[1], 1.0);
        // Unrelated -> 0.0 (no shared canonical on either table).
        let m3 = score_matrix_impl(&["Acme", "Umbrella"], 8);
        assert_eq!(m3[1], 0.0);
    }

    #[test]
    fn token_sort_id2_normalizes_and_is_order_invariant() {
        // id=2 must use the TS-parity normalized path: order-invariant + case/
        // punctuation-insensitive. "John SMITH" vs "smith john" -> 1.0.
        let vals = ["John SMITH", "smith john"];
        let m = score_matrix_impl(&vals, 2);
        assert!((m[1] - 1.0).abs() < 1e-9);
        // The UN-normalized score_one(2) would NOT be 1.0 here (case +
        // token-order differ before normalization).
        let raw = goldenmatch_score_core::score_one(2, "John SMITH", "smith john");
        assert!(raw < 1.0);
    }

    #[test]
    fn ensemble_id12_uses_normalized_token_sort() {
        use goldenmatch_score_core::{score_one, token_sort_normalized_ratio};
        // id=12 must recompose ensemble with the NORMALIZED token_sort (not the
        // un-normalized one score_one(12)/ensemble_similarity uses), so it stays
        // parity with the pure-TS `ensembleScore`.
        for (a, b) in [
            ("John SMITH", "smith john"), // token-sort dominates -> 1.0
            ("Robert", "Rupert"),         // soundex R163 -> 0.8 bonus
            ("MARTHA", "MARHTA"),         // jw dominates
            ("", ""),                     // empty -> soundex guard 0.0, jw/ts 1.0
        ] {
            let m = score_matrix_impl(&[a, b], 12);
            let want = score_one(0, a, b)
                .max(token_sort_normalized_ratio(a, b))
                .max(0.8 * score_one(6, a, b));
            assert!(
                (m[1] - want).abs() < 1e-12,
                "ensemble {a:?}/{b:?}: {} vs {want}",
                m[1]
            );
        }
        // The normalized token_sort makes "John SMITH"/"smith john" -> 1.0, where
        // score_one(12) (un-normalized token_sort) would score lower.
        let m = score_matrix_impl(&["John SMITH", "smith john"], 12);
        assert!((m[1] - 1.0).abs() < 1e-9);
        assert!(score_one(12, "John SMITH", "smith john") < 1.0);
    }
}

#[cfg(target_arch = "wasm32")]
mod wasm {
    use super::{
        install_business_aliases, install_given_name_canonicals, install_legal_forms,
        install_name_aliases, install_surname_idf, refdata_transform_batch_impl, score_matrix_impl,
        score_pairs_impl,
    };
    use wasm_bindgen::prelude::*;

    /// Domain feature extraction (see `domain_extract_impl`). Throws on an
    /// unknown kind.
    #[wasm_bindgen]
    pub fn domain_extract(
        kind: &str,
        texts: &str,
        sep: &str,
        n: usize,
    ) -> Result<Vec<String>, JsError> {
        super::domain_extract_impl(kind, texts, sep, n)
            .ok_or_else(|| JsError::new(&format!("unknown domain kind {kind:?}")))
    }

    /// Python `_detect_product_subdomain` over the host's sample (the first
    /// `min(200, n)` values), joined by `sep`; `n` values.
    #[wasm_bindgen]
    pub fn domain_detect_product_subdomain(sample: &str, sep: &str, n: usize) -> String {
        let parts: Vec<&str> = if n == 0 {
            Vec::new()
        } else {
            sample.split(sep).collect()
        };
        goldenmatch_score_core::domain::detect_product_subdomain(&parts).to_string()
    }

    /// JS entry: `values` is one string with fields joined by `sep` (a 1-char
    /// separator the caller guarantees is absent from the data, e.g. U+001E).
    /// Returns the flat row-major NxN matrix as a Float64Array.
    #[wasm_bindgen]
    pub fn score_matrix(values: &str, sep: &str, scorer_id: u8) -> Vec<f64> {
        let parts: Vec<&str> = if values.is_empty() {
            Vec::new()
        } else {
            values.split(sep).collect()
        };
        score_matrix_impl(&parts, scorer_id)
    }

    /// JS entry for aligned pairs: `left` and `right` are each one string of
    /// `sep`-joined fields with the same count; returns one score per pair.
    /// Always splits (an empty string is ONE empty field, so a lone `("", "")`
    /// pair survives); the caller never calls with zero pairs.
    #[wasm_bindgen]
    pub fn score_pairs(left: &str, right: &str, sep: &str, scorer_id: u8) -> Vec<f64> {
        let l: Vec<&str> = left.split(sep).collect();
        let r: Vec<&str> = right.split(sep).collect();
        score_pairs_impl(&l, &r, scorer_id)
    }

    /// Install the surname-IDF table for `name_freq_weighted_jw` (id 21). Called
    /// once by the TS loader at `enableWasm()` with the census `(name, count)`
    /// data the pure path uses (`censusSurnames.ts`).
    #[wasm_bindgen]
    pub fn set_surname_idf(names: Vec<String>, counts: Vec<f64>) {
        install_surname_idf(names, counts);
    }

    /// Install the given-name alias table for `given_name_aliased_jw` (id 20) from
    /// parallel `(form, canonical)` edge arrays.
    #[wasm_bindgen]
    pub fn set_name_aliases(forms: Vec<String>, canonicals: Vec<String>) {
        install_name_aliases(forms, canonicals);
    }

    /// Install the legal-form variant set for `initialism_match` (id 7). Called
    /// once by the TS loader at `enableWasm()` with the ported
    /// `entity_form_variants()` list (`refdata/business.ts`).
    #[wasm_bindgen]
    pub fn set_legal_forms(forms: Vec<String>) {
        install_legal_forms(forms);
    }

    /// Install the business alias table for `alias_match` (id 8). Called once by
    /// the TS loader at `enableWasm()` with the ported legal-form variants +
    /// surface->canonical alias map (`refdata/business.ts`).
    #[wasm_bindgen]
    pub fn set_business_aliases(
        variants: Vec<String>,
        surface_forms: Vec<String>,
        canonicals: Vec<String>,
    ) {
        install_business_aliases(variants, surface_forms, canonicals);
    }

    /// `legal_form_strip` / `address_normalize` over a column (non-null values;
    /// the TS caller keeps nulls out). Throws on an unknown transform name.
    #[wasm_bindgen]
    pub fn refdata_transform_batch(
        values: Vec<String>,
        transform: &str,
    ) -> Result<Vec<String>, JsError> {
        refdata_transform_batch_impl(&values, transform)
            .ok_or_else(|| JsError::new(&format!("not a refdata transform: {transform}")))
    }

    /// Install the given-name canonical map for `alias_match` (id 8) from parallel
    /// `(normalized, canonical)` arrays. Called once by the TS loader at
    /// `enableWasm()` with the pre-resolved lex-first nickname map.
    #[wasm_bindgen]
    pub fn set_given_name_canonicals(normalized: Vec<String>, canonicals: Vec<String>) {
        install_given_name_canonicals(normalized, canonicals);
    }
}
