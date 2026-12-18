//! Fused Arrow-native golden-record kernel — cluster map + decision columns ->
//! per-(cluster, column) SOURCE-ROW INDICES + confidences, in ONE FFI call.
//!
//! The kernel returns INDICES, never values: for each output column and each
//! cluster it emits `winner_idx` (the global position, in the pre-sorted frame,
//! whose value survives; `-1` = null) and `field_conf` (the field confidence).
//! Python materializes the golden frame with one `.gather(winner_idx)` per column
//! on the original typed data — so the wide `multi_df` never exists and native
//! dtypes / byte-identical values come for free. Byte-parity target:
//! `core/golden.py::build_golden_records_batch` (the exact `merge_field` path).
//!
//! Contract (enforced by the Python caller `run_golden_fused_arrow`): rows are
//! pre-sorted by `(cluster_id, row_id)`, so members of a cluster are a CONTIGUOUS
//! `row_id`-ascending span. Every order-dependent tie-break resolves to "first
//! occurrence," which the ascending order makes match the reference.
//!
//! Design: `docs/superpowers/specs/2026-07-08-fused-golden-record-kernel-design.md`.

use arrow::array::{Array, ArrayData, Float64Array, Int64Array};
use arrow::datatypes::DataType;
use arrow::pyarrow::PyArrowType;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyList;

use crate::score::StrCol;

// Scalar strategy ids are `survivorship_core::Strategy`'s discriminants, shared
// with Python `_GOLDEN_STRATEGY_IDS`; the strategies themselves live there.
use goldenmatch_survivorship_core::decide::{self, ClusterField, DecideScratch, Strategy};

// Group strategy ids — shared with Python `_GROUP_STRATEGY_IDS`. A DISTINCT enum
// from the scalar `STRAT_*` above: group ranking (winner.py::group_winner) is not
// the scalar merge_field dispatch, and `anchor` is group-only.
const GROUP_MOST_COMPLETE: u8 = 0;
const GROUP_SOURCE_PRIORITY: u8 = 1;
const GROUP_MOST_RECENT: u8 = 2;
const GROUP_ANCHOR: u8 = 3;

// Predicate-IR opcodes (Stage 6) — shared with Python `golden_fused_predicate`.
// EQ/NE/IN/NOT_IN are comparison leaves (read a referenced column's resolved
// winner code); AND/OR pop `arity` operands; NOT pops 1; MISS pushes the miss
// state. Evaluation is THREE-VALUED (True/False/Miss) to match
// `conditions.eval_predicate`: a MISS propagates through NOT and is a False arm
// inside AND/OR and at the top level.
const OP_EQ: u8 = 0;
const OP_NE: u8 = 1;
const OP_IN: u8 = 2;
const OP_NOT_IN: u8 = 3;
const OP_AND: u8 = 4;
const OP_OR: u8 = 5;
const OP_NOT: u8 = 6;
const OP_MISS: u8 = 7;

// Tri-state predicate values.
const TRI_FALSE: u8 = 0;
const TRI_TRUE: u8 = 1;
const TRI_MISS: u8 = 2;

/// The non-null members of one cluster span as `(local_idx, code)`, in span
/// order. `code == -1` (the Python-side factorization null sentinel) is a null.
#[cfg(test)]
fn span_non_null(code: &[i64], off: usize, size: usize) -> Vec<(usize, i64)> {
    let mut v = Vec::with_capacity(size);
    fill_span_non_null(code, off, size, &mut v);
    v
}

/// [`span_non_null`] into a reused buffer (cleared first), so the per-cell loop
/// allocates nothing.
fn fill_span_non_null(code: &[i64], off: usize, size: usize, out: &mut Vec<(usize, i64)>) {
    out.clear();
    for l in 0..size {
        let c = code[off + l];
        if c != -1 {
            out.push((l, c));
        }
    }
}

/// The text row holding sorted position `pos`: `rows[pos]` when the text
/// columns arrive in their original (unsorted) order with a row map
/// (`golden_fused_v2`), else `pos` itself.
#[inline]
fn text_row(rows: Option<&[usize]>, pos: usize) -> usize {
    match rows {
        Some(r) => r[pos],
        None => pos,
    }
}

/// Char length of the member at `off + local` (`str(v)` was materialized on the
/// Python side, so this is Python `len(str(v))` = Unicode code points). A null
/// text cell should never reach here (callers pass only non-null members), but
/// map it to length 0 defensively.
fn char_len(text: &StrCol, rows: Option<&[usize]>, off: usize, local: usize) -> usize {
    text.get(text_row(rows, off + local))
        .map(|s| s.chars().count())
        .unwrap_or(0)
}

/// Value codes for one string column, derived from its text by byte equality
/// within each cluster span: `-1` for a null cell, else the sorted position of
/// the span's first member holding the same bytes. The strategies compare codes
/// only for equality inside one cluster (never order, never across clusters), so
/// this decides exactly what a column-wide factorization of the same strings
/// decides. Python sends an empty code column to ask for it (genuine string
/// columns without conditional rules, whose literals need a column-wide code
/// space), which drops its dictionary encode.
fn derive_span_codes(
    text: &StrCol,
    rows: Option<&[usize]>,
    spans: &[(usize, usize, i64)],
    n_rows: usize,
) -> Vec<i64> {
    // Above this size a hash map beats comparing against each distinct value.
    const LINEAR_MAX: usize = 16;
    let mut codes = vec![-1i64; n_rows];
    let mut seen: std::collections::HashMap<&str, i64> = std::collections::HashMap::new();
    for &(off, size, _) in spans {
        if size <= LINEAR_MAX {
            for l in 0..size {
                let p = off + l;
                let Some(v) = text.get(text_row(rows, p)) else {
                    continue;
                };
                let mut code = p as i64;
                // Only a value's first member carries its own position as code.
                for (q, &cq) in codes.iter().enumerate().take(p).skip(off) {
                    if cq == q as i64 && text.get(text_row(rows, q)) == Some(v) {
                        code = cq;
                        break;
                    }
                }
                codes[p] = code;
            }
        } else {
            seen.clear();
            for l in 0..size {
                let p = off + l;
                if let Some(v) = text.get(text_row(rows, p)) {
                    codes[p] = *seen.entry(v).or_insert(p as i64);
                }
            }
        }
    }
    codes
}

/// `v` cut to one cluster's span `[off, off+size)`, so the shared decision sees
/// cluster-local indices. Clamped rather than indexed: a per-member input shorter
/// than the frame reads as missing past its end, exactly as the core treats it.
fn span<T>(v: &[T], off: usize, size: usize) -> &[T] {
    &v[off.min(v.len())..(off + size).min(v.len())]
}

/// Worker threads for `golden_fused`'s column-parallel path: one per column up
/// to the machine's parallelism, or 1 (the calling thread, no spawn) below
/// `GOLDENMATCH_NATIVE_GOLDEN_PAR_MIN_CELLS` cells (rows x columns, default
/// 1_000_000; `0` = always parallel, a huge value = always sequential). Plain
/// scoped threads, not rayon: one top-level call, no global-pool latch (#688).
fn golden_parallelism(n_rows: usize, n_cols: usize) -> usize {
    let min_cells: usize = std::env::var("GOLDENMATCH_NATIVE_GOLDEN_PAR_MIN_CELLS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(1_000_000);
    if n_cols < 2 || n_rows.saturating_mul(n_cols) < min_cells {
        return 1;
    }
    std::thread::available_parallelism()
        .map_or(1, |n| n.get())
        .min(n_cols)
}

/// Inputs to one (cluster, column) decision, as full-length columns.
struct CellInputs<'a> {
    codes: &'a [i64],
    text: &'a StrCol,
    /// Sorted position -> text row (`None` = text is in sorted order).
    rows: Option<&'a [usize]>,
    /// Empty when quality weighting is off for the column.
    weights: &'a [f64],
    sources: &'a [i64],
    priority: &'a [i64],
    dates: &'a [i64],
    date_null: &'a [i64],
    /// This cluster's edges, already in local indices.
    edges: &'a [(usize, usize, f64)],
}

/// Decide one (cluster, column) cell under strategy id `strat` through
/// `survivorship-core`, the single owner of strategy semantics:
/// `(local winner, conf)`, `-1` for none. An unknown id (Python declines before
/// sending one) is a null. `scratch` is the caller's, reused across cells, so a
/// decision allocates nothing.
fn decide_cell(
    strat: u8,
    cell: &CellInputs<'_>,
    off: usize,
    size: usize,
    non_null: &[(usize, i64)],
    scratch: &mut DecideScratch,
) -> (i64, f64) {
    let Some(strategy) = Strategy::from_id(strat) else {
        return (-1, 0.0);
    };
    let field = ClusterField {
        codes: span(cell.codes, off, size),
        char_len: |l: usize| char_len(cell.text, cell.rows, off, l),
        weights: (!cell.weights.is_empty()).then(|| span(cell.weights, off, size)),
        sources: span(cell.sources, off, size),
        priority: cell.priority,
        dates: span(cell.dates, off, size),
        date_null: span(cell.date_null, off, size),
        edges: cell.edges,
    };
    decide::decide_non_null_with(strategy, &field, non_null, scratch)
}

/// One field_group's owned kernel data, pre-read from Arrow (before `py.detach`).
/// `col_indices` = output-column indices this group spans; `date`/`date_null` are
/// full-length (n_rows) for `most_recent` groups (empty otherwise);
/// `anchor_col_index` is the anchor column's output index for `anchor` groups
/// (`-1` otherwise).
struct GroupPrep {
    col_indices: Vec<usize>,
    strategy: u8,
    priority_codes: Vec<i64>,
    date: Vec<i64>,
    date_null: Vec<i64>,
    anchor_col_index: i64,
    allow_fill: bool,
}

