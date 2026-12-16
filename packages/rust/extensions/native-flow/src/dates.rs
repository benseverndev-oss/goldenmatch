//! Arrow + list shims over `goldenflow_core::dates`. The date family's parse is
//! the owned semantic; these hand it a whole column at once (Arrow bulk boundary
//! for the Polars engine, a plain list for the Polars-free columnar engine) and
//! return the packed `y * 10_000 + m * 100 + d` (null on a miss). The host only
//! does arithmetic on the result. The four string-output date transforms do not
//! need this: they already run as fused-chain kernels (`apply_chain_*`).
use crate::util::map_str_to_i64;
use arrow::array::ArrayData;
use arrow::pyarrow::PyArrowType;
use goldenflow_core::dates;
use pyo3::prelude::*;

/// Packed `parse_date` over an Arrow string array (Utf8 / LargeUtf8); null in,
/// null out; a parse miss is null.
#[pyfunction]
pub fn parse_date_arrow(
    py: Python,
    array: PyArrowType<ArrayData>,
) -> PyResult<PyArrowType<ArrayData>> {
    Ok(PyArrowType(map_str_to_i64(
        py,
        array.0,
        dates::parse_date_packed,
    )?))
}

/// Packed `parse_date` over a Python list (the Polars-free columnar engine);
/// `None` in, `None` out; a parse miss is `None`.
#[pyfunction]
pub fn parse_date_str_list(py: Python, values: Vec<Option<String>>) -> Vec<Option<i64>> {
    py.detach(|| {
        values
            .iter()
            .map(|v| v.as_deref().and_then(dates::parse_date_packed))
            .collect()
    })
}
