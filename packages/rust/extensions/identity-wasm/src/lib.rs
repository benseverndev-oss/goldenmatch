//! wasm-bindgen wrapper over `identity-core`, so the JS/TS identity resolution
//! makes the SAME create / absorb / merge decisions as the Python native path.
//! Edge-safe (pure wasm, no `node:*`). Mirrors the sibling `cluster-wasm` shim.
//!
//! The input is the core's integer encoding (see `identity-core`'s module docs):
//! entity and record ids stay in JS. Owner indexes and ranks are small, so they
//! cross as `Int32Array` / `Uint32Array`. The result crosses back as one JSON
//! object of parallel arrays.

use goldenmatch_identity_core::decide_clusters as core_decide_clusters;
use wasm_bindgen::prelude::*;

/// Decide a chunk of resolve clusters. Returns JSON
/// `{"action": [...], "entity": [...], "loserOffsets": [...], "losers": [...],
/// "changed": [...]}` where `action` is 0 skip, 1 create, 2 absorb, 3 merge, or
/// `{"error": "..."}` when the encoding is invalid.
#[wasm_bindgen]
pub fn decide_clusters(
    member_offsets: &[u32],
    owner: &[i32],
    owned_record: &[i32],
    entity_age_rank: &[u32],
    emit_singletons: bool,
) -> String {
    let owner: Vec<i64> = owner.iter().map(|&x| x as i64).collect();
    let owned: Vec<i64> = owned_record.iter().map(|&x| x as i64).collect();
    match core_decide_clusters(
        member_offsets,
        &owner,
        &owned,
        entity_age_rank,
        emit_singletons,
    ) {
        Ok(d) => serde_json::json!({
            "action": d.action.iter().map(|&a| a as u8).collect::<Vec<u8>>(),
            "entity": d.entity,
            "loserOffsets": d.loser_offsets,
            "losers": d.losers,
            "changed": d.changed,
        })
        .to_string(),
        Err(e) => serde_json::json!({ "error": e.to_string() }).to_string(),
    }
}