/// `winner.py::group_winner` — correlated / lock-step survivorship for one group,
/// over one cluster's span `[off, off+size)`. Ranks the cluster's rows ONCE by the
/// group strategy, pins ONE winner row across every group column (or, under
/// `allow_fill`, per-column back-fill from the next-best-ranked row holding that
/// column), and returns `(per_column_global_index, group_confidence)`.
///
/// Returns a global winner index for EVERY group column (never `-1`): a
/// null-pinned column points at the winner row whose cell IS null, so the Python
/// `.gather()` yields null naturally (no sentinel needed — the group `n == 0`
/// empty case can't occur here, spans are size >= 1).
///
/// Confidence (`winner.py:74`): `base = (winner_populated + n_filled) / n_cols`,
/// `x0.7` on tie. Ranking / tie semantics per `_ranking` (`winner.py:21`):
/// - `most_complete`: populated-count DESC (stable); tie = >=2 rows share max.
/// - `source_priority`: priority-rank ASC (stable, absent source ranks last);
///   tie always False.
/// - `most_recent`: `(date_present, date)` DESC (stable); tie always False.
/// - `anchor`: `(anchor_present, populated)` DESC (stable); tie = >=2 rows share
///   the top composite. Degrades to most_complete when no row has the anchor.
///
/// **Stability is load-bearing** (as in the scalar strategies): Python's `sorted`
/// is stable and `reverse=True` preserves input order among equal keys, so the
/// first-occurring (lowest local index) tied row is `order[0]`. Rust `sort_by` is
/// stable; a DESC key comparison that returns `Equal` on ties preserves that.
fn resolve_group(
    prep: &GroupPrep,
    off: usize,
    size: usize,
    code_vals: &[Vec<i64>],
    source_vals: &[i64],
) -> (Vec<i64>, f64) {
    let cols = &prep.col_indices;
    let ncg = cols.len();
    let populated = |l: usize| {
        cols.iter()
            .filter(|&&c| code_vals[c][off + l] != -1)
            .count()
    };

    // Default = most_complete ranking (populated-count DESC, stable). The non-
    // most_complete strategies override `order`/`tie` below; GROUP_MOST_COMPLETE
    // (and any unknown code, which degrades to most_complete since Python
    // validates the strategy) keeps this default.
    let mut order: Vec<usize> = (0..size).collect();
    let counts: Vec<usize> = (0..size).map(populated).collect();
    order.sort_by(|&a, &b| counts[b].cmp(&counts[a]));
    let top_count = counts[order[0]];
    let mut tie = counts.iter().filter(|&&c| c == top_count).count() > 1;
    match prep.strategy {
        GROUP_SOURCE_PRIORITY => {
            // rank(l) = index of the row's source in the priority list, or
            // `len(priority)` when absent/null (winner.py:25-26). A null source
            // (`sc < 0`) never matches an absent-priority sentinel (`pc < 0`).
            //
            // KNOWN DIVERGENCE (out-of-contract, no clean fix): for a MALFORMED
            // priority list with DUPLICATE sources, this returns the FIRST index
            // of a match, matching the SCALAR reference `_source_priority`
            // (golden.py, walk-and-return-on-first-match). But the GROUP reference
            // `winner.py::_ranking` builds a dict `{s: i}` that keeps the LAST
            // index. So the two reference paths ALREADY disagree with each other
            // on duplicate priority lists; no single kernel behavior can byte-match
            // both. `GoldenGroupRule` doesn't forbid duplicates, but they're a user
            // error (a priority list is an ordered set). Flagged for a shared
            // priority-rank helper on the next source_priority touch.
            let rank = |l: usize| -> usize {
                let sc = source_vals[off + l];
                if sc >= 0 {
                    for (j, &pc) in prep.priority_codes.iter().enumerate() {
                        if pc >= 0 && pc == sc {
                            return j;
                        }
                    }
                }
                prep.priority_codes.len()
            };
            let ranks: Vec<usize> = (0..size).map(rank).collect();
            order = (0..size).collect();
            order.sort_by(|&a, &b| ranks[a].cmp(&ranks[b])); // ASC, stable
            tie = false; // winner.py: source_priority tie is always False
        }
        GROUP_MOST_RECENT => {
            // key = (present, date) DESC; absent-date rows share a constant date
            // component (0) so they compare EQUAL among themselves (winner.py:29
            // never compares None to None because the present flag differs first).
            let key = |l: usize| -> (i64, i64) {
                if prep.date_null[off + l] == 0 {
                    (1, prep.date[off + l])
                } else {
                    (0, 0)
                }
            };
            let keys: Vec<(i64, i64)> = (0..size).map(key).collect();
            order = (0..size).collect();
            order.sort_by(|&a, &b| keys[b].cmp(&keys[a])); // DESC, stable
            tie = false; // winner.py: most_recent tie is always False
        }
        GROUP_ANCHOR => {
            let ai = prep.anchor_col_index as usize;
            let key = |l: usize| -> (i64, usize) {
                let present = if code_vals[ai][off + l] != -1 { 1 } else { 0 };
                (present, counts[l])
            };
            let keys: Vec<(i64, usize)> = (0..size).map(key).collect();
            order = (0..size).collect();
            order.sort_by(|&a, &b| keys[b].cmp(&keys[a])); // DESC, stable
            let top = keys[order[0]];
            tie = keys.iter().filter(|&&k| k == top).count() > 1;
        }
        GROUP_MOST_COMPLETE => {} // keep the default most_complete ranking above
        _ => {}                   // unknown code -> degrade to most_complete
    }

    let best = order[0];
    let mut per_col_idx = Vec::with_capacity(ncg);
    let mut n_filled = 0usize;
    for &c in cols {
        if code_vals[c][off + best] != -1 || !prep.allow_fill {
            // Non-null winner cell, OR no back-fill: pin the winner row (a null
            // cell here gathers to null on the Python side).
            per_col_idx.push((off + best) as i64);
        } else {
            // allow_fill: winner cell is null -> the FIRST next-best-ranked row
            // holding a non-null value for this column (winner.py:66-72). If none
            // is found the value stays the winner's null (not counted as filled).
            let mut gi = (off + best) as i64;
            for &j in &order[1..] {
                if code_vals[c][off + j] != -1 {
                    gi = (off + j) as i64;
                    n_filled += 1;
                    break;
                }
            }
            per_col_idx.push(gi);
        }
    }

    let winner_populated = populated(best);
    let base = (winner_populated + n_filled) as f64 / ncg as f64;
    let conf = if tie { base * 0.7 } else { base };
    (per_col_idx, conf)
}

/// One RPN predicate instruction, extracted from a Python
/// `golden_fused_predicate.PredInstr`. `op` is an `OP_*` code; `col_index` is the
/// referenced output-column index (comparison ops); `codes` holds the literal
/// code(s) — one for EQ/NE, the list for IN/NOT_IN, resolved into the referenced
/// column's code space on the Python side (null literal -> -1, absent -> -2);
/// `arity` is the operand count popped by AND/OR (NOT always pops 1).
#[derive(FromPyObject)]
pub struct PredInstr {
    op: u8,
    col_index: i64,
    codes: Vec<i64>,
    arity: i64,
}

/// One conditional clause: a lowered `when:` predicate (RPN IR) + the scalar
/// strategy id to apply when it holds. Extracted from a Python
/// `_GoldenFusedClause`.
#[derive(FromPyObject)]
pub struct ConditionalClause {
    ir: Vec<PredInstr>,
    strategy: u8,
}

/// A conditional (list-form) field_rule for one output column: the ordered
/// non-default clauses + the when-less default strategy id. Extracted from a
/// Python `_GoldenFusedConditional`. The kernel evaluates each clause's IR (in
/// order) against the already-resolved winner codes and applies the first
/// holding clause's strategy, else `default_strategy` — mirroring
/// `conditions.select_conditional_strategy`.
#[derive(FromPyObject)]
pub struct ConditionalSpec {
    col_index: i64,
    clauses: Vec<ConditionalClause>,
    default_strategy: u8,
}

/// Evaluate a lowered predicate (RPN) against `resolved_code` (the resolved
/// winner code per output column for the CURRENT cluster). Returns a tri-state
/// (`TRI_*`). Byte-parity target: `conditions.eval_predicate`.
///
/// - EQ/NE/IN/NOT_IN compare the referenced column's resolved code to the literal
///   code(s); these never MISS (an unknown name lowers to an explicit `OP_MISS`
///   leaf on the Python side, and `==`/`in` don't raise on null/mismatched types).
/// - NOT propagates a MISS (`not miss == miss`); AND/OR treat a MISS operand as a
///   False arm (`all`/`any` over the popped operands, MISS counting False).
/// - The final stack value is the predicate's tri-state; the caller treats
///   anything but `TRI_TRUE` as "clause does not hold" (matching the top-level
///   `except _Miss: return False` + `bool(...)`).
fn eval_ir(ir: &[PredInstr], resolved_code: &[i64]) -> u8 {
    let mut stack: Vec<u8> = Vec::with_capacity(ir.len());
    for ins in ir {
        match ins.op {
            OP_EQ => {
                // `codes.first()` (not `codes[0]`) so a malformed EQ with no
                // literal degrades to MISS instead of panicking -- symmetric with
                // the col_index range-check; unreachable via the Python emitter,
                // which always emits exactly one code for EQ/NE.
                match ins.codes.first() {
                    Some(&lit) => {
                        let rc = resolved_code[ins.col_index as usize];
                        stack.push(if rc == lit { TRI_TRUE } else { TRI_FALSE });
                    }
                    None => stack.push(TRI_MISS),
                }
            }
            OP_NE => match ins.codes.first() {
                Some(&lit) => {
                    let rc = resolved_code[ins.col_index as usize];
                    stack.push(if rc != lit { TRI_TRUE } else { TRI_FALSE });
                }
                None => stack.push(TRI_MISS),
            },
            OP_IN => {
                let rc = resolved_code[ins.col_index as usize];
                stack.push(if ins.codes.contains(&rc) {
                    TRI_TRUE
                } else {
                    TRI_FALSE
                });
            }
            OP_NOT_IN => {
                let rc = resolved_code[ins.col_index as usize];
                stack.push(if ins.codes.contains(&rc) {
                    TRI_FALSE
                } else {
                    TRI_TRUE
                });
            }
            OP_MISS => stack.push(TRI_MISS),
            OP_NOT => {
                let x = stack.pop().unwrap_or(TRI_MISS);
                stack.push(match x {
                    TRI_TRUE => TRI_FALSE,
                    TRI_FALSE => TRI_TRUE,
                    _ => TRI_MISS, // not miss == miss (propagates)
                });
            }
            OP_AND => {
                let n = ins.arity.max(0) as usize;
                let mut all_true = true;
                for _ in 0..n {
                    // A MISS operand counts as a False arm (eval_predicate's
                    // per-arm `except _Miss: results.append(False)`).
                    if stack.pop().unwrap_or(TRI_MISS) != TRI_TRUE {
                        all_true = false;
                    }
                }
                stack.push(if all_true { TRI_TRUE } else { TRI_FALSE });
            }
            OP_OR => {
                let n = ins.arity.max(0) as usize;
                let mut any_true = false;
                for _ in 0..n {
                    if stack.pop().unwrap_or(TRI_MISS) == TRI_TRUE {
                        any_true = true;
                    }
                }
                stack.push(if any_true { TRI_TRUE } else { TRI_FALSE });
            }
            _ => stack.push(TRI_MISS),
        }
    }
    stack.pop().unwrap_or(TRI_MISS)
}

/// The strategy id for a conditional (list-form) field_rule, given the current
/// cluster's resolved winner codes: the first clause whose IR holds (`TRI_TRUE`),
/// else the when-less default. Mirrors `conditions.select_conditional_strategy`
/// (named after it). Kept a free fn (not inlined in the span loop) so the loop --
/// which already carries group resolution + scalar dispatch -- stays readable as
/// later stages (cluster_overrides) touch it.
fn select_conditional_strategy(cs: &ConditionalSpec, resolved_code: &[i64]) -> u8 {
    for clause in &cs.clauses {
        if eval_ir(&clause.ir, resolved_code) == TRI_TRUE {
            return clause.strategy;
        }
    }
    cs.default_strategy
}

/// Kernel result: `(winner_idx, field_conf, group_conf, cluster_ids_out)`.
/// `winner_idx[col][k]` is the GLOBAL pre-sorted-frame row index whose value
/// survives for column `col` in cluster `k` (`-1` = null); `field_conf[col][k]`
/// its confidence (a placeholder `0.0` for group-owned columns — the group's
/// single confidence lives in `group_conf[g][k]`, one entry per field_group). The
/// Python caller folds `group_conf` into the cluster mean ONCE per group (spec §8).
type GoldenFusedResult = (Vec<Vec<i64>>, Vec<Vec<f64>>, Vec<Vec<f64>>, Vec<i64>);

/// [`GoldenFusedResult`] as Arrow arrays (`golden_fused_v2`).
type GoldenFusedArrowResult = (
    Vec<PyArrowType<ArrayData>>,
    Vec<PyArrowType<ArrayData>>,
    Vec<PyArrowType<ArrayData>>,
    PyArrowType<ArrayData>,
);

