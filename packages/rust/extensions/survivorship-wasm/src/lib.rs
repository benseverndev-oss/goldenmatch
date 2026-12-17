//! wasm-bindgen wrapper over `goldenmatch-survivorship-core`: the TS analogue of
//! native's `survivorship_decide` pyo3 function. Both call `decide::decide`, the
//! one implementation of the eight survivorship strategies, so a TS golden
//! record keeps the same survivor and confidence as Python and the fused kernel.
//!
//! One call decides one field of one cluster, so the boundary is what costs:
//! every slice wasm-bindgen passes is its own allocation and copy. So the field
//! is packed into ONE `i32` array and ONE `f64` array (layout below) that live
//! in wasm memory and are reused: the host asks for them with [`ints_ptr`] /
//! [`floats_ptr`], writes the field in place, and calls [`decide_in_place`],
//! which returns the confidence and writes the winning index over `ints[0]`.
//! Nothing crosses back but that one number, and the host allocates nothing per
//! call once the buffers have grown to the largest field seen. The core's
//! [`DecideScratch`] lives here between calls too, so the decision itself
//! allocates nothing either.
//!
//! `ints` layout (all counts are element counts):
//!
//! ```text
//! [strategy, n, n_sources, n_priority, has_dates, n_weights, n_edges,
//!  codes[n], char_lens[n], sources[n_sources], priority[n_priority],
//!  dates[n if has_dates], date_null[n if has_dates],
//!  edge_a[n_edges], edge_b[n_edges]]
//! ```
//!
//! `n_weights` is `-1` when quality weighting is off. `floats` is
//! `weights[n_weights] ++ edge_scores[n_edges]`.

use std::cell::{Cell, RefCell};

use goldenmatch_survivorship_core::decide::{decide_with, ClusterField, DecideScratch};
use goldenmatch_survivorship_core::Strategy;

/// Index returned for a strategy id the core does not know.
pub const UNKNOWN_STRATEGY: i32 = -2;
/// Index returned when `ints` / `floats` do not match the layout.
pub const MALFORMED: i32 = -3;

const HEADER: usize = 7;

thread_local! {
    static LAST_CONFIDENCE: Cell<f64> = const { Cell::new(0.0) };
    // The host-written input buffers (see `ints_ptr` / `floats_ptr`).
    static INTS: RefCell<Vec<i32>> = const { RefCell::new(Vec::new()) };
    static FLOATS: RefCell<Vec<f64>> = const { RefCell::new(Vec::new()) };
    // Scratch for widening the i32 sections to the core's i64, and for edges.
    static WIDE: RefCell<Vec<i64>> = const { RefCell::new(Vec::new()) };
    static EDGES: RefCell<Vec<(usize, usize, f64)>> = const { RefCell::new(Vec::new()) };
    // The core's decision scratch (non-null list, vote tallies), kept in wasm
    // memory between calls.
    static SCRATCH: RefCell<DecideScratch> = RefCell::new(DecideScratch::new());
}

fn count(x: i32) -> Option<usize> {
    usize::try_from(x).ok()
}

