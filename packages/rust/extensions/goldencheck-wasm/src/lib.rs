//! wasm-bindgen wrapper over `goldencheck-core` — the deep-profiling kernels
//! (Benford, composite-key & functional-dependency mining, near-duplicate value
//! clustering) — so the JS/TS port runs the SAME code as the Python
//! `goldencheck-native` wheel. One source of truth; the hand-written TS
//! re-implementations become a pure-TS fallback, and parity is proven by a
//! shared golden fixture. Mirrors the `autoconfig-wasm` shim.
//!
//! JSON in / JSON out (columnar inputs don't fit typed arrays cleanly). Columns
//! arrive as arrays of nullable strings; each is interned to `u64` ids exactly
//! as the native shim's `intern_column` does (null -> 0, first-seen non-null ->
//! 1, 2, 3, …). The FD / composite-key kernels are value-equality based, so the
//! output (column-pair indices, row indices) is independent of the specific
//! hash — identical to the pure-Python reference and the pure-TS port.

use goldencheck_core as gc;
use wasm_bindgen::prelude::*;

/// Intern a column of nullable strings to `u64` ids: null -> 0, else first-seen
/// order 1, 2, 3, … (mirrors `goldencheck-native`'s `intern_column`).
fn intern(col: &[Option<String>]) -> Vec<u64> {
    let mut map: std::collections::HashMap<&str, u64> = std::collections::HashMap::new();
    let mut next: u64 = 1;
    let mut ids = Vec::with_capacity(col.len());
    for v in col {
        match v {
            None => ids.push(0),
            Some(s) => {
                let id = *map.entry(s.as_str()).or_insert_with(|| {
                    let v = next;
                    next += 1;
                    v
                });
                ids.push(id);
            }
        }
    }
    ids
}

fn parse_columns(json: &str) -> Result<Vec<Vec<Option<String>>>, JsError> {
    serde_json::from_str(json).map_err(|e| JsError::new(&format!("bad columns json: {e}")))
}

fn intern_all(columns: &[Vec<Option<String>>]) -> Vec<Vec<u64>> {
    columns.iter().map(|c| intern(c)).collect()
}

fn refs(interned: &[Vec<u64>]) -> Vec<&[u64]> {
    interned.iter().map(|c| c.as_slice()).collect()
}

/// Discover strict single-column FDs `(det_idx, dep_idx)` among the columns.
/// Input: JSON array of columns (each an array of string|null). Output: JSON
/// `[[det, dep], …]`.
#[wasm_bindgen]
pub fn gc_discover_functional_dependencies(columns_json: &str) -> Result<String, JsError> {
    let columns = parse_columns(columns_json)?;
    let interned = intern_all(&columns);
    let out = gc::discover_functional_dependencies_slice(&refs(&interned));
    serde_json::to_string(&out).map_err(|e| JsError::new(&e.to_string()))
}

/// Discover approximate FDs `(det_idx, dep_idx, n_violations)` holding for a
/// fraction of rows in `[min_confidence, 1.0)`. Output: JSON `[[det, dep, nv], …]`.
#[wasm_bindgen]
pub fn gc_discover_approximate_fds(
    columns_json: &str,
    min_confidence: f64,
) -> Result<String, JsError> {
    let columns = parse_columns(columns_json)?;
    let interned = intern_all(&columns);
    let out = gc::discover_approximate_fds_slice(&refs(&interned), min_confidence);
    serde_json::to_string(&out).map_err(|e| JsError::new(&e.to_string()))
}

/// Whether `lhs -> rhs` holds. Inputs: two JSON columns (arrays of string|null).
/// Output: JSON `true` / `false`. Errors if the columns differ in length.
#[wasm_bindgen]
pub fn gc_functional_dependency_holds(lhs_json: &str, rhs_json: &str) -> Result<String, JsError> {
    let lhs: Vec<Option<String>> =
        serde_json::from_str(lhs_json).map_err(|e| JsError::new(&format!("bad lhs: {e}")))?;
    let rhs: Vec<Option<String>> =
        serde_json::from_str(rhs_json).map_err(|e| JsError::new(&format!("bad rhs: {e}")))?;
    if lhs.len() != rhs.len() {
        return Err(JsError::new(
            "functional_dependency_holds: lhs/rhs length mismatch",
        ));
    }
    let l = intern(&lhs);
    let r = intern(&rhs);
    let out = gc::functional_dependency_holds_slice(&l, &r);
    serde_json::to_string(&out).map_err(|e| JsError::new(&e.to_string()))
}

