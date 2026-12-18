//! Replays `golden/blocking_vectors.json`: real `build_blocking` calls on real
//! frames, with what the PURE PYTHON builder (`autoconfig._build_blocking_pure`,
//! the pre-M7 body) returned on each, emitted by
//! `packages/python/goldenmatch/scripts/emit_blocking_core_vectors.py`.
//!
//! The replay runs the two-phase exchange from scratch: it starts with no
//! measurements, answers each `need` from the recorded host measurements, and
//! checks that the core asked for exactly the recorded keys in each round. The
//! decision must then equal Python's: the `BlockingConfig` fields it set, the
//! LLM hand-off and every log line, byte for byte.
use goldenmatch_autoconfig_core::{
    decide_blocking, decide_blocking_promotion, BlockingInput, BlockingOutput, PromotionInput,
};
use indexmap::IndexMap;
use serde_json::Value;

const VECTORS: &str = include_str!("../golden/blocking_vectors.json");

#[derive(serde::Deserialize)]
struct Case {
    source: String,
    input: BlockingInput,
    rounds: Vec<Vec<String>>,
    expected: Value,
}

#[derive(serde::Deserialize)]
struct PromotionCase {
    input: PromotionInput,
    expected: Value,
}

#[derive(serde::Deserialize)]
struct Doc {
    cases: Vec<Case>,
    promotion: Vec<PromotionCase>,
}

fn replay(case: &Case) -> Result<Value, String> {
    let answers: IndexMap<String, Value> = case.input.measured.clone();
    let mut inp = case.input.clone();
    inp.measured = IndexMap::new();
    for (round, want) in case.rounds.iter().enumerate() {
        match decide_blocking(&inp) {
            BlockingOutput::Need { measure } => {
                let keys: Vec<String> = measure.iter().map(|r| r.key.clone()).collect();
                if &keys != want {
                    return Err(format!(
                        "round {round}: asked {keys:?}, python host measured {want:?}"
                    ));
                }
                for k in keys {
                    let v = answers
                        .get(&k)
                        .ok_or(format!("no recorded answer for {k:?}"))?;
                    inp.measured.insert(k, v.clone());
                }
            }
            other => return Err(format!("round {round}: decided early: {other:?}")),
        }
    }
    serde_json::to_value(decide_blocking(&inp)).map_err(|e| e.to_string())
}

#[test]
fn blocking_matches_python_builder() {
    let doc: Doc = serde_json::from_str(VECTORS).expect("blocking_vectors.json parses");
    assert!(doc.cases.len() >= 400, "expected the full vector set");
    assert!(
        doc.cases.iter().filter(|c| c.source == "real").count() >= 10,
        "expected the real-frame cases from the conformance datasets"
    );
    let mut strategies = std::collections::BTreeSet::new();
    for (i, case) in doc.cases.iter().enumerate() {
        let got = replay(case).unwrap_or_else(|e| panic!("case {i} ({}): {e}", case.source));
        assert_eq!(
            got, case.expected,
            "case {i} ({}):\n  python: {}\n  core:   {got}",
            case.source, case.expected
        );
        let strategy = case.expected["config"]
            .get("strategy")
            .and_then(Value::as_str)
            .unwrap_or(if case.expected["from_llm"] == Value::Bool(true) {
                "llm"
            } else {
                "static"
            });
        strategies.insert(strategy.to_string());
    }
    // static, multi_pass, canopy, token, simhash, lsh and the LLM hand-off.
    assert_eq!(strategies.len(), 7, "strategies exercised: {strategies:?}");
}

#[test]
fn promotion_matches_python() {
    let doc: Doc = serde_json::from_str(VECTORS).expect("blocking_vectors.json parses");
    assert!(doc.promotion.len() >= 100);
    for (i, case) in doc.promotion.iter().enumerate() {
        let got = serde_json::to_value(decide_blocking_promotion(&case.input)).unwrap();
        assert_eq!(got, case.expected, "promotion case {i}");
    }
}