/// Per-column strategy SIDE CHANNELS, extracted from a Python
/// `_GoldenFusedSideChannels` dataclass (attribute-named to match these fields).
/// Consolidating the side channels into ONE carrier keeps `golden_fused`'s
/// positional arity flat as later stages add channels: each new channel is ONE
/// struct field + ONE Python assignment, not a new positional arg threaded
/// through both the marshal site and this destructure.
///
/// Stage 2 fields:
/// - `source_code`: factorized `__source__` (Int64, len n_rows) — present only
///   when some column uses source_priority (else an empty array).
/// - `priority_codes[col]`: that column's source_priority list mapped into
///   source-code space (empty for non source_priority columns; absent sources
///   encoded `< 0`).
/// - `date_cols[col]` / `date_null_masks[col]`: Int64 arrays (len n_rows) for
///   most_recent columns (empty arrays otherwise); the mask is 1 = null-date,
///   0 = present.
///
/// Stage 3 field:
/// - `qweights[col]`: per-column Float64 quality weights (len n_rows), aligned
///   to the sorted frame — present (all columns, even all-`1.0`) ONLY when the
///   caller passed a non-None `quality_scores`; an EMPTY array signals the
///   unweighted branch (byte-identical to Stages 0-2). Mirrors `merge_field`'s
///   `quality_weights`: only most_complete/majority_vote/first_non_null/
///   longest_value consult it; source_priority/most_recent/unanimous ignore it.
///
/// Stage 4 field:
/// - `pair_edges`: confidence_majority pair-score edges, flattened GLOBALLY to
///   `(cluster_id, a_local, b_local, score)` tuples. Positions are LOCAL to the
///   cluster's sorted span; the kernel buckets them by `cluster_id` (so Python
///   never predicts span order) and preserves per-cluster INSERTION ORDER, which
///   is the incoming `pair_scores.items()` order — load-bearing for the
///   representative index (spec 6.4). Empty when no confidence_majority column is
///   present. Edges are shared across all confidence_majority columns of a cluster
///   (pair scores are per-cluster, not per-column).
///
/// Stage 5 field:
/// - `group_specs`: one `GroupSpec` per `rules.field_groups`. A group resolves as
///   a UNIT (winner.py::group_winner): the kernel ranks the cluster's rows once,
///   pins one winner row across all the group's columns (or per-column back-fill
///   under `allow_fill`), and emits ONE confidence folded into the cluster mean.
///   Empty when no field_groups are configured.
///
/// Future stages append fields here (predicate IR, cluster-override codes) — same
/// one-field-per-stage rule.
#[derive(FromPyObject)]
pub struct GoldenFusedSideChannels {
    source_code: PyArrowType<ArrayData>,
    priority_codes: Vec<Vec<i64>>,
    date_cols: Vec<PyArrowType<ArrayData>>,
    date_null_masks: Vec<PyArrowType<ArrayData>>,
    qweights: Vec<PyArrowType<ArrayData>>,
    pair_edges: Vec<(i64, i64, i64, f64)>,
    group_specs: Vec<GroupSpec>,
    // Stage 6/7: the CONTROL-flow resolution plan (scalar resolution order +
    // conditional specs + cluster overrides) -- separated from the value channels
    // above so the two concerns don't intermix as later stages touch the carrier.
    resolution_plan: ResolutionPlan,
}

/// The kernel's RESOLUTION PLAN, extracted from a Python
/// `_GoldenFusedResolutionPlan`. Control-flow, not columnar data: it decides
/// which strategy each scalar column resolves under, and in what order.
/// - `col_order` (Stage 6): scalar-column resolution order (non-group
///   output-column indices, in the topological `build_resolution_order` order).
///   Covers EVERY non-group column exactly once; conditional columns among them
///   resolve via `conditionals` (IR eval -> strategy), the rest via
///   `strategy_ids`. Empty `conditionals` => no conditional columns (Stages 0-5
///   behavior, unaffected by `col_order` since scalar columns are independent
///   then).
/// - `conditionals` (Stage 6): the conditional (list-form field_rule) specs.
/// - `overrides` (Stage 7): per-(cluster, col) strategy overrides, flattened to
///   `(cluster_id, col_index, strategy_code)`. Bucketed by cluster id (like
///   `pair_edges`); when resolving a scalar column for that cluster, the override
///   strategy is dispatched instead of the column's static `strategy_ids` entry
///   (a column without an override for a cluster keeps its base strategy). Empty
///   unless the Python caller determined overrides apply (cluster_overrides set
///   AND survivorship inactive) -- so it is inert for every Stage 0-6 config.
#[derive(FromPyObject)]
pub struct ResolutionPlan {
    col_order: Vec<i64>,
    conditionals: Vec<ConditionalSpec>,
    overrides: Vec<(i64, i64, u8)>,
}

/// One field_group's kernel spec, extracted from a Python `_GoldenFusedGroupSpec`
/// dataclass. `col_indices` are output-column indices; `strategy` is a `GROUP_*`
/// code; `priority_codes` maps the group's source_priority list into source-code
/// space (source_priority); `date_col`/`date_null_mask` are len-n_rows Int64 for
/// most_recent (empty otherwise); `anchor_col_index` is the anchor column's output
/// index for anchor (`-1` otherwise); `allow_fill` toggles per-column back-fill.
#[derive(FromPyObject)]
pub struct GroupSpec {
    col_indices: Vec<i64>,
    strategy: u8,
    priority_codes: Vec<i64>,
    date_col: PyArrowType<ArrayData>,
    date_null_mask: PyArrowType<ArrayData>,
    anchor_col_index: i64,
    allow_fill: bool,
}

#[pyfunction]
#[pyo3(signature = (
    row_ids, cluster_ids, n_output_cols, strategy_ids, text_cols, code_cols, side,
))]
// 8/7 with `py`: the six core args + the single `side` carrier. Folding the
// side channels into `side` is exactly what keeps this from ballooning as later
// stages add channels; the remaining args are the irreducible per-column core.
#[allow(clippy::too_many_arguments)]
pub fn golden_fused(
    py: Python<'_>,
    row_ids: PyArrowType<ArrayData>,
    cluster_ids: PyArrowType<ArrayData>,
    n_output_cols: usize,
    strategy_ids: Vec<u8>,
    text_cols: Vec<PyArrowType<ArrayData>>,
    code_cols: Vec<PyArrowType<ArrayData>>,
    side: GoldenFusedSideChannels,
) -> PyResult<GoldenFusedResult> {
    golden_fused_core(
        py,
        row_ids,
        cluster_ids,
        n_output_cols,
        strategy_ids,
        text_cols,
        code_cols,
        None,
        side,
    )
}

/// `golden_fused` with a leaner boundary, for the Python wrapper's hot path:
///
/// - `text_rows` (Int64, one per sorted row) maps each sorted position to its
///   row in `text_cols`, so the text columns arrive in the frame's ORIGINAL
///   order and Python never gathers the strings into cluster order.
/// - An EMPTY `code_cols[c]` asks the kernel to derive that column's codes from
///   its text ([`derive_span_codes`]), dropping Python's dictionary encode.
/// - Results come back as Arrow arrays (`winner_idx` / `field_conf` /
///   `group_conf` one array per column or group, then the cluster ids), not
///   nested Python lists, so the caller reads them zero-copy.
///
/// Same decisions as `golden_fused` on the same rows: the winner indices are
/// still sorted positions, and every strategy still runs through
/// `survivorship-core`.
#[pyfunction]
#[pyo3(signature = (
    row_ids, cluster_ids, n_output_cols, strategy_ids, text_cols, code_cols, text_rows, side,
))]
#[allow(clippy::too_many_arguments)]
pub fn golden_fused_v2(
    py: Python<'_>,
    row_ids: PyArrowType<ArrayData>,
    cluster_ids: PyArrowType<ArrayData>,
    n_output_cols: usize,
    strategy_ids: Vec<u8>,
    text_cols: Vec<PyArrowType<ArrayData>>,
    code_cols: Vec<PyArrowType<ArrayData>>,
    text_rows: PyArrowType<ArrayData>,
    side: GoldenFusedSideChannels,
) -> PyResult<GoldenFusedArrowResult> {
    let (winner_idx, field_conf, group_conf, cluster_out) = golden_fused_core(
        py,
        row_ids,
        cluster_ids,
        n_output_cols,
        strategy_ids,
        text_cols,
        code_cols,
        Some(text_rows.0),
        side,
    )?;
    let i64s = |v: Vec<i64>| PyArrowType(Int64Array::from(v).into_data());
    let f64s = |v: Vec<f64>| PyArrowType(Float64Array::from(v).into_data());
    Ok((
        winner_idx.into_iter().map(i64s).collect(),
        field_conf.into_iter().map(f64s).collect(),
        group_conf.into_iter().map(f64s).collect(),
        i64s(cluster_out),
    ))
}

