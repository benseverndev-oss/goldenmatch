//! survivorship-core against the shared conformance corpus.
//!
//! `tests/fixtures/survivorship_corpus.json` is emitted from Python `merge_field`
//! (the reference) by `packages/python/goldenmatch/scripts/emit_survivorship_corpus.py`.
//! [`merge_field_full`] must match every case exactly (value, confidence and
//! winning member). The Spark-facing `merge_field` takes values only: it must
//! match the value-only cases and refuse the strategies that need sources or dates.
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

/// Every case, every input: value, confidence and winning member must equal
/// `merge_field`'s. This is the gate the fused kernel's strategy code is held to
/// once it calls `decide`.
#[test]
fn every_case_matches_merge_field_exactly() {
    use goldenmatch_survivorship_core::{merge_field_full, FieldInputs};
    let strs = |v: &Value| -> Vec<Option<String>> {
        v.as_array()
            .map(|a| a.iter().map(|x| x.as_str().map(str::to_string)).collect())
            .unwrap_or_default()
    };
    let mut checked = 0;
    for case in corpus() {
        let id = &case["id"];
        let strategy = case["strategy"].as_str().unwrap();
        let values = strs(&case["values"]);
        let values: Vec<Option<&str>> = values.iter().map(|v| v.as_deref()).collect();
        let sources = strs(&case["sources"]);
        let sources: Vec<Option<&str>> = sources.iter().map(|v| v.as_deref()).collect();
        let priority = strs(&case["source_priority"]);
        let priority: Vec<&str> = priority.iter().flatten().map(String::as_str).collect();
        let dates = strs(&case["dates"]);
        let dates: Vec<Option<&str>> = dates.iter().map(|v| v.as_deref()).collect();
        let weights: Option<Vec<f64>> = case.get("quality_weights").map(|w| {
            w.as_array()
                .unwrap()
                .iter()
                .map(|x| x.as_f64().unwrap())
                .collect()
        });
        let edges: Option<Vec<(usize, usize, f64)>> = case.get("pair_scores").map(|p| {
            p.as_array()
                .unwrap()
                .iter()
                .map(|e| {
                    (
                        e[0].as_u64().unwrap() as usize,
                        e[1].as_u64().unwrap() as usize,
                        e[2].as_f64().unwrap(),
                    )
                })
                .collect()
        });
        // The batch path passes sources only to source_priority and dates only
        // to most_recent; the emitter recorded merge_field's answer the same way.
        let inputs = FieldInputs {
            sources: (strategy == "source_priority").then_some(sources.as_slice()),
            source_priority: &priority,
            dates: case.get("dates").map(|_| dates.as_slice()),
            quality_weights: weights.as_deref(),
            pair_scores: edges.as_deref(),
        };
        let got = merge_field_full(&values, strategy, &inputs)
            .unwrap_or_else(|e| panic!("case {id}: refused: {}", e.0));
        let want = &case["expected"];
        assert_eq!(
            got.value.as_deref(),
            want["value"].as_str(),
            "case {id}: value"
        );
        assert_eq!(
            got.source_index,
            want["source_index"].as_u64().map(|i| i as usize),
            "case {id}: source_index"
        );
        let wc = want["confidence"].as_f64().unwrap();
        assert!(
            (got.confidence - wc).abs() <= 1e-12,
            "case {id}: {strategy} confidence {} != {wc}",
            got.confidence
        );
        checked += 1;
    }
    assert_eq!(checked, 480);
}
