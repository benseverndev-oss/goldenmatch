//! Replays the refdata golden vectors the PURE PYTHON fallback wrote
//! (`packages/python/goldenmatch/scripts/emit_refdata_transforms.py`): every
//! `legal_form_strip` / `address_normalize` case and the chains through
//! `apply_transforms` must match byte for byte.
use goldenmatch_transforms_core::{apply_transform, apply_transforms};
use serde_json::Value;

fn golden() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/tests/fixtures/refdata_transforms_golden.json"
    );
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

#[test]
fn every_case_matches_python() {
    let doc = golden();
    let cases = doc["cases"].as_array().unwrap();
    assert!(cases.len() > 1500, "corpus shrank: {}", cases.len());
    let mut bad = Vec::new();
    for c in cases {
        let name = c["transform"].as_str().unwrap();
        let got = apply_transform(c["input"].as_str(), name).unwrap();
        if got.as_deref() != c["expected"].as_str() {
            bad.push(format!(
                "{name} {:?}: rust {:?} python {:?}",
                c["input"], got, c["expected"]
            ));
        }
    }
    assert!(
        bad.is_empty(),
        "{} mismatches:\n{}",
        bad.len(),
        bad.join("\n")
    );
}

#[test]
fn chains_match_python() {
    let doc = golden();
    for c in doc["chains"].as_array().unwrap() {
        let chain: Vec<&str> = c["chain"]
            .as_array()
            .unwrap()
            .iter()
            .map(|t| t.as_str().unwrap())
            .collect();
        let got = apply_transforms(c["input"].as_str(), &chain).unwrap();
        assert_eq!(
            got.as_deref(),
            c["expected"].as_str(),
            "{chain:?} {:?}",
            c["input"]
        );
    }
}
