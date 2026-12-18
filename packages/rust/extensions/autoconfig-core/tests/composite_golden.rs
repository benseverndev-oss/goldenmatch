//! Replays `golden/composite_vectors.json`: random column-profile sets and the
//! composite identity matchkeys the PURE PYTHON reference
//! (`autoconfig._build_composite_matchkeys_pure`) built for each, emitted by
//! `packages/python/goldenmatch/scripts/emit_composite_core_vectors.py`.
//!
//! Exact comparison: names, order, fields and transforms.
use goldenmatch_autoconfig_core::{decide_composite_matchkeys, CompositeInput, CompositeMatchkey};

const VECTORS: &str = include_str!("../golden/composite_vectors.json");

#[derive(serde::Deserialize)]
struct Case {
    input: CompositeInput,
    expected: Vec<CompositeMatchkey>,
}

#[derive(serde::Deserialize)]
struct Doc {
    cases: Vec<Case>,
}

#[test]
fn composite_matches_python_reference() {
    let doc: Doc = serde_json::from_str(VECTORS).expect("composite_vectors.json parses");
    assert!(doc.cases.len() >= 200, "expected the full vector set");
    let mut seen = std::collections::BTreeSet::new();
    for (i, case) in doc.cases.iter().enumerate() {
        let got = decide_composite_matchkeys(&case.input);
        assert_eq!(
            got,
            case.expected,
            "case {i}: input {:?}",
            serde_json::to_string(&case.input).unwrap()
        );
        for mk in &got {
            seen.insert(mk.name.clone());
        }
    }
    // Every composite fires somewhere; a generator change that starves one
    // shows up here rather than as a silently weaker test.
    assert_eq!(
        seen.into_iter().collect::<Vec<_>>(),
        ["exact_identity", "exact_identity_name", "phonetic_identity"]
    );
}