/// Decide one packed field: `(winning member index or -1, confidence)`, or
/// `(UNKNOWN_STRATEGY | MALFORMED, 0.0)`.
pub fn decide_packed(ints: &[i32], floats: &[f64]) -> (i32, f64) {
    let Some(header) = ints.get(..HEADER) else {
        return (MALFORMED, 0.0);
    };
    let Some(strategy) = u8::try_from(header[0]).ok().and_then(Strategy::from_id) else {
        return (UNKNOWN_STRATEGY, 0.0);
    };
    let (Some(n), Some(n_src), Some(n_pri), Some(n_edges)) = (
        count(header[1]),
        count(header[2]),
        count(header[3]),
        count(header[6]),
    ) else {
        return (MALFORMED, 0.0);
    };
    let n_dates = if header[4] != 0 { n } else { 0 };
    let n_weights = count(header[5]); // None: weighting off
    let need = HEADER + 2 * n + n_src + n_pri + 2 * n_dates + 2 * n_edges;
    let need_f = n_weights.unwrap_or(0) + n_edges;
    if ints.len() != need || floats.len() != need_f {
        return (MALFORMED, 0.0);
    }

    // Widen codes, sources, priority, dates and date_null (contiguous in `ints`
    // after char_lens) into one reused i64 buffer, then slice it.
    let codes_end = HEADER + n;
    let lens = &ints[codes_end..codes_end + n];
    let rest = codes_end + n;
    let wide_len = n + n_src + n_pri + 2 * n_dates;
    let edge_at = rest + n_src + n_pri + 2 * n_dates;
    let edge_a = &ints[edge_at..edge_at + n_edges];
    let edge_b = &ints[edge_at + n_edges..edge_at + 2 * n_edges];
    let (weights, scores) = floats.split_at(n_weights.unwrap_or(0));

    WIDE.with_borrow_mut(|wide| {
        EDGES.with_borrow_mut(|edges| {
            wide.clear();
            wide.extend(ints[HEADER..codes_end].iter().map(|&x| i64::from(x)));
            wide.extend(ints[rest..edge_at].iter().map(|&x| i64::from(x)));
            debug_assert_eq!(wide.len(), wide_len);
            edges.clear();
            for k in 0..n_edges {
                let (Some(a), Some(b)) = (count(edge_a[k]), count(edge_b[k])) else {
                    return (MALFORMED, 0.0);
                };
                edges.push((a, b, scores[k]));
            }
            let (codes, tail) = wide.split_at(n);
            let (sources, tail) = tail.split_at(n_src);
            let (priority, tail) = tail.split_at(n_pri);
            let (dates, date_null) = tail.split_at(n_dates);
            let field = ClusterField {
                codes,
                char_len: |l: usize| lens.get(l).map_or(0, |&c| c.max(0) as usize),
                weights: n_weights.map(|_| weights),
                sources,
                priority,
                dates,
                date_null,
                edges,
            };
            let (idx, conf) =
                SCRATCH.with_borrow_mut(|scratch| decide_with(strategy, &field, scratch));
            (idx as i32, conf)
        })
    })
}

/// Grow the reused `ints` input buffer to `len` and return its address in
/// wasm memory, for the host to write a packed field into.
pub fn ints_ptr(len: usize) -> usize {
    INTS.with_borrow_mut(|v| {
        v.resize(len, 0);
        v.as_mut_ptr() as usize
    })
}

/// [`ints_ptr`] for the `floats` buffer.
pub fn floats_ptr(len: usize) -> usize {
    FLOATS.with_borrow_mut(|v| {
        v.resize(len, 0.0);
        v.as_mut_ptr() as usize
    })
}

/// Decide the field the host wrote into the first `n_ints` / `n_floats`
/// elements of the reused buffers. Returns the confidence and writes the
/// winning index (or `-1`, [`UNKNOWN_STRATEGY`], [`MALFORMED`]) over `ints[0]`,
/// the strategy id slot: one scalar back across the boundary instead of two.
pub fn decide_in_place(n_ints: usize, n_floats: usize) -> f64 {
    INTS.with_borrow_mut(|ints| {
        let (idx, conf) =
            FLOATS.with_borrow(
                |floats| match (ints.get(..n_ints), floats.get(..n_floats)) {
                    (Some(i), Some(f)) => decide_packed(i, f),
                    _ => (MALFORMED, 0.0),
                },
            );
        match ints.first_mut() {
            Some(slot) => *slot = idx,
            None => ints.push(idx),
        }
        conf
    })
}

/// [`decide_packed`]'s index; its confidence is kept for [`last_confidence`].
pub fn survivorship_decide(ints: &[i32], floats: &[f64]) -> i32 {
    let (idx, conf) = decide_packed(ints, floats);
    LAST_CONFIDENCE.with(|c| c.set(conf));
    idx
}

/// The confidence of the most recent [`survivorship_decide`] call.
pub fn last_confidence() -> f64 {
    LAST_CONFIDENCE.with(Cell::get)
}

#[cfg(target_arch = "wasm32")]
mod wasm {
    use wasm_bindgen::prelude::*;

    /// See [`super::ints_ptr`].
    #[wasm_bindgen]
    pub fn survivorship_ints_ptr(len: usize) -> usize {
        super::ints_ptr(len)
    }

    /// See [`super::floats_ptr`].
    #[wasm_bindgen]
    pub fn survivorship_floats_ptr(len: usize) -> usize {
        super::floats_ptr(len)
    }

