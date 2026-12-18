//! Replays `golden/threshold_vectors.json`: random and real-frame inputs for
//! the three steps of the weighted threshold (`ladder`, `nudge`, `finalize`)
//! and what the PURE PYTHON reference decided for each (`autoconfig.py`
//! `_adaptive_threshold_pure`, `_nudge_weighted_thresholds_pure`,
//! `_drop_uninformative_blocking_fields` + `_drop_constant_scored_fields`),
//! emitted by `packages/python/goldenmatch/scripts/emit_threshold_core_vectors.py`.
//!
//! Exact comparison, floats included: the core reproduces CPython's `sum` and
//! `round`, so a threshold that differs in the last bit fails.
use goldenmatch_autoconfig_core::{
    decide_threshold, ThresholdInput, ThresholdOutput, ThresholdStep,
};

const VECTORS: &str = include_str!("../golden/threshold_vectors.json");

#[derive(serde::Deserialize)]
struct Case {
    origin: String,
    input: ThresholdInput,
    expected: ThresholdOutput,
}

#[derive(serde::Deserialize)]
struct Doc {
    cases: Vec<Case>,
}

#[test]
fn threshold_matches_python_reference() {
    let doc: Doc = serde_json::from_str(VECTORS).expect("threshold_vectors.json parses");
    assert!(doc.cases.len() >= 360, "expected the full vector set");
    let (mut rescaled, mut constant, mut nudged, mut fixture) = (0, 0, 0, 0);
    for (i, case) in doc.cases.iter().enumerate() {
        let got = decide_threshold(&case.input);
        assert_eq!(
            got,
            case.expected,
            "case {i} ({}): input {}",
            case.origin,
            serde_json::to_string(&case.input).unwrap()
        );
        if case.origin.starts_with("fixture:") {
            fixture += 1;
        }
        let inp = &case.input.matchkeys;
        match (case.input.step, &got) {
            (ThresholdStep::Finalize, ThresholdOutput::Finalize { matchkeys }) => {
                rescaled += matchkeys
                    .iter()
                    .filter(|m| !m.blocking_dropped.is_empty())
                    .count();
                constant += matchkeys
                    .iter()
                    .filter(|m| !m.constant_dropped.is_empty())
                    .count();
            }
            (ThresholdStep::Nudge, ThresholdOutput::Nudge { matchkeys }) => {
                nudged += inp
                    .iter()
                    .zip(matchkeys)
                    .filter(|(a, b)| a.threshold != b.threshold)
                    .count();
            }
            _ => {}
        }
    }
    // A generator change that starves a branch shows up here rather than as a
    // silently weaker test.
    assert!(rescaled >= 20 && constant >= 20 && nudged >= 20 && fixture >= 20);
}