/// The shared body of `golden_fused` / `golden_fused_v2`. `text_rows = None`
/// means the text columns are already in sorted order.
#[allow(clippy::too_many_arguments)]
fn golden_fused_core(
    py: Python<'_>,
    row_ids: PyArrowType<ArrayData>,
    cluster_ids: PyArrowType<ArrayData>,
    n_output_cols: usize,
    strategy_ids: Vec<u8>,
    text_cols: Vec<PyArrowType<ArrayData>>,
    code_cols: Vec<PyArrowType<ArrayData>>,
    text_rows: Option<ArrayData>,
    side: GoldenFusedSideChannels,
) -> PyResult<GoldenFusedResult> {
    let GoldenFusedSideChannels {
        source_code,
        priority_codes,
        date_cols,
        date_null_masks,
        qweights,
        pair_edges,
        group_specs,
        resolution_plan,
    } = side;
    let ResolutionPlan {
        col_order,
        conditionals,
        overrides,
    } = resolution_plan;
    // `row_ids` is validated (int64, right length) to enforce the caller's
    // (cluster_id, row_id) pre-sort contract, but Stage 0 does NOT read its
    // values: spans are formed from `cluster_ids` alone, and winner indices are
    // GLOBAL positions in the pre-sorted frame. Stage 8 (provenance) reads it to
    // map winner index -> source __row_id__.
    let row_data = row_ids.0;
    if row_data.data_type() != &DataType::Int64 {
        return Err(PyValueError::new_err(format!(
            "golden_fused: row_ids must be int64, got {:?}",
            row_data.data_type()
        )));
    }
    let n_rows = Int64Array::from(row_data).len();

    let cl_data = cluster_ids.0;
    if cl_data.data_type() != &DataType::Int64 {
        return Err(PyValueError::new_err(format!(
            "golden_fused: cluster_ids must be int64, got {:?}",
            cl_data.data_type()
        )));
    }
    let cluster_ids = Int64Array::from(cl_data);
    if cluster_ids.len() != n_rows {
        return Err(PyValueError::new_err(format!(
            "golden_fused: cluster_ids length {} != row count {n_rows}",
            cluster_ids.len()
        )));
    }
    if strategy_ids.len() != n_output_cols {
        return Err(PyValueError::new_err(format!(
            "golden_fused: strategy_ids length {} != n_output_cols {n_output_cols}",
            strategy_ids.len()
        )));
    }
    if text_cols.len() != n_output_cols {
        return Err(PyValueError::new_err(format!(
            "golden_fused: text_cols length {} != n_output_cols {n_output_cols}",
            text_cols.len()
        )));
    }
    let text: Vec<StrCol> = text_cols
        .into_iter()
        .map(|p| StrCol::from_data(p.0))
        .collect::<PyResult<_>>()?;
    // Sorted position -> text row. Without a map the text is in sorted order and
    // must be exactly n_rows long; with one, every mapped row must exist in
    // every text column.
    let rows: Option<Vec<usize>> = match text_rows {
        None => None,
        Some(d) => {
            if d.data_type() != &DataType::Int64 {
                return Err(PyValueError::new_err(format!(
                    "golden_fused: text_rows must be int64, got {:?}",
                    d.data_type()
                )));
            }
            let arr = Int64Array::from(d);
            if arr.len() != n_rows || arr.null_count() != 0 {
                return Err(PyValueError::new_err(format!(
                    "golden_fused: text_rows must be {n_rows} non-null row indices"
                )));
            }
            let mut v = Vec::with_capacity(n_rows);
            for &r in arr.values().iter() {
                if r < 0 {
                    return Err(PyValueError::new_err(
                        "golden_fused: text_rows holds a negative row index",
                    ));
                }
                v.push(r as usize);
            }
            Some(v)
        }
    };
    let text_rows_needed = rows
        .as_ref()
        .map_or(n_rows, |r| r.iter().max().map_or(0, |&m| m + 1));
    for (c, col) in text.iter().enumerate() {
        let ok = match rows {
            None => col.len() == n_rows,
            Some(_) => col.len() >= text_rows_needed,
        };
        if !ok {
            return Err(PyValueError::new_err(format!(
                "golden_fused: text col {c} length {} does not cover the {n_rows} sorted rows",
                col.len()
            )));
        }
    }
    // code_cols carries the per-column value-factorization (`_factorize_codes`):
    // one int64 code per row, `-1` = null. It is REQUIRED (one per output col) --
    // the universal short-circuit + majority/unanimous run on raw-value equality
    // (codes), never text. Copy each column's values into an owned `Vec<i64>` to
    // move into the detached closure (as with `cluster_vals`).
    if code_cols.len() != n_output_cols {
        return Err(PyValueError::new_err(format!(
            "golden_fused: code_cols length {} != n_output_cols {n_output_cols}",
            code_cols.len()
        )));
    }
    // An EMPTY code column (only with n_rows > 0) is derived from its text inside
    // the kernel (`derive_span_codes`), once the cluster spans are known.
    let mut code_vals: Vec<Vec<i64>> = Vec::with_capacity(n_output_cols);
    let mut derive_codes: Vec<bool> = vec![false; n_output_cols];
    for (c, p) in code_cols.into_iter().enumerate() {
        let d = p.0;
        if d.data_type() != &DataType::Int64 {
            return Err(PyValueError::new_err(format!(
                "golden_fused: code col {c} must be int64, got {:?}",
                d.data_type()
            )));
        }
        let arr = Int64Array::from(d);
        if arr.is_empty() && n_rows > 0 {
            derive_codes[c] = true;
            code_vals.push(Vec::new());
            continue;
        }
        if arr.len() != n_rows {
            return Err(PyValueError::new_err(format!(
                "golden_fused: code col {c} length {} != row count {n_rows}",
                arr.len()
            )));
        }
        code_vals.push(arr.values().to_vec());
    }

    // ── Stage 2 keys: source_priority + most_recent ─────────────────────────
    let any_source_priority = strategy_ids.contains(&(Strategy::SourcePriority as u8));

    // Read an Int64 arrow array into an owned Vec. A length-0 array yields an
    // empty Vec (the "column doesn't use this key" placeholder).
    fn read_i64(d: ArrayData, what: &str) -> PyResult<Vec<i64>> {
        if d.data_type() != &DataType::Int64 {
            return Err(PyValueError::new_err(format!(
                "golden_fused: {what} must be int64, got {:?}",
                d.data_type()
            )));
        }
        Ok(Int64Array::from(d).values().to_vec())
    }

    // Per-column side-channel Vecs are ALWAYS n_output_cols long (Python fills a
    // placeholder for columns that don't use a channel) -- validate all three
    // unconditionally so the per-column indexing below can't panic.
    for (name, len) in [
        ("priority_codes", priority_codes.len()),
        ("date_cols", date_cols.len()),
        ("date_null_masks", date_null_masks.len()),
        ("qweights", qweights.len()),
    ] {
        if len != n_output_cols {
            return Err(PyValueError::new_err(format!(
                "golden_fused: {name} length {len} != n_output_cols {n_output_cols}"
            )));
        }
    }

    // ── Stage 5: pre-read each field_group's spec into an owned GroupPrep
    // (Arrow reads must precede py.detach). Validate col indices in range, the
    // most_recent date arrays (len n_rows), and the anchor column index.
    let mut group_preps: Vec<GroupPrep> = Vec::with_capacity(group_specs.len());
    for (g, gs) in group_specs.into_iter().enumerate() {
        let col_indices: Vec<usize> = gs.col_indices.iter().map(|&c| c as usize).collect();
        for &c in &col_indices {
            if c >= n_output_cols {
                return Err(PyValueError::new_err(format!(
                    "golden_fused: group {g} col index {c} >= n_output_cols {n_output_cols}"
                )));
            }
        }
        let date = read_i64(gs.date_col.0, "group date col")?;
        let date_null = read_i64(gs.date_null_mask.0, "group date null mask")?;
        if gs.strategy == GROUP_MOST_RECENT && (date.len() != n_rows || date_null.len() != n_rows) {
            return Err(PyValueError::new_err(format!(
                "golden_fused: group {g} most_recent date arrays must be length {n_rows}"
            )));
        }
        if gs.strategy == GROUP_ANCHOR
            && (gs.anchor_col_index < 0 || gs.anchor_col_index as usize >= n_output_cols)
        {
            return Err(PyValueError::new_err(format!(
                "golden_fused: group {g} anchor col index {} out of range",
                gs.anchor_col_index
            )));
        }
        group_preps.push(GroupPrep {
            col_indices,
            strategy: gs.strategy,
            priority_codes: gs.priority_codes,
            date,
            date_null,
            anchor_col_index: gs.anchor_col_index,
            allow_fill: gs.allow_fill,
        });
    }
    let any_group_source = group_preps
        .iter()
        .any(|p| p.strategy == GROUP_SOURCE_PRIORITY);

    // source_code is a single shared column: required (len n_rows) when a scalar
    // source_priority column OR a source_priority GROUP exists (else an empty
    // placeholder array).
    let source_vals = read_i64(source_code.0, "source_code")?;
    if (any_source_priority || any_group_source) && source_vals.len() != n_rows {
        return Err(PyValueError::new_err(format!(
            "golden_fused: source_code length {} != row count {n_rows}",
            source_vals.len()
        )));
    }

    let mut date_vals: Vec<Vec<i64>> = Vec::with_capacity(n_output_cols);
    for (c, p) in date_cols.into_iter().enumerate() {
        let v = read_i64(p.0, "date col")?;
        if strategy_ids[c] == Strategy::MostRecent as u8 && v.len() != n_rows {
            return Err(PyValueError::new_err(format!(
                "golden_fused: date col {c} length {} != row count {n_rows}",
                v.len()
            )));
        }
        date_vals.push(v);
    }
    let mut date_null_vals: Vec<Vec<i64>> = Vec::with_capacity(n_output_cols);
    for (c, p) in date_null_masks.into_iter().enumerate() {
        let v = read_i64(p.0, "date null mask")?;
        if strategy_ids[c] == Strategy::MostRecent as u8 && v.len() != n_rows {
            return Err(PyValueError::new_err(format!(
                "golden_fused: date null mask {c} length {} != row count {n_rows}",
                v.len()
            )));
        }
        date_null_vals.push(v);
    }

    // qweights: per-column Float64 (len n_rows) when quality_scores was passed,
    // else an EMPTY array = "unweighted this column". An empty inner Vec below
    // maps to `weights: None` at the dispatch site, so quality_scores=None stays
    // byte-identical to the unweighted Stages 0-2.
    let mut qweight_vals: Vec<Vec<f64>> = Vec::with_capacity(n_output_cols);
    for (c, p) in qweights.into_iter().enumerate() {
        let d = p.0;
        if d.data_type() != &DataType::Float64 {
            return Err(PyValueError::new_err(format!(
                "golden_fused: qweight col {c} must be float64, got {:?}",
                d.data_type()
            )));
        }
        let v = Float64Array::from(d).values().to_vec();
        if !v.is_empty() && v.len() != n_rows {
            return Err(PyValueError::new_err(format!(
                "golden_fused: qweight col {c} length {} != row count {n_rows}",
                v.len()
            )));
        }
        qweight_vals.push(v);
    }

    // ── Stage 6: conditional (list-form) field_rules + scalar resolution order.
    // `cond_index[col]` = the index of this column's `ConditionalSpec` (resolved
    // via IR eval, not the static `strategy_ids[col]`) or None. `col_order` is
    // the resolution order over non-group scalar columns; validate every index +
    // (defensively) each predicate's referenced column index. The kernel resolves
    // scalar columns in `col_order`, so a conditional's referenced columns (which
    // Python topologically sorts before it) are already resolved.
    let mut cond_index: Vec<Option<usize>> = vec![None; n_output_cols];
    for (ci, cs) in conditionals.iter().enumerate() {
        if cs.col_index < 0 || cs.col_index as usize >= n_output_cols {
            return Err(PyValueError::new_err(format!(
                "golden_fused: conditional col index {} out of range",
                cs.col_index
            )));
        }
        for clause in &cs.clauses {
            for ins in &clause.ir {
                // Comparison ops carry a referenced column index that the IR
                // reads from `resolved_code`; validate it up front so eval can't
                // panic on an out-of-range index.
                if matches!(ins.op, OP_EQ | OP_NE | OP_IN | OP_NOT_IN)
                    && (ins.col_index < 0 || ins.col_index as usize >= n_output_cols)
                {
                    return Err(PyValueError::new_err(format!(
                        "golden_fused: predicate col index {} out of range",
                        ins.col_index
                    )));
                }
            }
        }
        cond_index[cs.col_index as usize] = Some(ci);
    }
    for &c in &col_order {
        if c < 0 || c as usize >= n_output_cols {
            return Err(PyValueError::new_err(format!(
                "golden_fused: col_order index {c} out of range"
            )));
        }
    }
    // Stage 7: validate every override's target column index up front so the
    // per-cluster lookup below can index `override_strat` without a bounds check.
    for &(_, col, _) in &overrides {
        if col < 0 || col as usize >= n_output_cols {
            return Err(PyValueError::new_err(format!(
                "golden_fused: override col index {col} out of range"
            )));
        }
    }

    let cluster_vals: Vec<i64> = cluster_ids.values().to_vec();

    Ok(py.detach(|| {
        // Group pre-sorted rows into contiguous per-cluster spans.
        let mut spans: Vec<(usize, usize, i64)> = Vec::new(); // (offset, size, cluster_id)
        let mut i = 0usize;
        while i < n_rows {
            let cid = cluster_vals[i];
            let start = i;
            while i < n_rows && cluster_vals[i] == cid {
                i += 1;
            }
            spans.push((start, i - start, cid));
        }
        let rows = rows.as_deref();

        let n_clusters = spans.len();
        let mut winner_idx: Vec<Vec<i64>> = (0..n_output_cols)
            .map(|_| Vec::with_capacity(n_clusters))
            .collect();
        let mut field_conf: Vec<Vec<f64>> = (0..n_output_cols)
            .map(|_| Vec::with_capacity(n_clusters))
            .collect();
        // One confidence per field_group per cluster (folded into the mean ONCE
        // by the Python caller; spec §8).
        let n_groups = group_preps.len();
        let mut group_conf: Vec<Vec<f64>> = (0..n_groups)
            .map(|_| Vec::with_capacity(n_clusters))
            .collect();
        let cluster_out: Vec<i64> = spans.iter().map(|&(_, _, c)| c).collect();

        // Bucket confidence_majority edges by cluster id, preserving per-cluster
        // insertion order (== pair_scores.items() order). Positions stay LOCAL.
        // Empty when no confidence_majority column exists.
        let mut edges_by_cluster: std::collections::HashMap<i64, Vec<(usize, usize, f64)>> =
            std::collections::HashMap::new();
        for (cid, a, b, s) in pair_edges {
            edges_by_cluster
                .entry(cid)
                .or_default()
                .push((a as usize, b as usize, s));
        }
        let no_edges: Vec<(usize, usize, f64)> = Vec::new();

        // ── Column-parallel fast path. With no field_groups, no conditional
        // rules and no cluster overrides, every column's decision reads only that
        // column's inputs (plus the shared read-only side channels), so the
        // columns are independent: resolve each over all spans on its own, in
        // parallel above a size threshold. Same `decide_cell` per (cluster,
        // column) as the per-span loop below, so the output is identical; only
        // the iteration order (column-major) changes.
        let mut sorted_order: Vec<i64> = col_order.clone();
        sorted_order.sort_unstable();
        let col_order_is_all = sorted_order.iter().copied().eq(0..n_output_cols as i64);
        if conditionals.is_empty()
            && group_preps.is_empty()
            && overrides.is_empty()
            && col_order_is_all
        {
            let resolve_column = |col: usize| -> (Vec<i64>, Vec<f64>) {
                let derived: Vec<i64>;
                let codes: &[i64] = if derive_codes[col] {
                    derived = derive_span_codes(&text[col], rows, &spans, n_rows);
                    &derived
                } else {
                    &code_vals[col]
                };
                let strat = strategy_ids[col];
                let mut winners = Vec::with_capacity(n_clusters);
                let mut confs = Vec::with_capacity(n_clusters);
                // One set of scratch buffers per column, not an allocation per cell.
                let mut non_null: Vec<(usize, i64)> = Vec::new();
                let mut scratch = DecideScratch::new();
                for &(off, size, cid) in &spans {
                    fill_span_non_null(codes, off, size, &mut non_null);
                    let cell = CellInputs {
                        codes,
                        text: &text[col],
                        rows,
                        weights: &qweight_vals[col],
                        sources: &source_vals,
                        priority: &priority_codes[col],
                        dates: &date_vals[col],
                        date_null: &date_null_vals[col],
                        edges: edges_by_cluster.get(&cid).unwrap_or(&no_edges),
                    };
                    let (li, conf) = decide_cell(strat, &cell, off, size, &non_null, &mut scratch);
                    winners.push(if li < 0 { -1 } else { off as i64 + li });
                    confs.push(conf);
                }
                (winners, confs)
            };
            let threads = golden_parallelism(n_rows, n_output_cols);
            let per_col: Vec<(Vec<i64>, Vec<f64>)> = if threads > 1 {
                let resolve_column = &resolve_column;
                let mut slots: Vec<Option<(Vec<i64>, Vec<f64>)>> =
                    (0..n_output_cols).map(|_| None).collect();
                std::thread::scope(|s| {
                    let handles: Vec<_> = (0..threads)
                        .map(|t| {
                            s.spawn(move || {
                                (t..n_output_cols)
                                    .step_by(threads)
                                    .map(|c| (c, resolve_column(c)))
                                    .collect::<Vec<_>>()
                            })
                        })
                        .collect();
                    for h in handles {
                        for (c, r) in h.join().expect("golden_fused column worker panicked") {
                            slots[c] = Some(r);
                        }
                    }
                });
                slots
                    .into_iter()
                    .map(|r| r.expect("every column resolved"))
                    .collect()
            } else {
                (0..n_output_cols).map(resolve_column).collect()
            };
            let (winners, confs): (Vec<Vec<i64>>, Vec<Vec<f64>>) = per_col.into_iter().unzip();
            return (winners, confs, group_conf, cluster_out);
        }

        let mut code_vals = code_vals;
        for (c, derive) in derive_codes.iter().enumerate() {
            if *derive {
                code_vals[c] = derive_span_codes(&text[c], rows, &spans, n_rows);
            }
        }

        // Stage 7: bucket per-(cluster, col) strategy overrides by cluster id.
        // Each cluster gets a `col_index -> strategy` map; a scalar column with an
        // entry dispatches that strategy instead of `strategy_ids[col]`. Empty for
        // every Stage 0-6 config (the Python caller only fills it when overrides
        // apply). Col indices were range-checked before `py.detach`.
        let mut overrides_by_cluster: std::collections::HashMap<i64, Vec<(usize, u8)>> =
            std::collections::HashMap::new();
        for (cid, col, strat) in overrides {
            overrides_by_cluster
                .entry(cid)
                .or_default()
                .push((col as usize, strat));
        }

        // A resolved-code sentinel meaning "not yet resolved this cluster". No
        // referenced column can carry it once resolution order is honored (every
        // present column resolves before a conditional referencing it); it's a
        // defensive marker distinct from the null (-1) / absent (-2) literal
        // codes.
        const RC_UNRESOLVED: i64 = i64::MIN;

        // Stage 7: ONE reusable per-cluster override buffer, allocated outside the
        // span loop and ONLY when overrides exist. The dominant Stage 0-6 path
        // (`have_overrides == false`) leaves it empty and never touches it, so
        // there is zero per-cluster allocation there (this kernel's whole thesis
        // is allocator behavior). When overrides DO apply it is `.fill(None)`-reset
        // per span and repopulated for that cluster.
        let have_overrides = !overrides_by_cluster.is_empty();
        let mut override_strat: Vec<Option<u8>> = if have_overrides {
            vec![None; n_output_cols]
        } else {
            Vec::new()
        };

        // Decision scratch reused across every (cluster, column) cell below.
        let mut non_null: Vec<(usize, i64)> = Vec::new();
        let mut scratch = DecideScratch::new();
        for &(off, size, cid) in &spans {
            // Per-column resolved winner CODE for THIS cluster (for conditional IR
            // eval). Set as each column resolves; conditionals read only
            // already-resolved columns (groups + non-conditional scalars first).
            let mut resolved_code = vec![RC_UNRESOLVED; n_output_cols];

            let edges = edges_by_cluster.get(&cid).unwrap_or(&no_edges);

            // Stage 7: fill this cluster's per-column overrides (col -> strat) into
            // the reusable buffer. `override_strat[col]` = Some(s) means dispatch
            // strategy `s` for that column INSTEAD of `strategy_ids[col]` (or a
            // conditional). Skipped entirely on the no-override path.
            if have_overrides {
                override_strat.iter_mut().for_each(|s| *s = None);
                if let Some(ovs) = overrides_by_cluster.get(&cid) {
                    for &(col, strat) in ovs {
                        override_strat[col] = Some(strat);
                    }
                }
            }

            // Resolve a scalar column under an explicit strategy id -> (local idx,
            // conf). Shared by the non-conditional pass and the conditional pass
            // (which supplies the IR-selected strategy). Universal short-circuit
            // first (all-null / all-agree), then per-strategy dispatch.
            let resolve_scalar = |col: usize,
                                  strat: u8,
                                  non_null: &[(usize, i64)],
                                  scratch: &mut DecideScratch|
             -> (i64, f64) {
                let cell = CellInputs {
                    codes: &code_vals[col],
                    text: &text[col],
                    rows,
                    weights: &qweight_vals[col],
                    sources: &source_vals,
                    priority: &priority_codes[col],
                    dates: &date_vals[col],
                    date_null: &date_null_vals[col],
                    edges,
                };
                decide_cell(strat, &cell, off, size, non_null, scratch)
            };

            // 1. field_groups first: pin each group's lock-step winner index per
            // group column and record the group's single confidence. A group
            // column's winner index overrides the per-column scalar dispatch.
            let mut group_col_idx: Vec<Option<i64>> = vec![None; n_output_cols];
            for (g, prep) in group_preps.iter().enumerate() {
                let (per_col, conf) = resolve_group(prep, off, size, &code_vals, &source_vals);
                for (k, &c) in prep.col_indices.iter().enumerate() {
                    group_col_idx[c] = Some(per_col[k]);
                }
                group_conf[g].push(conf);
            }
            for col in 0..n_output_cols {
                if let Some(gi) = group_col_idx[col] {
                    winner_idx[col].push(gi);
                    field_conf[col].push(0.0);
                    // Group winner index is a valid global position (never -1);
                    // its cell may be null -> code -1, which the IR compares fine.
                    resolved_code[col] = if gi < 0 {
                        -1
                    } else {
                        code_vals[col][gi as usize]
                    };
                }
            }

            // 2. Scalar (non-group) columns in resolution order (`col_order`,
            // topologically sorted by Python so a conditional's referenced columns
            // resolve first). A conditional column picks its strategy via IR eval
            // over `resolved_code`; a plain column uses its static `strategy_ids`.
            // Column order is immaterial for NON-conditional columns (mutually
            // independent), so Stages 0-5 stay byte-identical.
            for &col_i in &col_order {
                let col = col_i as usize;
                // col_order excludes group columns; skip defensively if a group
                // owns it (it was already pushed in pass 1).
                if group_col_idx[col].is_some() {
                    continue;
                }
                // Stage 7: a per-cluster override wins over the column's base
                // strategy (and over a conditional -- though the Python caller
                // never sends both, since overrides only fire when survivorship is
                // inactive, i.e. no conditionals exist). Else fall to the
                // conditional IR-selected strategy, else the static base strategy.
                // `override_strat` is empty on the no-override path (guarded by
                // `have_overrides` so the index can't panic).
                let ov = if have_overrides {
                    override_strat[col]
                } else {
                    None
                };
                let strat = match ov {
                    Some(s) => s,
                    None => match cond_index[col] {
                        Some(ci) => select_conditional_strategy(&conditionals[ci], &resolved_code),
                        None => strategy_ids[col],
                    },
                };
                fill_span_non_null(&code_vals[col], off, size, &mut non_null);
                let (li, conf) = resolve_scalar(col, strat, &non_null, &mut scratch);
                let global = if li < 0 { -1 } else { off as i64 + li };
                winner_idx[col].push(global);
                field_conf[col].push(conf);
                resolved_code[col] = if global < 0 {
                    -1
                } else {
                    code_vals[col][global as usize]
                };
            }
        }
        (winner_idx, field_conf, group_conf, cluster_out)
    }))
}