/// Row indices where `dep` deviates from its per-`det`-group mode. Inputs: two
/// JSON columns. Output: JSON `[row, …]`.
#[wasm_bindgen]
pub fn gc_fd_violation_rows(det_json: &str, dep_json: &str) -> Result<String, JsError> {
    let det: Vec<Option<String>> =
        serde_json::from_str(det_json).map_err(|e| JsError::new(&format!("bad det: {e}")))?;
    let dep: Vec<Option<String>> =
        serde_json::from_str(dep_json).map_err(|e| JsError::new(&format!("bad dep: {e}")))?;
    if det.len() != dep.len() {
        return Err(JsError::new("fd_violation_rows: det/dep length mismatch"));
    }
    let d = intern(&det);
    let p = intern(&dep);
    let out = gc::fd_violation_rows_slice(&d, &p);
    serde_json::to_string(&out).map_err(|e| JsError::new(&e.to_string()))
}

/// Search for minimal composite keys (subsets of columns that are jointly
/// unique). Inputs: JSON columns, `max_size`, and a JSON `[bool, …]` marking the
/// individually-unique columns (excluded from candidates). Output: JSON
/// `[[col_idx, …], …]`.
#[wasm_bindgen]
pub fn gc_composite_key_search(
    columns_json: &str,
    max_size: usize,
    single_unique_json: &str,
) -> Result<String, JsError> {
    let columns = parse_columns(columns_json)?;
    let single_unique: Vec<bool> = serde_json::from_str(single_unique_json)
        .map_err(|e| JsError::new(&format!("bad single_unique: {e}")))?;
    if columns.is_empty() {
        return Ok("[]".to_string());
    }
    let interned = intern_all(&columns);
    let n_rows = interned[0].len();
    let out = gc::composite_key_search_slice(&refs(&interned), n_rows, max_size, &single_unique);
    serde_json::to_string(&out).map_err(|e| JsError::new(&e.to_string()))
}

/// Benford leading-digit histogram: `out[i]` = count of finite, strictly-positive
/// values whose leading significant digit is `i+1`. Input: JSON array of numbers
/// (null / non-finite / non-positive are skipped, as the reference does).
/// Output: JSON `[c1, …, c9]`.
#[wasm_bindgen]
pub fn gc_benford_leading_digits(values_json: &str) -> Result<String, JsError> {
    let values: Vec<Option<f64>> =
        serde_json::from_str(values_json).map_err(|e| JsError::new(&format!("bad values: {e}")))?;
    let finite: Vec<f64> = values.into_iter().flatten().collect();
    let out = gc::benford_leading_digits_slice(&finite);
    serde_json::to_string(&out.to_vec()).map_err(|e| JsError::new(&e.to_string()))
}

/// Cluster the distinct `values` into groups of edit-distance-close strings
/// (inconsistent encodings of the same thing). Input: JSON array of strings +
/// `min_similarity`. Output: JSON `[[idx, …], …]` (clusters of size >= 2, each a
/// sorted list of indices into `values`).
#[wasm_bindgen]
pub fn gc_near_duplicate_clusters(
    values_json: &str,
    min_similarity: f64,
) -> Result<String, JsError> {
    let values: Vec<String> =
        serde_json::from_str(values_json).map_err(|e| JsError::new(&format!("bad values: {e}")))?;
    let out = gc::near_duplicate_clusters_slice(&values, min_similarity);
    serde_json::to_string(&out).map_err(|e| JsError::new(&e.to_string()))
}

// ── per-column check kernels (typed arrays in / out, column-batch shaped) ─────
//
// The five TS checks below (freshness, sequence detection, age validation,
// correlation, denial-constraint evidence) call ONE export per column (or
// column pair / predicate space), never one per value. Numbers cross as typed
// arrays, not JSON: no string round-trip on the hot path.

