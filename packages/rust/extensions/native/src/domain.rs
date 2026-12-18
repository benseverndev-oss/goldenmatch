//! Domain feature extraction: thin PyO3 shims over `score-core::domain`, the one
//! owner of the `__`-prefixed product / bibliographic columns
//! (`goldenmatch/core/domain.py` keeps the pure-Python fallback).
//!
//! Bulk boundary, so Arrow both ways: the text column in (Utf8 / LargeUtf8 /
//! Utf8View; null reads as `""`, Python's `str(v or "")` for a string column),
//! the derived columns out (LargeUtf8 like a Polars export, then Float64
//! `__extract_confidence__` for the product kinds). The GIL is released while
//! the kernel runs, and large columns are split across scoped threads (row
//! results are independent, so the output is the same at any split).
use arrow::array::{
    Array, ArrayData, Float64Array, LargeStringArray, StringArray, StringViewArray,
};
use arrow::datatypes::DataType;
use arrow::pyarrow::PyArrowType;
use goldenmatch_score_core::domain::{
    detect_product_subdomain, extract_domain_columns, DomainColumns, DomainKind,
};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// Rows per thread below which one thread does the whole column.
const PARALLEL_MIN_ROWS: usize = 8192;

fn texts_of(data: ArrayData) -> PyResult<Vec<String>> {
    fn collect<'a>(it: impl Iterator<Item = Option<&'a str>>) -> Vec<String> {
        it.map(|v| v.unwrap_or("").to_string()).collect()
    }
    Ok(match data.data_type() {
        DataType::Utf8 => collect(StringArray::from(data).iter()),
        DataType::LargeUtf8 => collect(LargeStringArray::from(data).iter()),
        DataType::Utf8View => collect(StringViewArray::from(data).iter()),
        DataType::Null => vec![String::new(); data.len()],
        other => {
            return Err(PyValueError::new_err(format!(
                "domain_extract_columns: expected a string column, got {other}"
            )))
        }
    })
}

fn extract_parallel(kind: DomainKind, texts: &[String]) -> DomainColumns {
    let threads = std::thread::available_parallelism().map_or(1, |n| n.get());
    if threads <= 1 || texts.len() < 2 * PARALLEL_MIN_ROWS {
        return extract_domain_columns(kind, texts);
    }
    let chunk = texts.len().div_ceil(threads).max(PARALLEL_MIN_ROWS);
    let parts: Vec<DomainColumns> = std::thread::scope(|s| {
        let handles: Vec<_> = texts
            .chunks(chunk)
            .map(|c| s.spawn(move || extract_domain_columns(kind, c)))
            .collect();
        handles
            .into_iter()
            .map(|h| h.join().expect("domain worker"))
            .collect()
    });
    let mut parts = parts.into_iter();
    let mut out = parts.next().expect("at least one chunk");
    for p in parts {
        for (col, more) in out.text.iter_mut().zip(p.text) {
            col.extend(more);
        }
        if let (Some(c), Some(more)) = (out.confidence.as_mut(), p.confidence) {
            c.extend(more);
        }
    }
    out
}

/// `(column names, Arrow arrays)` for one text column. `kind` is
/// `"electronics"`, `"software"` or `"bibliographic"`.
#[pyfunction]
pub fn domain_extract_columns(
    py: Python<'_>,
    kind: &str,
    texts: PyArrowType<ArrayData>,
) -> PyResult<(Vec<String>, Vec<PyArrowType<ArrayData>>)> {
    let kind = DomainKind::parse(kind)
        .ok_or_else(|| PyValueError::new_err(format!("unknown domain kind {kind:?}")))?;
    let texts = texts_of(texts.0)?;
    let cols = py.detach(|| extract_parallel(kind, &texts));
    let mut names: Vec<String> = kind.text_columns().iter().map(|s| s.to_string()).collect();
    let mut arrays: Vec<PyArrowType<ArrayData>> = cols
        .text
        .into_iter()
        .map(|c| PyArrowType(LargeStringArray::from(c).into_data()))
        .collect();
    if let Some(conf) = cols.confidence {
        names.push("__extract_confidence__".to_string());
        arrays.push(PyArrowType(Float64Array::from(conf).into_data()));
    }
    Ok((names, arrays))
}

/// `_detect_product_subdomain` over the sample the host read (the first
/// `min(200, height)` values, each `str(v or "")`).
#[pyfunction]
pub fn domain_detect_product_subdomain(sample: Vec<String>) -> &'static str {
    detect_product_subdomain(&sample)
}
