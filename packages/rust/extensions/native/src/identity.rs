//! Identity-transition decisions: a thin PyO3 shim over the pyo3-free
//! `goldenmatch-identity-core` crate, which owns the rule.
//!
//! One call decides a chunk of resolve clusters. Only integers cross: the host
//! keeps record and entity ids and maps them to indexes (see the core crate's
//! module docs for the encoding). Python's `goldenmatch.identity.transitions`
//! builds the input and holds the pure-Python fallback.
use goldenmatch_identity_core::decide_clusters;
use goldenmatch_identity_core::ops_json::manual_op;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// `(action, entity, loser_offsets, losers, changed)` for a chunk of clusters.
/// `action` is 0 skip, 1 create, 2 absorb, 3 merge.
type IdentityDecisions = (Vec<u8>, Vec<i64>, Vec<u32>, Vec<u32>, Vec<bool>);

#[pyfunction]
pub fn identity_decide_clusters(
    py: Python<'_>,
    member_offsets: Vec<u32>,
    owner: Vec<i64>,
    owned_record: Vec<i64>,
    entity_age_rank: Vec<u32>,
    emit_singletons: bool,
) -> PyResult<IdentityDecisions> {
    let d = py
        .detach(|| {
            decide_clusters(
                &member_offsets,
                &owner,
                &owned_record,
                &entity_age_rank,
                emit_singletons,
            )
        })
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    Ok((
        d.action.into_iter().map(|a| a as u8).collect(),
        d.entity,
        d.loser_offsets,
        d.losers,
        d.changed,
    ))
}

/// One manual identity operation (merge, split, claim, claim lifecycle,
/// mediation, open conflicts): a JSON request in, a JSON result or
/// `{"error": code}` out. See the core's `ops_json` module for the shapes.
/// `goldenmatch.identity.manual_ops` builds the request and holds the fallback.
#[pyfunction]
pub fn identity_manual_op(request: &str) -> String {
    manual_op(request)
}
