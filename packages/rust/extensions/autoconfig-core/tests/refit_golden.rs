//! Replays `golden/refit_vectors.json`: random controller signal histories and
//! what the PURE PYTHON refit policy (`HeuristicRefitPolicy` over
//! `DEFAULT_RULES`) decided for each, emitted by
//! `packages/python/goldenmatch/scripts/emit_refit_core_vectors.py`.
//!
//! Exact comparison: the rule that fired, its rationale text (the oscillation
//! guard compares it), the config diff, the prediction, the declared targets,
//! and which rules were marked fired. Numbers in `config_diff` compare as
//! f64 with a 1e-12 tolerance (JSON round-trip).
use goldenmatch_autoconfig_core::{decide_refit, RefitInput, RefitOutput};
use serde_json::{json, Value};

const VECTORS: &str = include_str!("../golden/refit_vectors.json");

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

fn observed(out: &RefitOutput) -> Value {
    match out {
        RefitOutput::Satisfied { mark_fired } => {
            let mut m = mark_fired.clone();
            m.sort();
            json!({"kind": "satisfied", "mark_fired": m})
        }
        RefitOutput::Propose {
            targets,
            proposal: p,
            mark_fired,
            ..
        } => {
            let mut m = mark_fired.clone();
            m.sort();
            json!({
                "kind": "propose",
                "rule_name": p.rule_name,
                "rationale": p.rationale,
                "config_diff": p.config_diff,
                "expand_sample": p.expand_sample,
                "targets": targets,
                "predicts": p.predicts,
                "predicts_direction": p.predicts_direction,
                "mark_fired": m,
            })
        }
        RefitOutput::Need { indicator, args } => {
            json!({"kind": "need", "indicator": indicator, "args": args})
        }
    }
}

#[derive(serde::Deserialize)]
struct Case {
    input: RefitInput,
    expected: Value,
}

#[derive(serde::Deserialize)]
struct Doc {
    cases: Vec<Case>,
}

#[test]
fn refit_matches_python_reference() {
    // Deserialize straight from the text: going through `Value` first would
    // re-sort the profile's maps, and several rules pick "the first column
    // that qualifies" in the host's insertion order.
    let doc: Doc = serde_json::from_str(VECTORS).expect("refit_vectors.json parses");
    let cases = doc.cases;
    assert!(cases.len() >= 80, "expected the full vector set");
    let mut fired = std::collections::BTreeSet::new();
    for (i, case) in cases.iter().enumerate() {
        let got = observed(&decide_refit(&case.input));
        let want = &case.expected;
        assert!(
            approx_eq(&got, want),
            "case {i}:\n  python: {want}\n  core:   {got}"
        );
        if let Some(n) = want.get("rule_name").and_then(Value::as_str) {
            fired.insert(n.to_string());
        }
    }
    // The vectors exercise most of the table; a generator change that starves
    // it shows up here rather than as a silently weaker test.
    assert!(
        fired.len() >= 12,
        "only {} rules exercised: {fired:?}",
        fired.len()
    );
}