/// Freshness signals for one date/datetime column. `epoch_ms[i]` is the value
/// in epoch milliseconds, `NaN` for null / unparseable. `now_ms` is in the same
/// unit. Output: `[future_count, max_epoch_ms]`, or `[]` when the column has no
/// non-null value (the profiler's early return). Backs `date_freshness`.
#[wasm_bindgen]
pub fn gc_date_freshness(epoch_ms: &[f64], now_ms: f64) -> Vec<f64> {
    let vals: Vec<Option<i64>> = epoch_ms
        .iter()
        .map(|&v| if v.is_nan() { None } else { Some(v as i64) })
        .collect();
    match gc::date_freshness_slice(&vals, now_ms as i64) {
        Some(s) => vec![s.future_count as f64, s.max_epoch as f64],
        None => Vec::new(),
    }
}

/// Sequence-gap signals for one integer column. `values` are the column's
/// non-null integer values in row order. Output:
/// `[n_diffs, unit_diff_count, positive_diff_count, is_sorted, min, max,
/// present_size, gap_count, ...gap_sample]`, or `[]` when fewer than two values.
/// Backs `sequence_analysis`.
#[wasm_bindgen]
pub fn gc_sequence_analysis(values: &[f64]) -> Vec<f64> {
    let vals: Vec<i64> = values.iter().map(|&v| v as i64).collect();
    match gc::sequence_analysis_slice(&vals) {
        Some(s) => {
            let mut out = vec![
                s.n_diffs as f64,
                s.unit_diff_count as f64,
                s.positive_diff_count as f64,
                if s.is_sorted { 1.0 } else { 0.0 },
                s.min as f64,
                s.max as f64,
                s.present_size as f64,
                s.gap_count as f64,
            ];
            out.extend(s.gap_sample.iter().map(|&g| g as f64));
            out
        }
        None => Vec::new(),
    }
}

/// Age-vs-DOB mismatch scan for one (age, dob) column pair. `actual[i]` is the
/// age as f64, `dob_days[i]` the DOB in days since 1970-01-01, `valid[i]` is 1
/// when both are present (0 = skip the row). Output: `[mismatch_count,
/// ...first_5_row_indices]`. Backs `age_mismatch`.
#[wasm_bindgen]
pub fn gc_age_mismatch(
    actual: &[f64],
    dob_days: &[i32],
    valid: &[u8],
    ref_epoch_days: f64,
) -> Result<Vec<f64>, JsError> {
    if actual.len() != dob_days.len() || actual.len() != valid.len() {
        return Err(JsError::new("age_mismatch: column length mismatch"));
    }
    let a: Vec<Option<f64>> = actual
        .iter()
        .zip(valid)
        .map(|(&v, &ok)| if ok != 0 { Some(v) } else { None })
        .collect();
    let d: Vec<Option<i32>> = dob_days
        .iter()
        .zip(valid)
        .map(|(&v, &ok)| if ok != 0 { Some(v) } else { None })
        .collect();
    let s = gc::age_mismatch_slice(&a, &d, ref_epoch_days as i64)
        .map_err(|e| JsError::new(&e.to_string()))?;
    let mut out = vec![s.mismatch_count as f64];
    out.extend(s.sample_indices.iter().map(|&i| i as f64));
    Ok(out)
}

/// Pearson r of two equal-length, null-free numeric columns (scipy `pearsonr`
/// statistic, clamped to [-1, 1]). Backs `pearson_r`.
#[wasm_bindgen]
pub fn gc_pearson_r(x: &[f64], y: &[f64]) -> f64 {
    gc::pearson_r_slice(x, y)
}

/// Pearson chi-squared statistic of a row-major `nrows x ncols` contingency
/// table (Yates for 2x2, as scipy's `chi2_contingency`). Backs
/// `chi2_contingency_stat`.
#[wasm_bindgen]
pub fn gc_chi2_contingency_stat(values: &[f64], nrows: usize, ncols: usize) -> f64 {
    gc::chi2_contingency_stat(values, nrows, ncols)
}

/// Decoded denial-constraint inputs: columns, null flags, singles, crosses.
type DcArgs = (Vec<Vec<u64>>, Vec<Vec<bool>>, Vec<gc::Pred>, Vec<gc::Pred>);