/// `merge_field`'s decision for ONE field of ONE cluster, through
/// `survivorship-core`: `(winning member index or -1, confidence)`.
///
/// The per-call counterpart of `golden_fused`, for Python's per-cluster
/// `core.golden.merge_field`. The caller interns its values (and sources) to
/// codes by equality, ranks its dates, and passes `len(str(v))` per member, so
/// the core sees exactly what `merge_field` compares. Small lists of integers,
/// not Arrow: one field of one cluster is a scalar-sized call.
#[pyfunction]
#[pyo3(signature = (
    strategy, codes, char_lens, weights=None, sources=Vec::new(), priority=Vec::new(),
    dates=Vec::new(), date_null=Vec::new(), edges=Vec::new(),
))]
#[allow(clippy::too_many_arguments)]
pub fn survivorship_decide(
    strategy: u8,
    codes: Vec<i64>,
    char_lens: Vec<usize>,
    weights: Option<Vec<f64>>,
    sources: Vec<i64>,
    priority: Vec<i64>,
    dates: Vec<i64>,
    date_null: Vec<i64>,
    edges: Vec<(usize, usize, f64)>,
) -> PyResult<(i64, f64)> {
    let strat = Strategy::from_id(strategy)
        .ok_or_else(|| PyValueError::new_err(format!("unknown strategy id {strategy}")))?;
    let field = ClusterField {
        codes: &codes,
        char_len: |l: usize| char_lens.get(l).copied().unwrap_or(0),
        weights: weights.as_deref(),
        sources: &sources,
        priority: &priority,
        dates: &dates,
        date_null: &date_null,
        edges: &edges,
    };
    Ok(decide_reusing_scratch(strat, &field))
}

