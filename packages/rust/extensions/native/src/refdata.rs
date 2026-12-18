//! The reference-data matchkey transforms (`legal_form_strip`,
//! `address_normalize`) -- thin PyO3 shims over their one owner,
//! `goldenmatch-transforms-core` (`src/refdata.rs`, decision AC-4). Python routes
//! `goldenmatch.refdata.{business,addresses}` here by default (component
//! `refdata_transforms`); the pure-Python functions are the fallback, held to the
//! same golden vectors TS replays through score-wasm.

use goldenmatch_transforms_core::{address_normalize, legal_form_strip};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

fn pick(transform: &str) -> PyResult<fn(&str) -> String> {
    match transform {
        "legal_form_strip" => Ok(legal_form_strip),
        "address_normalize" => Ok(address_normalize),
        other => Err(PyValueError::new_err(format!(
            "not a refdata transform: {other:?}"
        ))),
    }
}

/// One value through `legal_form_strip` or `address_normalize`.
#[pyfunction]
pub fn refdata_transform(value: &str, transform: &str) -> PyResult<String> {
    Ok(pick(transform)?(value))
}

/// A column through one refdata transform; `None` stays `None`.
#[pyfunction]
pub fn refdata_transform_batch(
    values: Vec<Option<String>>,
    transform: &str,
) -> PyResult<Vec<Option<String>>> {
    let f = pick(transform)?;
    Ok(values.into_iter().map(|v| v.map(|s| f(&s))).collect())
}