/// Split the flat denial-constraint inputs into the kernel's shape. `cols` is
/// `n_cols * n_rows` rank ids (column-major blocks), `nulls` the matching 0/1
/// flags, `preds` five u32 per predicate `(kind, col_a, op, col_b, literal)`.
fn dc_args(
    cols: &[u32],
    nulls: &[u8],
    preds: &[u32],
    n_cols: usize,
    n_rows: usize,
) -> Result<DcArgs, JsError> {
    if !preds.len().is_multiple_of(5) || cols.len() != nulls.len() {
        return Err(JsError::new("dc evidence: malformed inputs"));
    }
    if n_cols * n_rows != cols.len() {
        return Err(JsError::new(
            "dc evidence: cols length is not n_cols * n_rows",
        ));
    }
    let c: Vec<Vec<u64>> = (0..n_cols)
        .map(|k| {
            cols[k * n_rows..(k + 1) * n_rows]
                .iter()
                .map(|&v| v as u64)
                .collect()
        })
        .collect();
    let nl: Vec<Vec<bool>> = (0..n_cols)
        .map(|k| {
            nulls[k * n_rows..(k + 1) * n_rows]
                .iter()
                .map(|&v| v != 0)
                .collect()
        })
        .collect();
    let mut singles = Vec::new();
    let mut crosses = Vec::new();
    for k in 0..preds.len() / 5 {
        let p = &preds[5 * k..5 * k + 5];
        let pred = gc::Pred {
            kind: p[0] as u8,
            col_a: p[1] as usize,
            op: p[2] as u8,
            col_b: p[3] as usize,
            literal: p[4] as u64,
        };
        if pred.col_a >= n_cols || (pred.kind != 0 && pred.col_b >= n_cols) {
            return Err(JsError::new("dc evidence: predicate column out of range"));
        }
        if pred.kind == 2 {
            crosses.push(pred);
        } else {
            singles.push(pred);
        }
    }
    Ok((c, nl, singles, crosses))
}

/// Flatten a sorted `(mask, count)` histogram to `[mask0, count0, mask1, …]`.
fn flat_hist(hist: Vec<(u64, u64)>) -> Vec<u64> {
    hist.into_iter().flat_map(|(m, c)| [m, c]).collect()
}

/// Denial-constraint Pass 1: `mask -> row-count` over rows `0..n` (`n <= n_rows`,
/// the encoded column length). Output
/// is a BigUint64Array `[mask, count, …]` sorted by mask. Backs `dc_row_evidence`.
#[wasm_bindgen]
pub fn gc_dc_row_evidence(
    cols: &[u32],
    nulls: &[u8],
    preds: &[u32],
    n_cols: usize,
    n_rows: usize,
    n: usize,
) -> Result<Vec<u64>, JsError> {
    let (c, nl, singles, _) = dc_args(cols, nulls, preds, n_cols, n_rows)?;
    if n > n_rows {
        return Err(JsError::new("dc evidence: n exceeds the column length"));
    }
    if singles.len() > 64 {
        return Err(JsError::new("dc evidence: more than 64 single predicates"));
    }
    let cr: Vec<&[u64]> = c.iter().map(|v| v.as_slice()).collect();
    let nr: Vec<&[bool]> = nl.iter().map(|v| v.as_slice()).collect();
    Ok(flat_hist(gc::dc_row_evidence(&singles, &cr, &nr, n)))
}

/// Denial-constraint Pass 2: `mask -> pair-count` over all ordered pairs of
/// `sample_idx`. Output as `gc_dc_row_evidence`. Backs `dc_pair_evidence`.
#[wasm_bindgen]
pub fn gc_dc_pair_evidence(
    cols: &[u32],
    nulls: &[u8],
    preds: &[u32],
    n_cols: usize,
    n_rows: usize,
    sample_idx: &[u32],
) -> Result<Vec<u64>, JsError> {
    let (c, nl, singles, crosses) = dc_args(cols, nulls, preds, n_cols, n_rows)?;
    if 2 * singles.len() + crosses.len() > 64 {
        return Err(JsError::new("dc evidence: pass-2 mask exceeds 64 bits"));
    }
    if sample_idx.iter().any(|&i| i as usize >= n_rows) {
        return Err(JsError::new("dc evidence: sample index out of range"));
    }
    let cr: Vec<&[u64]> = c.iter().map(|v| v.as_slice()).collect();
    let nr: Vec<&[bool]> = nl.iter().map(|v| v.as_slice()).collect();
    let idx: Vec<usize> = sample_idx.iter().map(|&i| i as usize).collect();
    Ok(flat_hist(gc::dc_pair_evidence(
        &singles, &crosses, &cr, &nr, &idx,
    )))
}
