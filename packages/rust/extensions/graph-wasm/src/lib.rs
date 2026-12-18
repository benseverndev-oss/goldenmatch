//! wasm-bindgen wrapper over `graph-core` (connected components), so the JS/TS
//! clustering step runs the SAME kernel as the Python native path and the
//! DuckDB / Postgres native UDFs — one source of truth for turning scored
//! candidate pairs into entity clusters. Edge-safe (pure wasm, no `node:*`).
//! Mirrors the sibling `goldenhnsw-wasm` / `sketch-wasm` shims.
//!
//! Row ids are 0-based positions (well within i32 / JS-safe-int), so edges cross
//! the boundary as two `Int32Array`s (the pair endpoints) plus an `Int32Array`
//! of all ids, and the ragged component list crosses back as ONE `Int32Array`
//! of length-prefixed runs (`[len0, m.., len1, m.., ...]`): no JSON on either
//! side (the JSON result cost ~1 ms of stringify + parse at 10k ids). Edge
//! weights are irrelevant to connected components, so they are not passed.

use goldenmatch_graph_core::{connected_components_csr_i32, Components};
use wasm_bindgen::prelude::*;

/// Flatten a CSR partition as length-prefixed runs: `[len0, m.., len1, m.., ...]`.
/// Component and member order are the kernel's (canonical), unchanged.
fn flatten(comps: &Components) -> Vec<i32> {
    let mut out = Vec::with_capacity(comps.members.len() + comps.len());
    for k in 0..comps.len() {
        let c = comps.component(k);
        out.push(c.len() as i32);
        out.extend(c.iter().map(|&x| x as i32));
    }
    out
}

/// Connected components of the graph whose vertices are `all_ids` (∪ edge
/// endpoints) and whose edges are `(edges_a[i], edges_b[i])`, as one flat
/// `Int32Array` of length-prefixed runs (`[len0, m.., len1, m.., ...]`), one
/// run per component (singletons included). Order is canonical: members
/// ascending within a run, runs ordered by their minimum member. The partition
/// is unique, so it matches the pure-TS union-find exactly.
#[wasm_bindgen]
pub fn connected_components_flat(edges_a: &[i32], edges_b: &[i32], all_ids: &[i32]) -> Vec<i32> {
    flatten(&connected_components_csr_i32(edges_a, edges_b, all_ids))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flat_runs_round_trip_the_kernel_components() {
        let ids: Vec<i32> = (0..7).collect();
        let flat = connected_components_flat(&[0, 1, 4], &[1, 2, 5], &ids);
        let comps = connected_components_csr_i32(&[0, 1, 4], &[1, 2, 5], &ids).into_vecs();
        assert_eq!(flat.len(), 7 + comps.len());
        let mut decoded: Vec<Vec<i64>> = Vec::new();
        let mut i = 0;
        while i < flat.len() {
            let len = flat[i] as usize;
            decoded.push(flat[i + 1..i + 1 + len].iter().map(|&x| x as i64).collect());
            i += 1 + len;
        }
        assert_eq!(decoded, comps);
        assert_eq!(comps, vec![vec![0, 1, 2], vec![3], vec![4, 5], vec![6]]);
    }
}
