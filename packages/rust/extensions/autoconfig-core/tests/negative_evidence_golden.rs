//! Replays `golden/negative_evidence_vectors.json`: random configs, real Arrow
//! frames and column priors, and the negative evidence the PURE PYTHON
//! reference (`autoconfig_negative_evidence._promote_negative_evidence_pure`)
//! promoted for each, emitted by
//! `packages/python/goldenmatch/scripts/emit_negative_evidence_core_vectors.py`.
//! Every frame measurement is answered in the input, so each case decides in
//! one call.
//!
//! Exact comparison: fields, order, scorers, penalties, thresholds, row keys.
use goldenmatch_autoconfig_core::{decide_negative_evidence, NeInput, NeOutput};

const VECTORS: &str = include_str!("../golden/negative_evidence_vectors.json");

#[derive(serde::Deserialize)]
struct Case {
    input: NeInput,
    expected: NeOutput,
}

#[derive(serde::Deserialize)]
struct Doc {
    cases: Vec<Case>,
}

#[test]
fn negative_evidence_matches_python_reference() {
    let doc: Doc = serde_json::from_str(VECTORS).expect("negative_evidence_vectors.json parses");
    assert!(doc.cases.len() >= 300, "expected the full vector set");
    let (mut fd, mut row_key, mut numeric, mut unchanged) = (0, 0, 0, 0);
    for (i, case) in doc.cases.iter().enumerate() {
        let got = decide_negative_evidence(&case.input);
        assert_eq!(
            got,
            case.expected,
            "case {i}: input {}",
            serde_json::to_string(&case.input).unwrap()
        );
        if let NeOutput::Decided {
            unchanged: u,
            matchkeys,
        } = &got
        {
            unchanged += usize::from(*u);
            for m in matchkeys {
                row_key += m.row_keys.len();
                for f in &m.add {
                    fd += usize::from(f.penalty != 0.3);
                    numeric += usize::from(f.scorer == "exact" && f.transforms.is_empty());
                }
            }
        }
    }
    // Every branch fires somewhere; a generator change that starves one shows
    // up here rather than as a silently weaker test.
    assert!(fd > 0 && row_key > 0 && numeric > 0 && unchanged > 0);
}