thread_local! {
    // One decision scratch per thread, reused across calls: Python calls the
    // per-field entries once per (cluster, field), so a fresh one would allocate
    // on every call.
    static DECIDE_SCRATCH: std::cell::RefCell<DecideScratch> =
        std::cell::RefCell::new(DecideScratch::new());
    // survivorship_decide_values' encoding buffers, reused the same way.
    static VALUE_CODES: std::cell::RefCell<ValueCodes> =
        std::cell::RefCell::new(ValueCodes::default());
}

/// [`decide::decide_with`] over this thread's reused scratch. `decide_with`
/// runs no Python, so the borrow cannot be re-entered.
fn decide_reusing_scratch<L: Fn(usize) -> usize>(
    strat: Strategy,
    field: &ClusterField<'_, L>,
) -> (i64, f64) {
    DECIDE_SCRATCH.with_borrow_mut(|scratch| decide::decide_with(strat, field, scratch))
}

/// Up to this many members a value's code is found by scanning the distinct
/// values seen so far; past it, through a hash -> codes map.
const VALUE_CODES_LINEAR_MAX: usize = 32;

/// Equality codes and `len(str(v))` for one field's values, interned the way
/// `merge_field`'s `_intern` does with a dict (`codes.setdefault(v, len(codes))`):
/// two values share a code iff their hashes are equal and the stored one `is`
/// or `==` the new one (stored key on the left, as dict compares). `None` is -1.
#[derive(Default)]
struct ValueCodes {
    codes: Vec<i64>,
    lens: Vec<usize>,
    /// `(hash, member index)` of each code's first member, in code order.
    reps: Vec<(isize, usize)>,
    /// hash -> codes with that hash, for fields past the linear limit.
    by_hash: std::collections::HashMap<isize, Vec<usize>>,
}

impl ValueCodes {
    fn encode(&mut self, values: &Bound<'_, PyList>, reads_len: bool) -> PyResult<()> {
        use pyo3::types::PyString;
        let n = values.len();
        let hashed = n > VALUE_CODES_LINEAR_MAX;
        self.codes.clear();
        self.lens.clear();
        self.reps.clear();
        self.by_hash.clear();
        for i in 0..n {
            let v = values.get_item(i)?;
            if v.is_none() {
                self.codes.push(-1);
                self.lens.push(0);
                continue;
            }
            let h = v.hash()?;
            let same = |rep: usize| -> PyResult<bool> {
                let r = values.get_item(rep)?;
                Ok(r.is(&v) || r.eq(&v)?)
            };
            let mut code = None;
            if hashed {
                if let Some(cands) = self.by_hash.get(&h) {
                    for &c in cands {
                        if same(self.reps[c].1)? {
                            code = Some(c);
                            break;
                        }
                    }
                }
            } else {
                for (c, &(rh, rep)) in self.reps.iter().enumerate() {
                    if rh == h && same(rep)? {
                        code = Some(c);
                        break;
                    }
                }
            }
            let code = match code {
                Some(c) => c,
                None => {
                    let c = self.reps.len();
                    self.reps.push((h, i));
                    if hashed {
                        self.by_hash.entry(h).or_default().push(c);
                    }
                    c
                }
            };
            self.codes.push(code as i64);
            // len(str(v)) in code points; an exact str is its own str().
            let len = if !reads_len {
                0
            } else if v.is_exact_instance_of::<PyString>() {
                v.len()?
            } else {
                v.str()?.len()?
            };
            self.lens.push(len);
        }
        Ok(())
    }
}

