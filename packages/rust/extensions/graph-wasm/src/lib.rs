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

use goldenmatch_graph_core::connected_components as core_connected_components;
use wasm_bindgen::prelude::*;

/// Flatten components as length-prefixed runs: `[len0, m.., len1, m.., ...]`.
/// Component and member order are the kernel's, unchanged.
fn flatten(comps: Vec<Vec<i64>>, n_members: usize) -> Vec<i32> {
    let mut out = Vec::with_capacity(n_members + comps.len());
    for c in comps {
        out.push(c.len() as i32);
        out.extend(c.into_iter().map(|x| x as i32));
    }
    out
}

/// Connected components of the graph whose vertices are `all_ids` (∪ edge
/// endpoints) and whose edges are `(edges_a[i], edges_b[i])`, as one flat
/// `Int32Array` of length-prefixed runs (`[len0, m.., len1, m.., ...]`), one
/// run per component (singletons included). Component and member order is
/// unspecified (HashMap order); the caller canonicalizes. The partition itself
/// is unique, so it matches the pure-TS union-find exactly.
#[wasm_bindgen]
pub fn connected_components_flat(edges_a: &[i32], edges_b: &[i32], all_ids: &[i32]) -> Vec<i32> {
    let n = edges_a.len().min(edges_b.len());
    let edges: Vec<(i64, i64, f64)> = (0..n)
        .map(|i| (edges_a[i] as i64, edges_b[i] as i64, 0.0))
        .collect();
    let ids: Vec<i64> = all_ids.iter().map(|&x| x as i64).collect();
    let comps = core_connected_components(&edges, &ids);
    let n_members = comps.iter().map(Vec::len).sum();
    flatten(comps, n_members)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flat_runs_round_trip_the_kernel_components() {
        let edges = [(0i64, 1i64, 0.0), (1, 2, 0.0), (4, 5, 0.0)];
        let ids: Vec<i64> = (0..7).collect();
        let comps = core_connected_components(&edges, &ids);
        let flat = flatten(comps.clone(), 7);
        assert_eq!(flat.len(), 7 + comps.len());
        let mut decoded: Vec<Vec<i64>> = Vec::new();
        let mut i = 0;
        while i < flat.len() {
            let len = flat[i] as usize;
            decoded.push(flat[i + 1..i + 1 + len].iter().map(|&x| x as i64).collect());
            i += 1 + len;
        }
        assert_eq!(decoded, comps);
        assert_eq!(comps.len(), 4); // {0,1,2} {3} {4,5} {6}
    }
}
