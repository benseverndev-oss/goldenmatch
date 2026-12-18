//! Replays `golden/exclusions_vectors.json`: `decide_exclusions` inputs and what
//! the PURE PYTHON reference (`decide_exclusions_pure` in
//! `goldenmatch/core/autoconfig_exclusions_core.py`) decided for each, emitted
//! by `packages/python/goldenmatch/scripts/emit_exclusions_core_vectors.py`.
//!
//! The real-frame cases are every call the exclusion block of
//! `auto_configure_df` makes on the eight cross-engine conformance datasets;
//! the random ones push each detector's edges. Exact comparison (evidence
//! floats within 1e-12 after the JSON round-trip): the `need` lists, every
//! excluded column's detector, reason text and evidence, in frame order.
use goldenmatch_autoconfig_core::{decide_exclusions, ExclusionsInput};
use serde_json::Value;

const VECTORS: &str = include_str!("../golden/exclusions_vectors.json");

fn approx_eq(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => {
            (x.as_f64().unwrap() - y.as_f64().unwrap()).abs() <= 1e-12
        }
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(p, q)| approx_eq(p, q))
        }
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len()
                && x.iter()
                    .all(|(k, v)| y.get(k).is_some_and(|w| approx_eq(v, w)))
        }
        _ => a == b,
    }
}

#[derive(serde::Deserialize)]
struct Case {
    source: String,
    input: ExclusionsInput,
    expected: Value,
}

#[derive(serde::Deserialize)]
struct Doc {
    cases: Vec<Case>,
}

#[test]
fn exclusions_match_python_reference() {
    let doc: Doc = serde_json::from_str(VECTORS).expect("exclusions_vectors.json parses");
    assert!(doc.cases.len() >= 200, "expected the full vector set");
    assert!(
        doc.cases.iter().filter(|c| c.source == "real").count() >= 16,
        "expected the real-frame cases from the conformance datasets"
    );
    let mut detectors = std::collections::BTreeSet::new();
    for (i, case) in doc.cases.iter().enumerate() {
        let got = serde_json::to_value(decide_exclusions(&case.input)).unwrap();
        let want = &case.expected;
        assert!(
            approx_eq(&got, want),
            "case {i} ({}):\n  python: {want}\n  core:   {got}",
            case.source
        );
        if let Some(ex) = want.get("excluded").and_then(Value::as_array) {
            for e in ex {
                detectors.insert(e["detector"].as_str().unwrap().to_string());
            }
        }
    }
    // Every detector plus the force-exclude override fires somewhere; a
    // generator change that starves one shows up here.
    assert_eq!(detectors.len(), 7, "detectors exercised: {detectors:?}");
}