/// [`survivorship_decide`] taking the field's VALUES instead of their codes:
/// the equality codes and `len(str(v))` are derived here (see [`ValueCodes`]),
/// so Python's per-field encoding loops, and a list of ints converted per
/// member, are gone from `merge_field`'s per-call cost. Lengths are measured
/// only for the strategies that read them (`most_complete`, `longest_value`).
/// Raises what Python's hash / `==` / `str()` raise; the caller then uses the
/// Python strategies, as it does when its own interning raises.
#[pyfunction]
#[pyo3(signature = (
    strategy, values, weights=None, sources=Vec::new(), priority=Vec::new(),
    dates=Vec::new(), date_null=Vec::new(), edges=Vec::new(),
))]
#[allow(clippy::too_many_arguments)]
pub fn survivorship_decide_values(
    strategy: u8,
    values: &Bound<'_, PyList>,
    weights: Option<Vec<f64>>,
    sources: Vec<i64>,
    priority: Vec<i64>,
    dates: Vec<i64>,
    date_null: Vec<i64>,
    edges: Vec<(usize, usize, f64)>,
) -> PyResult<(i64, f64)> {
    let strat = Strategy::from_id(strategy)
        .ok_or_else(|| PyValueError::new_err(format!("unknown strategy id {strategy}")))?;
    let reads_len = matches!(strat, Strategy::MostComplete | Strategy::LongestValue);
    let run = |enc: &mut ValueCodes| -> PyResult<(i64, f64)> {
        enc.encode(values, reads_len)?;
        let lens = &enc.lens;
        let field = ClusterField {
            codes: &enc.codes,
            char_len: |l: usize| lens.get(l).copied().unwrap_or(0),
            weights: weights.as_deref(),
            sources: &sources,
            priority: &priority,
            dates: &dates,
            date_null: &date_null,
            edges: &edges,
        };
        Ok(decide_reusing_scratch(strat, &field))
    };
    // Encoding runs Python (__hash__, __eq__, __str__), which could call back in
    // on this thread while the buffers are borrowed: then use fresh ones.
    VALUE_CODES.with(|cell| match cell.try_borrow_mut() {
        Ok(mut enc) => run(&mut enc),
        Err(_) => run(&mut ValueCodes::default()),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use arrow::array::{Array, StringArray};

    fn strcol(vals: &[Option<&str>]) -> StrCol {
        StrCol::from_data(StringArray::from(vals.to_vec()).into_data()).unwrap()
    }

    /// Two positions share a derived code iff they sit in the same span and hold
    /// the same bytes; nulls are -1. Covers the linear path (small spans), the
    /// hash path (a span above `LINEAR_MAX`) and a text row map.
    #[test]
    fn derive_span_codes_partitions_by_value_within_spans() {
        let vals: Vec<Option<String>> = (0..60)
            .map(|i| match i % 7 {
                0 => None,
                k => Some(["a", "bb", "a", "Zoë", "bb", "c"][k - 1].to_string()),
            })
            .collect();
        let t = strcol(&vals.iter().map(|v| v.as_deref()).collect::<Vec<_>>());
        // Reverse row map: sorted position p reads text row 59 - p.
        let rows: Vec<usize> = (0..60).rev().collect();
        let spans = [(0usize, 3usize, 0i64), (3, 40, 1), (43, 17, 2)];
        for map in [None, Some(rows.as_slice())] {
            let codes = derive_span_codes(&t, map, &spans, 60);
            let val = |p: usize| vals[text_row(map, p)].as_deref();
            for &(off, size, _) in &spans {
                for p in off..off + size {
                    assert_eq!(codes[p] == -1, val(p).is_none(), "null at {p}");
                    for q in off..off + size {
                        if val(p).is_some() && val(q).is_some() {
                            assert_eq!(codes[p] == codes[q], val(p) == val(q), "{p} vs {q}");
                        }
                    }
                }
            }
            // Codes never collide across spans.
            assert_ne!(codes[1], codes[44]);
        }
    }

    /// (local_idx, code) for the non-null members of `[off, off+size)`.
    fn nn(code: &[i64], off: usize, size: usize) -> Vec<(usize, i64)> {
        span_non_null(code, off, size)
    }

    // ── adapters: each strategy through the production path ─────────────────
    //
    // The strategies live in survivorship-core. These keep the per-strategy
    // kernel tests below, which pin span offsets, weights and edge handling, but
    // route every call through `decide_cell` -- the function `golden_fused` uses.

    fn cell<'a>(
        codes: &'a [i64],
        text: &'a StrCol,
        weights: Option<&'a [f64]>,
        edges: &'a [(usize, usize, f64)],
    ) -> CellInputs<'a> {
        CellInputs {
            codes,
            text,
            rows: None,
            weights: weights.unwrap_or(&[]),
            sources: &[],
            priority: &[],
            dates: &[],
            date_null: &[],
            edges,
        }
    }

    /// The span a non-null list covers: through its last member.
    fn size_of(non_null: &[(usize, i64)]) -> usize {
        non_null.last().map_or(0, |&(l, _)| l + 1)
    }

    fn run(
        strat: Strategy,
        c: &CellInputs<'_>,
        off: usize,
        non_null: &[(usize, i64)],
    ) -> (i64, f64) {
        decide_cell(
            strat as u8,
            c,
            off,
            size_of(non_null),
            non_null,
            &mut DecideScratch::new(),
        )
    }

    fn most_complete(t: &StrCol, n: &[(usize, i64)], off: usize, w: Option<&[f64]>) -> (i64, f64) {
        run(Strategy::MostComplete, &cell(&[], t, w, &[]), off, n)
    }

    fn longest_value(t: &StrCol, n: &[(usize, i64)], off: usize, w: Option<&[f64]>) -> (i64, f64) {
        run(Strategy::LongestValue, &cell(&[], t, w, &[]), off, n)
    }

    fn majority_vote(n: &[(usize, i64)], off: usize, w: Option<&[f64]>) -> (i64, f64) {
        run(
            Strategy::MajorityVote,
            &cell(&[], &strcol(&[]), w, &[]),
            off,
            n,
        )
    }

    fn first_non_null(n: &[(usize, i64)], off: usize, w: Option<&[f64]>) -> (i64, f64) {
        run(
            Strategy::FirstNonNull,
            &cell(&[], &strcol(&[]), w, &[]),
            off,
            n,
        )
    }

    fn unanimous_or_null(n: &[(usize, i64)]) -> (i64, f64) {
        run(
            Strategy::UnanimousOrNull,
            &cell(&[], &strcol(&[]), None, &[]),
            0,
            n,
        )
    }

    fn confidence_majority(
        code: &[i64],
        n: &[(usize, i64)],
        edges: &[(usize, usize, f64)],
        off: usize,
        w: Option<&[f64]>,
    ) -> (i64, f64) {
        let size = code.len() - off;
        decide_cell(
            Strategy::ConfidenceMajority as u8,
            &cell(code, &strcol(&[]), w, edges),
            off,
            size,
            n,
            &mut DecideScratch::new(),
        )
    }

    fn source_priority(
        src: &[i64],
        val: &[i64],
        prio: &[i64],
        off: usize,
        size: usize,
    ) -> (i64, f64) {
        let t = strcol(&[]);
        let c = CellInputs {
            sources: src,
            priority: prio,
            ..cell(val, &t, None, &[])
        };
        decide_cell(
            Strategy::SourcePriority as u8,
            &c,
            off,
            size,
            &span_non_null(val, off, size),
            &mut DecideScratch::new(),
        )
    }

    fn most_recent(val: &[i64], date: &[i64], mask: &[i64], off: usize, size: usize) -> (i64, f64) {
        let t = strcol(&[]);
        let c = CellInputs {
            dates: date,
            date_null: mask,
            ..cell(val, &t, None, &[])
        };
        decide_cell(
            Strategy::MostRecent as u8,
            &c,
            off,
            size,
            &span_non_null(val, off, size),
            &mut DecideScratch::new(),
        )
    }

    // ── merge_field's early-outs, for every strategy ─────────────────────────

    #[test]
    fn all_null_and_all_agree_short_circuit_every_strategy() {
        let t = strcol(&[Some("a"), Some("a")]);
        for s in Strategy::ALL {
            let c = cell(&[-1, -1], &t, None, &[]);
            assert_eq!(
                decide_cell(
                    s as u8,
                    &c,
                    0,
                    2,
                    &nn(&[-1, -1], 0, 2),
                    &mut DecideScratch::new()
                ),
                (-1, 0.0),
                "{s:?}"
            );
            let c = cell(&[7, 7], &t, None, &[]);
            assert_eq!(
                decide_cell(
                    s as u8,
                    &c,
                    0,
                    2,
                    &nn(&[7, 7], 0, 2),
                    &mut DecideScratch::new()
                ),
                (0, 1.0),
                "{s:?}"
            );
        }
    }

    #[test]
    fn unknown_strategy_id_is_null() {
        let t = strcol(&[Some("a"), Some("b")]);
        let c = cell(&[0, 1], &t, None, &[]);
        assert_eq!(
            decide_cell(99, &c, 0, 2, &nn(&[0, 1], 0, 2), &mut DecideScratch::new()),
            (-1, 0.0)
        );
    }

    // ── most_complete ────────────────────────────────────────────────────────

    #[test]
    fn most_complete_unique_longest_conf_1() {
        // ["Bob","Robert","Bob"] -> "Robert" unique longest -> local idx 1, conf 1.0
        let col = strcol(&[Some("Bob"), Some("Robert"), Some("Bob")]);
        assert_eq!(
            most_complete(&col, &nn(&[0, 1, 0], 0, 3), 0, None),
            (1, 1.0)
        );
    }

    #[test]
    fn most_complete_length_tie_first_in_order_conf_07() {
        // "aa","bb" tie at length 2 -> first, conf 0.7
        let col = strcol(&[Some("aa"), Some("bb")]);
        assert_eq!(most_complete(&col, &nn(&[0, 1], 0, 2), 0, None), (0, 0.7));
    }

    #[test]
    fn most_complete_respects_span_offset() {
        // span [2,4): "z","zzz" -> local idx 1, conf 1.0
        let col = strcol(&[Some("a"), Some("a"), Some("z"), Some("zzz")]);
        assert_eq!(
            most_complete(&col, &nn(&[0, 0, 1, 2], 2, 2), 2, None),
            (1, 1.0)
        );
    }

    #[test]
    fn most_complete_skips_null_members() {
        // "a", null, "bbb" -> "bbb" unique longest at local idx 2, conf 1.0.
        let col = strcol(&[Some("a"), None, Some("bbb")]);
        assert_eq!(
            most_complete(&col, &nn(&[0, -1, 1], 0, 3), 0, None),
            (2, 1.0)
        );
    }

    // ── most_complete weighted tie-break (Stage 3) ───────────────────────────

    #[test]
    fn most_complete_weighted_tie_highest_weight_conf_scaled() {
        // "aa","bb" length tie; weights [0.5, 0.9] -> pick local 1 (higher weight),
        // conf = min(1.0, 0.7*0.9) = 0.63.
        let col = strcol(&[Some("aa"), Some("bb")]);
        let w = [0.5f64, 0.9];
        assert_eq!(
            most_complete(&col, &nn(&[0, 1], 0, 2), 0, Some(&w)),
            (1, 0.7 * 0.9)
        );
    }

    #[test]
    fn most_complete_weighted_tie_conf_clamped_to_1() {
        // weight 2.0 -> 0.7*2.0 = 1.4 clamps to 1.0. Tie -> higher-weight local 1.
        let col = strcol(&[Some("aa"), Some("bb")]);
        let w = [1.0f64, 2.0];
        assert_eq!(
            most_complete(&col, &nn(&[0, 1], 0, 2), 0, Some(&w)),
            (1, 1.0)
        );
    }

    #[test]
    fn most_complete_weighted_unique_longest_ignores_weight() {
        // Unique longest wins at conf 1.0 regardless of a lower weight.
        let col = strcol(&[Some("Bob"), Some("Robert")]);
        let w = [0.9f64, 0.1];
        assert_eq!(
            most_complete(&col, &nn(&[0, 1], 0, 2), 0, Some(&w)),
            (1, 1.0)
        );
    }

    #[test]
    fn most_complete_weighted_tie_first_max_on_weight_tie() {
        // Equal weights on a length tie -> first-in-order (local 0) via first-max.
        let col = strcol(&[Some("aa"), Some("bb")]);
        let w = [0.8f64, 0.8];
        assert_eq!(
            most_complete(&col, &nn(&[0, 1], 0, 2), 0, Some(&w)),
            (0, 0.7 * 0.8)
        );
    }

    // ── longest_value (tie conf 0.5, else 1.0) ───────────────────────────────

    #[test]
    fn longest_value_unique_longest_conf_1() {
        let col = strcol(&[Some("z"), Some("zzz")]);
        assert_eq!(longest_value(&col, &nn(&[0, 1], 0, 2), 0, None), (1, 1.0));
    }

    #[test]
    fn longest_value_length_tie_first_conf_05() {
        let col = strcol(&[Some("aa"), Some("bb")]);
        assert_eq!(longest_value(&col, &nn(&[0, 1], 0, 2), 0, None), (0, 0.5));
    }

    #[test]
    fn longest_value_weighted_tie_conf_flat_07() {
        // The DIVERGENCE: longest_value's weighted tie is a FLAT 0.7, NOT
        // min(1.0, 0.7*w) like most_complete. weights [0.5, 0.9] -> local 1, 0.7.
        let col = strcol(&[Some("aa"), Some("bb")]);
        let w = [0.5f64, 0.9];
        assert_eq!(
            longest_value(&col, &nn(&[0, 1], 0, 2), 0, Some(&w)),
            (1, 0.7)
        );
    }

    // ── majority_vote ────────────────────────────────────────────────────────

    #[test]
    fn majority_vote_clear_winner() {
        // codes [x,x,y] -> x wins 2/3 at first-occurrence idx 0.
        assert_eq!(
            majority_vote(&nn(&[5, 5, 9], 0, 3), 0, None),
            (0, 2.0 / 3.0)
        );
    }

    #[test]
    fn majority_vote_count_tie_first_appearance() {
        // codes [a,b,a,b] tie 2/2 -> first-appearance code `a` at idx 0, conf 0.5.
        assert_eq!(majority_vote(&nn(&[3, 8, 3, 8], 0, 4), 0, None), (0, 0.5));
    }

    #[test]
    fn majority_vote_weighted_beats_count_majority() {
        // codes [a,a,b]: count-majority = a (2/3). Weights [0.1,0.1,0.9] flip it:
        // weight-sums a=0.2, b=0.9 -> winner b at local 2, conf 0.9/1.1.
        let w = [0.1f64, 0.1, 0.9];
        let (idx, conf) = majority_vote(&nn(&[0, 0, 1], 0, 3), 0, Some(&w));
        assert_eq!(idx, 2);
        assert!((conf - 0.9 / 1.1).abs() < 1e-12);
    }

    #[test]
    fn majority_vote_weighted_tie_first_appearance() {
        // codes [a,b]; equal weights -> weight-sum tie -> first-appearance a at
        // local 0, conf 0.5.
        let w = [0.5f64, 0.5];
        let (idx, conf) = majority_vote(&nn(&[0, 1], 0, 2), 0, Some(&w));
        assert_eq!(idx, 0);
        assert!((conf - 0.5).abs() < 1e-12);
    }

    // ── unanimous_or_null ────────────────────────────────────────────────────

    #[test]
    fn unanimous_or_null_disagree_is_sentinel() {
        assert_eq!(unanimous_or_null(&nn(&[0, 1], 0, 2)), (-1, 0.0));
    }

    #[test]
    fn unanimous_or_null_agree_conf_1() {
        assert_eq!(unanimous_or_null(&nn(&[4, 4], 0, 2)), (0, 1.0));
    }

    // ── first_non_null ───────────────────────────────────────────────────────

    #[test]
    fn first_non_null_leading_null_picks_first_present() {
        // null, "b", "c" -> first present at local idx 1, conf 0.6.
        assert_eq!(first_non_null(&nn(&[-1, 1, 2], 0, 3), 0, None), (1, 0.6));
    }

    #[test]
    fn first_non_null_weighted_picks_highest_weight() {
        // non-null locals 1,2 with weights [_, 0.3, 0.8] -> highest-weight local 2,
        // conf 0.6 (weights don't change the confidence).
        let w = [0.0f64, 0.3, 0.8];
        assert_eq!(
            first_non_null(&nn(&[-1, 1, 2], 0, 3), 0, Some(&w)),
            (2, 0.6)
        );
    }

    #[test]
    fn first_non_null_weighted_tie_first_max() {
        // Equal weights -> first-max keeps the first non-null (local 0).
        let w = [0.5f64, 0.5];
        assert_eq!(first_non_null(&nn(&[0, 1], 0, 2), 0, Some(&w)), (0, 0.6));
    }

    // ── source_priority ──────────────────────────────────────────────────────

    #[test]
    fn source_priority_top_priority_wins() {
        // sources [A=0, B=1], values [x, y]; priority [B, A] -> B (code 1) first
        // occurrence at local 1, idx 0 in priority -> conf 1.0.
        let src = [0i64, 1];
        let val = [10i64, 20];
        assert_eq!(source_priority(&src, &val, &[1, 0], 0, 2), (1, 1.0));
    }

    #[test]
    fn source_priority_null_top_source_falls_through() {
        // First row of the TOP-priority source has a null value -> skip it, next
        // priority wins. sources [A=0, B=1, B=1]; values [null, 20, 30]; priority
        // [A, B]: A's first value is null -> B's FIRST row wins at local 1 -> conf
        // 0.9. (Two distinct values, so merge_field's one-value early-out does
        // not answer it first.)
        let src = [0i64, 1, 1];
        let val = [-1i64, 20, 30];
        assert_eq!(source_priority(&src, &val, &[0, 1], 0, 3), (1, 0.9));
    }

    #[test]
    fn source_priority_absent_source_skipped() {
        // priority [absent(-1), A(0)] -> absent skipped, A wins at idx 1 conf 0.9.
        let src = [0i64, 1];
        let val = [10i64, 20];
        assert_eq!(source_priority(&src, &val, &[-1, 0], 0, 2), (0, 0.9));
    }

    #[test]
    fn source_priority_first_occurrence_per_source() {
        // Two rows of source A (code 0): only the FIRST (local 0) is recorded.
        // sources [A, A, B]; values [10, 99, 20]; priority [A] -> local 0.
        let src = [0i64, 0, 1];
        let val = [10i64, 99, 20];
        assert_eq!(source_priority(&src, &val, &[0], 0, 3), (0, 1.0));
    }

    #[test]
    fn source_priority_no_match_is_sentinel() {
        // priority holds only an absent source -> no winner.
        let src = [0i64, 1];
        let val = [10i64, 20];
        assert_eq!(source_priority(&src, &val, &[-1], 0, 2), (-1, 0.0));
    }

    #[test]
    fn source_priority_conf_floor_01() {
        // 11th priority position -> 1.0 - 10*0.1 = 0.0, floored to 0.1.
        // A second, unlisted source keeps the early-out from answering it.
        let src = [1i64, 0];
        let val = [20i64, 10];
        let prio: Vec<i64> = (0..10).map(|_| -1).chain(std::iter::once(0)).collect();
        assert_eq!(source_priority(&src, &val, &prio, 0, 2), (1, 0.1));
    }

    // ── most_recent ──────────────────────────────────────────────────────────

    #[test]
    fn most_recent_picks_latest() {
        // dates [1, 3, 2], all values present, no nulls -> local 1 (date 3), conf 1.0.
        let val = [10i64, 20, 30];
        let date = [1i64, 3, 2];
        let mask = [0i64, 0, 0];
        assert_eq!(most_recent(&val, &date, &mask, 0, 3), (1, 1.0));
    }

    #[test]
    fn most_recent_top_date_tie_first_occurrence_conf_05() {
        // dates [3, 3, 1]; two rows share the top date 3 -> first (local 0), conf 0.5.
        let val = [10i64, 20, 30];
        let date = [3i64, 3, 1];
        let mask = [0i64, 0, 0];
        assert_eq!(most_recent(&val, &date, &mask, 0, 3), (0, 0.5));
    }

    #[test]
    fn most_recent_drops_null_date_and_null_value() {
        // local 0: null date (dropped). local 1: null value (dropped). local 2:
        // eligible date 5. -> local 2, conf 1.0.
        let val = [10i64, -1, 30];
        let date = [9i64, 8, 5];
        let mask = [1i64, 0, 0];
        assert_eq!(most_recent(&val, &date, &mask, 0, 3), (2, 1.0));
    }

    #[test]
    fn most_recent_none_eligible_is_sentinel() {
        // all rows have null date -> no eligible row.
        let val = [10i64, 20];
        let date = [1i64, 2];
        let mask = [1i64, 1];
        assert_eq!(most_recent(&val, &date, &mask, 0, 2), (-1, 0.0));
    }

    #[test]
    fn most_recent_negative_epoch_ordering() {
        // Negative epoch values order correctly (the reason for an explicit mask,
        // not a sentinel): dates [-10, -3, -20] -> latest is -3 at local 1.
        let val = [10i64, 20, 30];
        let date = [-10i64, -3, -20];
        let mask = [0i64, 0, 0];
        assert_eq!(most_recent(&val, &date, &mask, 0, 3), (1, 1.0));
    }

    // ── confidence_majority ──────────────────────────────────────────────────

    #[test]
    fn confidence_majority_strong_minority_beats_weak_majority() {
        // codes: X=0 (locals 0,1,2), Y=1 (locals 3,4). X edges sum 0.3, Y edge
        // 0.91 -> Y (the 2-member minority) wins. rep = first agreeing Y edge's
        // first endpoint (local 3). conf = 0.91 / (0.3 + 0.91).
        let code = [0i64, 0, 0, 1, 1];
        let edges = [(0, 1, 0.1), (1, 2, 0.1), (0, 2, 0.1), (3, 4, 0.91)];
        let (idx, conf) = confidence_majority(&code, &nn(&code, 0, 5), &edges, 0, None);
        assert_eq!(idx, 3);
        assert!((conf - 0.91 / 1.21).abs() < 1e-12);
    }

    #[test]
    fn confidence_majority_empty_edges_falls_back_to_majority() {
        // No edges -> count-majority. codes [A,B,A] -> A wins 2/3 at local 0.
        let code = [0i64, 1, 0];
        let (idx, conf) = confidence_majority(&code, &nn(&code, 0, 3), &[], 0, None);
        assert_eq!(idx, 0);
        assert!((conf - 2.0 / 3.0).abs() < 1e-12);
    }

    #[test]
    fn confidence_majority_no_agreeing_edges_falls_back_to_majority() {
        // Both edges span DISAGREEING codes (A-B, B-A) -> no value accrues weight
        // -> count-majority fallback: A wins 2/3 at local 0.
        let code = [0i64, 1, 0];
        let edges = [(0, 1, 0.9), (1, 2, 0.8)];
        let (idx, conf) = confidence_majority(&code, &nn(&code, 0, 3), &edges, 0, None);
        assert_eq!(idx, 0);
        assert!((conf - 2.0 / 3.0).abs() < 1e-12);
    }

    #[test]
    fn confidence_majority_representative_is_first_endpoint_of_first_agreeing_edge() {
        // Winning code X=0 (locals 0,1,2). First agreeing X edge in order is
        // (2,1) -> rep = first endpoint local 2 (NOT min(2,1)=1). Y=1 edge weaker.
        let code = [0i64, 0, 0, 1, 1];
        let edges = [(2, 1, 0.5), (0, 2, 0.4), (3, 4, 0.2)];
        let (idx, conf) = confidence_majority(&code, &nn(&code, 0, 5), &edges, 0, None);
        assert_eq!(idx, 2);
        assert!((conf - 0.9 / 1.1).abs() < 1e-12);
    }

    #[test]
    fn confidence_majority_skips_null_endpoint_edges() {
        // Edge (0,1) touches a null endpoint (local 1 code -1) -> skipped. Edge
        // (0,2) agrees on code 0 -> winner local 0, sole weight 0.7 -> conf 1.0.
        let code = [0i64, -1, 0];
        let edges = [(0, 1, 0.9), (0, 2, 0.7)];
        let (idx, conf) = confidence_majority(&code, &nn(&code, 0, 3), &edges, 0, None);
        assert_eq!(idx, 0);
        assert!((conf - 1.0).abs() < 1e-12);
    }

    #[test]
    fn confidence_majority_respects_span_offset() {
        // Span [2,7): codes X=0 (locals 0,1,2), Y=1 (locals 3,4) at global off 2.
        // Y edge (3,4) strong -> rep local 3. Positions/edges are LOCAL; off maps
        // code lookups to the right global rows.
        let code = [9i64, 9, 0, 0, 0, 1, 1];
        let edges = [(0, 1, 0.1), (3, 4, 0.9)];
        let (idx, conf) = confidence_majority(&code, &nn(&code, 2, 5), &edges, 2, None);
        assert_eq!(idx, 3);
        assert!((conf - 0.9 / 1.0).abs() < 1e-12);
    }

    // ── field_groups / resolve_group (Stage 5) ───────────────────────────────

    fn gprep(
        col_indices: &[usize],
        strategy: u8,
        priority_codes: &[i64],
        date: &[i64],
        date_null: &[i64],
        anchor_col_index: i64,
        allow_fill: bool,
    ) -> GroupPrep {
        GroupPrep {
            col_indices: col_indices.to_vec(),
            strategy,
            priority_codes: priority_codes.to_vec(),
            date: date.to_vec(),
            date_null: date_null.to_vec(),
            anchor_col_index,
            allow_fill,
        }
    }

    #[test]
    fn group_most_complete_lockstep_winner_and_conf() {
        // 2 cols (a=code_vals[0], b=code_vals[1]), 2 rows. row0 populated 2,
        // row1 populated 1 -> winner row0. Both columns pin to global off+0.
        // base = 2/2 = 1.0, no tie.
        let a = vec![10i64, 20];
        let b = vec![30i64, -1]; // row1 has null b
        let code_vals = vec![a, b];
        let prep = gprep(&[0, 1], GROUP_MOST_COMPLETE, &[], &[], &[], -1, false);
        let (idx, conf) = resolve_group(&prep, 0, 2, &code_vals, &[]);
        assert_eq!(idx, vec![0, 0]); // both columns -> winner row0
        assert!((conf - 1.0).abs() < 1e-12);
    }

    #[test]
    fn group_most_complete_tie_conf_scaled_070() {
        // Both rows fully populated -> tie, winner = row0 (first). base 2/2, x0.7.
        let code_vals = vec![vec![1i64, 2], vec![3i64, 4]];
        let prep = gprep(&[0, 1], GROUP_MOST_COMPLETE, &[], &[], &[], -1, false);
        let (idx, conf) = resolve_group(&prep, 0, 2, &code_vals, &[]);
        assert_eq!(idx, vec![0, 0]);
        assert!((conf - 0.7).abs() < 1e-12);
    }

    #[test]
    fn group_allow_fill_backfills_from_next_best_row() {
        // 3 rows, all populated=1 (tie) -> winner row0. col a non-null on row0;
        // col b null on row0 -> back-fill from the first next-best row holding b
        // (row2). winner_populated 1 + n_filled 1 = 2/2 = 1.0, x0.7 (tie) -> 0.7.
        let a = vec![10i64, 11, -1];
        let b = vec![-1i64, -1, 22];
        let code_vals = vec![a, b];
        let prep = gprep(&[0, 1], GROUP_MOST_COMPLETE, &[], &[], &[], -1, true);
        let (idx, conf) = resolve_group(&prep, 0, 3, &code_vals, &[]);
        assert_eq!(idx, vec![0, 2]); // a from winner row0, b filled from row2
        assert!((conf - 0.7).abs() < 1e-12);
    }

    #[test]
    fn group_allow_fill_no_donor_keeps_winner_null_not_counted() {
        // col b null everywhere -> no donor; b stays winner row0 (null), NOT
        // counted as filled. winner_populated (a only) = 1, n_filled 0 -> 1/2,
        // x0.7 on the populated tie -> 0.35.
        let a = vec![10i64, 11];
        let b = vec![-1i64, -1];
        let code_vals = vec![a, b];
        let prep = gprep(&[0, 1], GROUP_MOST_COMPLETE, &[], &[], &[], -1, true);
        let (idx, conf) = resolve_group(&prep, 0, 2, &code_vals, &[]);
        assert_eq!(idx, vec![0, 0]);
        assert!((conf - (0.5 * 0.7)).abs() < 1e-12);
    }

    #[test]
    fn group_source_priority_ranks_and_pins() {
        // sources row0=crm(0), row1=web(1). priority [web, crm] -> codes [1, 0].
        // web ranks first -> winner row1. Both cols pin to row1.
        let code_vals = vec![vec![10i64, 20], vec![30i64, 40]];
        let src = [0i64, 1];
        let prep = gprep(&[0, 1], GROUP_SOURCE_PRIORITY, &[1, 0], &[], &[], -1, false);
        let (idx, conf) = resolve_group(&prep, 0, 2, &code_vals, &src);
        assert_eq!(idx, vec![1, 1]);
        assert!((conf - 1.0).abs() < 1e-12); // both cols populated on winner
    }

    #[test]
    fn group_most_recent_ranks_by_date() {
        // dates [100, 305], no nulls -> winner = row1 (latest). Both cols pin row1.
        let code_vals = vec![vec![10i64, 20], vec![30i64, 40]];
        let date = [100i64, 305];
        let mask = [0i64, 0];
        let prep = gprep(&[0, 1], GROUP_MOST_RECENT, &[], &date, &mask, -1, false);
        let (idx, conf) = resolve_group(&prep, 0, 2, &code_vals, &[]);
        assert_eq!(idx, vec![1, 1]);
        assert!((conf - 1.0).abs() < 1e-12);
    }

    #[test]
    fn group_anchor_present_row_wins() {
        // anchor = col 0 (a). row0 a null (anchor absent), row1 a present ->
        // winner row1 (anchor-present ranks first). tie False. base 2/2.
        let a = vec![-1i64, 20];
        let b = vec![30i64, 40];
        let code_vals = vec![a, b];
        let prep = gprep(&[0, 1], GROUP_ANCHOR, &[], &[], &[], 0, false);
        let (idx, conf) = resolve_group(&prep, 0, 2, &code_vals, &[]);
        assert_eq!(idx, vec![1, 1]);
        assert!((conf - 1.0).abs() < 1e-12);
    }

    #[test]
    fn group_respects_span_offset() {
        // Span [2,4): 2 rows at global off 2. row0(local) populated 2, row1
        // populated 1 -> winner local 0 -> global 2. Both cols pin global 2.
        let a = vec![9i64, 9, 10, 20];
        let b = vec![9i64, 9, 30, -1];
        let code_vals = vec![a, b];
        let prep = gprep(&[0, 1], GROUP_MOST_COMPLETE, &[], &[], &[], -1, false);
        let (idx, conf) = resolve_group(&prep, 2, 2, &code_vals, &[]);
        assert_eq!(idx, vec![2, 2]); // global = off(2) + local(0)
        assert!((conf - 1.0).abs() < 1e-12);
    }
}
