//! Replays `golden/fields_vectors.json`: `decide_fields` inputs and what the
//! PURE PYTHON reference (`decide_fields_py` in
//! `goldenmatch/core/autoconfig_fields_core.py`) decided for each, emitted by
//! `packages/python/goldenmatch/scripts/emit_fields_core_vectors.py`.
//!
//! The real-frame cases are every call `build_matchkeys` makes on the eight
//! cross-engine conformance datasets; the random ones push each branch's
//! edges. Exact comparison (weights compare as f64 within 1e-12 after the JSON
//! round-trip): the need lists, every field's scorer / weight / transforms /
//! TF mark, the skip reasons (text Python logs and the facility NE reads), the
//! truncation and the person-name basket.
use goldenmatch_autoconfig_core::{decide_fields, FieldsInput};
use serde_json::Value;

const VECTORS: &str = include_str!("../golden/fields_vectors.json");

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
    input: FieldsInput,
    expected: Value,
}

#[derive(serde::Deserialize)]
struct Doc {
    cases: Vec<Case>,
}

#[test]
fn fields_match_python_reference() {
    let doc: Doc = serde_json::from_str(VECTORS).expect("fields_vectors.json parses");
    assert!(doc.cases.len() >= 150, "expected the full vector set");
    assert!(
        doc.cases.iter().filter(|c| c.source == "real").count() >= 16,
        "expected the real-frame cases from the conformance datasets"
    );
    let mut kinds = std::collections::BTreeSet::new();
    for (i, case) in doc.cases.iter().enumerate() {
        let got = serde_json::to_value(decide_fields(&case.input)).unwrap();
        let want = &case.expected;
        assert!(
            approx_eq(&got, want),
            "case {i} ({}):\n  python: {want}\n  core:   {got}",
            case.source
        );
        if let Some(skips) = want.get("skipped_exact").and_then(Value::as_array) {
            for s in skips {
                kinds.insert(s["kind"].as_str().unwrap().to_string());
            }
        }
    }
    // Every exact-matchkey skip path is exercised; a generator change that
    // starves one shows up here rather than as a silently weaker test.
    assert_eq!(kinds.len(), 6, "skip kinds exercised: {kinds:?}");
}