    /// See [`super::decide_in_place`].
    #[wasm_bindgen]
    pub fn survivorship_decide_in_place(n_ints: usize, n_floats: usize) -> f64 {
        super::decide_in_place(n_ints, n_floats)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Pack one field per the layout.
    #[allow(clippy::too_many_arguments)]
    fn pack(
        strategy: i32,
        codes: &[i32],
        lens: &[i32],
        sources: &[i32],
        priority: &[i32],
        dates: Option<(&[i32], &[i32])>,
        weights: Option<&[f64]>,
        edges: &[(i32, i32, f64)],
    ) -> (Vec<i32>, Vec<f64>) {
        let mut ints = vec![
            strategy,
            codes.len() as i32,
            sources.len() as i32,
            priority.len() as i32,
            i32::from(dates.is_some()),
            weights.map_or(-1, |w| w.len() as i32),
            edges.len() as i32,
        ];
        ints.extend(codes);
        ints.extend(lens);
        ints.extend(sources);
        ints.extend(priority);
        if let Some((d, nul)) = dates {
            ints.extend(d);
            ints.extend(nul);
        }
        ints.extend(edges.iter().map(|e| e.0));
        ints.extend(edges.iter().map(|e| e.1));
        let mut floats = weights.map_or_else(Vec::new, <[f64]>::to_vec);
        floats.extend(edges.iter().map(|e| e.2));
        (ints, floats)
    }

    fn majority(codes: &[i32]) -> (i32, f64) {
        let lens = vec![1; codes.len()];
        let (i, f) = pack(1, codes, &lens, &[], &[], None, None, &[]);
        decide_packed(&i, &f)
    }

    #[test]
    fn majority_vote_picks_the_first_member_of_the_winner() {
        assert_eq!(majority(&[0, 1, 1, -1]), (1, 2.0 / 3.0));
    }

    #[test]
    fn all_null_has_no_winner() {
        assert_eq!(majority(&[-1, -1]), (-1, 0.0));
    }

    #[test]
    fn unknown_strategy_and_bad_layouts_are_flagged_not_guessed() {
        let (i, f) = pack(200, &[0, 1], &[1, 1], &[], &[], None, None, &[]);
        assert_eq!(decide_packed(&i, &f).0, UNKNOWN_STRATEGY);
        let (mut i, f) = pack(1, &[0, 1], &[1, 1], &[], &[], None, None, &[]);
        i.push(0);
        assert_eq!(decide_packed(&i, &f).0, MALFORMED);
        assert_eq!(decide_packed(&[1, 2], &[]).0, MALFORMED);
    }

    #[test]
    fn every_input_section_is_read() {
        // source_priority: sources s1, s0; priority [s0, s1] -> member 1.
        let (i, f) = pack(2, &[0, 1], &[1, 1], &[1, 0], &[0, 1], None, None, &[]);
        assert_eq!(decide_packed(&i, &f), (1, 1.0));
        // most_recent: ranks 0, 1 -> member 1.
        let (i, f) = pack(
            3,
            &[0, 1],
            &[1, 1],
            &[],
            &[],
            Some((&[0, 1], &[0, 0])),
            None,
            &[],
        );
        assert_eq!(decide_packed(&i, &f), (1, 1.0));
        // first_non_null with weights: the heavier member 1 wins, confidence 0.6.
        let (i, f) = pack(4, &[0, 1], &[1, 1], &[], &[], None, Some(&[0.2, 0.9]), &[]);
        assert_eq!(decide_packed(&i, &f), (1, 0.6));
        // longest_value reads char_lens.
        let (i, f) = pack(5, &[0, 1], &[2, 5], &[], &[], None, None, &[]);
        assert_eq!(decide_packed(&i, &f).0, 1);
    }

    #[test]
    fn in_place_matches_the_slice_entry() {
        let (i, f) = pack(
            4,
            &[0, 1],
            &[1, 1],
            &[],
            &[],
            None,
            Some(&[0.2, 0.9]),
            &[(0, 1, 0.8)],
        );
        // SAFETY: the pointers address the reused buffers, grown to these lengths.
        unsafe {
            std::ptr::copy_nonoverlapping(i.as_ptr(), ints_ptr(i.len()) as *mut i32, i.len());
            std::ptr::copy_nonoverlapping(f.as_ptr(), floats_ptr(f.len()) as *mut f64, f.len());
        }
        let want = decide_packed(&i, &f);
        assert_eq!(decide_in_place(i.len(), f.len()), want.1);
        assert_eq!(INTS.with_borrow(|v| v[0]), want.0);
        decide_in_place(i.len() + 1, f.len());
        assert_eq!(INTS.with_borrow(|v| v[0]), MALFORMED);
    }

    #[test]
    fn the_scalar_entry_keeps_the_confidence() {
        let (i, f) = pack(1, &[0, 1, 1], &[1, 1, 1], &[], &[], None, None, &[]);
        assert_eq!(survivorship_decide(&i, &f), 1);
        assert_eq!(last_confidence(), 2.0 / 3.0);
    }
}
