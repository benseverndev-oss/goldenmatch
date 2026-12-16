//! survivorship-core against the shared conformance corpus.
//!
//! `tests/fixtures/survivorship_corpus.json` is emitted from Python `merge_field`
//! (the reference) by `packages/python/goldenmatch/scripts/emit_survivorship_corpus.py`.
//! This crate takes values and a strategy only, so today it answers the cases that
//! carry no quality weights and no pair scores, and it must REFUSE the strategies
//! that need sources or dates. Plan step 4 widens it to every case; the counts
//! asserted below are a floor so that widening shows up here.
use goldenmatch_survivorship_core::{merge_field, supports};
use serde_json::Value;

fn corpus() -> Vec<Value> {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/tests/fixtures/survivorship_corpus.json"
    );
    let text = std::fs::read_to_string(path).expect("corpus fixture");
    let json: Value = serde_json::from_str(&text).expect("corpus parses");
    json["cases"].as_array().expect("cases").clone()
}

#[test]
fn value_only_cases_match_merge_field() {
    let mut checked = 0;
    let mut refused = 0;
    for case in corpus() {
        let id = &case["id"];
        let strategy = case["strategy"].as_str().unwrap();
        let values: Vec<Option<&str>> = case["values"]
            .as_array()
            .unwrap()
            .iter()
            .map(Value::as_str)
            .collect();
        if !supports(strategy) {
            assert!(
                merge_field(&values, strategy).is_err(),
                "case {id}: {strategy} must be refused, not approximated"
            );
            refused += 1;
            continue;
        }
        // Inputs this crate does not take yet: the answer can depend on them.
        if case.get("quality_weights").is_some() || case.get("pair_scores").is_some() {
            continue;
        }
        let got = merge_field(&values, strategy).unwrap();
        let want = case["expected"]["value"].as_str().map(str::to_string);
        assert_eq!(got, want, "case {id}: {strategy} on {values:?}");
        checked += 1;
    }
    assert!(checked >= 150, "only {checked} value-only cases checked");
    assert_eq!(
        refused, 120,
        "source_priority + most_recent cases are refused"
    );
}
