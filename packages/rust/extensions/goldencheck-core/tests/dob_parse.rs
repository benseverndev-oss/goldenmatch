//! Cross-surface parity for `%Y-%m-%d` date parsing: the core `str_to_date`
//! kernel (chrono, the semantic owner) must give the epoch day Python's
//! goldencheck `age_validation._parse_date32` gives (Polars `str.to_date`) for
//! every case in the `dobParse` section of the TS check-kernel vectors
//! (emitted by `packages/python/goldencheck/scripts/gen_check_kernel_vectors_js.py`),
//! which the TS age-validation parser also replays. Two-digit and `00xx` years
//! are literal years: `50-03-04` is the year 50, never 1950.

use chrono::NaiveDate;
use goldencheck_core::str_to_date;
use serde_json::Value;
use std::path::PathBuf;

#[test]
fn str_to_date_matches_python_dob_vectors() {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../typescript/goldencheck/tests/parity/fixtures/check_kernel_vectors.json");
    let fx: Value = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
    let cases = fx["dobParse"].as_array().expect("dobParse section");
    assert!(cases.len() > 40, "dobParse vectors missing");
    let epoch = NaiveDate::from_ymd_opt(1970, 1, 1).unwrap();
    for c in cases {
        let s = c["s"].as_str().unwrap().to_string();
        let got = str_to_date(&[Some(s.clone())], "%Y-%m-%d")
            .pop()
            .unwrap()
            .map(|iso| {
                let d = NaiveDate::parse_from_str(&iso, "%Y-%m-%d").unwrap();
                d.signed_duration_since(epoch).num_days()
            });
        let want = c["expected"].as_i64();
        assert_eq!(got, want, "str_to_date({s:?})");
    }
}
