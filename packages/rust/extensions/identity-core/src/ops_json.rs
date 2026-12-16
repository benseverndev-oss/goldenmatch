//! One JSON entry point over [`crate::ops`], so the native and wasm bindings
//! are each a one-line shim and neither carries its own copy of the dispatch.
//! Manual operations are rare and small, so JSON is the calling convention
//! (design §5.3); the bulk resolve path stays on integer arrays.
//!
//! Request: an object with `"op"` and that operation's inputs. Response: the
//! operation's result, or `{"error": "<OpError code>"}`. A malformed request
//! is `{"error": "bad_request", "detail": "..."}`.

use crate::ops::{
    check_claim_lifecycle, check_merge, claim_plan, mediation_action, merge_components,
    open_conflicts, pair_verdict, split_moves, MergeEntity, OpError,
};
use serde_json::{json, Value};

fn err(e: OpError) -> Value {
    json!({ "error": e.code() })
}

fn bad(detail: &str) -> Value {
    json!({ "error": "bad_request", "detail": detail })
}

fn opt_str<'a>(v: &'a Value, key: &str) -> Option<&'a str> {
    v.get(key).and_then(Value::as_str)
}

fn strs(v: &Value, key: &str) -> Option<Vec<String>> {
    v.get(key)?
        .as_array()?
        .iter()
        .map(|x| x.as_str().map(str::to_owned))
        .collect()
}

fn opt_strs(v: &Value, key: &str) -> Option<Vec<Option<String>>> {
    v.get(key)?
        .as_array()?
        .iter()
        .map(|x| match x {
            Value::Null => Some(None),
            Value::String(s) => Some(Some(s.clone())),
            _ => None,
        })
        .collect()
}

fn tuples(v: &Value, key: &str, width: usize) -> Option<Vec<Vec<String>>> {
    v.get(key)?
        .as_array()?
        .iter()
        .map(|row| {
            let row = row.as_array()?;
            if row.len() != width {
                return None;
            }
            row.iter().map(|x| x.as_str().map(str::to_owned)).collect()
        })
        .collect()
}

fn ok_or_err(r: Result<(), OpError>) -> Value {
    match r {
        Ok(()) => json!({ "ok": true }),
        Err(e) => err(e),
    }
}

/// Run one manual operation described by `request` (a JSON string).
pub fn manual_op(request: &str) -> String {
    let v: Value = match serde_json::from_str(request) {
        Ok(v) => v,
        Err(e) => return bad(&e.to_string()).to_string(),
    };
    run(&v).to_string()
}

fn run(v: &Value) -> Value {
    let Some(op) = opt_str(v, "op") else {
        return bad("missing op");
    };
    match op {
        "merge" => ok_or_err(check_merge(
            opt_str(v, "keep_status"),
            opt_str(v, "absorb_status"),
        )),
        "split" => {
            let (Some(entity), Some(rids), Some(owners)) = (
                opt_str(v, "entity"),
                strs(v, "record_ids"),
                opt_strs(v, "owners"),
            ) else {
                return bad("split needs entity, record_ids, owners");
            };
            if owners.len() != rids.len() {
                return bad("owners must match record_ids");
            }
            let exists = v
                .get("entity_exists")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let rids: Vec<&str> = rids.iter().map(String::as_str).collect();
            let owners: Vec<Option<&str>> = owners.iter().map(Option::as_deref).collect();
            match split_moves(entity, exists, &rids, &owners) {
                Ok(moves) => json!({ "moves": moves }),
                Err(e) => err(e),
            }
        }
        "claim" => {
            let Some(target) = opt_str(v, "target") else {
                return bad("claim needs target");
            };
            let exists = v
                .get("record_exists")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let owner = exists.then(|| opt_str(v, "record_owner"));
            match claim_plan(target, opt_str(v, "target_status"), owner) {
                Ok(p) => json!({ "moved": p.moved, "notify_previous": p.notify_previous }),
                Err(e) => err(e),
            }
        }
        "lifecycle" => ok_or_err(check_claim_lifecycle(
            opt_str(v, "status"),
            v.get("previous_claim_found").and_then(Value::as_bool),
        )),
        "mediate" => {
            let Some(res) = opt_str(v, "resolution") else {
                return bad("mediate needs resolution");
            };
            let flag = |k: &str| v.get(k).and_then(Value::as_bool).unwrap_or(false);
            match mediation_action(
                res,
                flag("apply"),
                flag("entity_known"),
                flag("record_b_in_entity"),
            ) {
                Ok((r, split)) => json!({ "resolution": r.as_str(), "split": split }),
                Err(e) => err(e),
            }
        }
        "conflicts" | "pair_verdict" => {
            let Some(verdicts) = tuples(v, "verdicts", 3) else {
                return bad("needs verdicts as [a, b, resolution] rows");
            };
            let verdicts: Vec<(&str, &str, &str)> = verdicts
                .iter()
                .map(|r| (r[0].as_str(), r[1].as_str(), r[2].as_str()))
                .collect();
            if op == "pair_verdict" {
                let (Some(a), Some(b)) = (opt_str(v, "a"), opt_str(v, "b")) else {
                    return bad("pair_verdict needs a, b");
                };
                return json!({ "resolution": pair_verdict(a, b, &verdicts).map(|r| r.as_str()) });
            }
            let Some(conflicts) = tuples(v, "conflicts", 2) else {
                return bad("needs conflicts as [a, b] rows");
            };
            let conflicts: Vec<(&str, &str)> = conflicts
                .iter()
                .map(|r| (r[0].as_str(), r[1].as_str()))
                .collect();
            let include = v
                .get("include_deferred")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let (items, s) = open_conflicts(&conflicts, &verdicts, include);
            json!({
                "items": items.iter().map(|i| json!({ "index": i.index, "deferred": i.deferred })).collect::<Vec<_>>(),
                "summary": {
                    "total": s.total, "open": s.open, "deferred": s.deferred,
                    "resolved_same": s.resolved_same, "resolved_distinct": s.resolved_distinct,
                },
            })
        }
        "merge_components" => {
            let Some(rows) = tuples(v, "entities", 3) else {
                return bad("needs entities as [id, created_at, first_record] rows");
            };
            let ents: Vec<MergeEntity> = rows
                .iter()
                .map(|r| MergeEntity {
                    id: &r[0],
                    created_at: &r[1],
                    first_record: &r[2],
                })
                .collect();
            let mut index = std::collections::HashMap::with_capacity(ents.len());
            for (i, e) in ents.iter().enumerate() {
                if index.insert(e.id, i).is_some() {
                    return bad("duplicate entity id");
                }
            }
            let Some(groups) = v.get("groups").and_then(Value::as_array) else {
                return bad("needs groups as lists of entity ids");
            };
            let mut idx_groups = Vec::with_capacity(groups.len());
            for g in groups {
                let Some(ids) = g.as_array() else {
                    return bad("needs groups as lists of entity ids");
                };
                let mut members = Vec::with_capacity(ids.len());
                for id in ids {
                    match id.as_str().and_then(|s| index.get(s)) {
                        Some(&i) => members.push(i),
                        None => return bad("group names an entity not in entities"),
                    }
                }
                idx_groups.push(members);
            }
            let (remap, n) = merge_components(&ents, &idx_groups);
            json!({
                "remap": remap.iter().map(|&(l, s)| json!([ents[l].id, ents[s].id])).collect::<Vec<_>>(),
                "groups": n,
            })
        }
        _ => bad("unknown op"),
    }
}

#[cfg(test)]
mod tests {
    use super::manual_op;
    use serde_json::{json, Value};

    fn call(req: Value) -> Value {
        serde_json::from_str(&manual_op(&req.to_string())).unwrap()
    }

    #[test]
    fn merge_components_over_json() {
        let out = call(json!({
            "op": "merge_components",
            "entities": [["a", "2026-01-02", "r5"], ["b", "2026-01-01", "r9"], ["c", "2026-01-02", "r1"]],
            "groups": [["a", "c"], ["c", "b"]],
        }));
        assert_eq!(out, json!({"remap": [["a", "b"], ["c", "b"]], "groups": 1}));
        assert_eq!(
            call(
                json!({"op": "merge_components", "entities": [["a", "", ""]], "groups": [["a", "z"]]})
            )["error"],
            json!("bad_request")
        );
        assert_eq!(
            call(
                json!({"op": "merge_components", "entities": [["a", "", ""], ["a", "", ""]], "groups": []})
            )["error"],
            json!("bad_request")
        );
    }

    #[test]
    fn dispatches_each_op() {
        assert_eq!(
            call(json!({"op": "merge", "keep_status": "active", "absorb_status": null})),
            json!({"error": "both_must_exist"})
        );
        assert_eq!(
            call(json!({"op": "split", "entity": "e", "entity_exists": true,
                               "record_ids": ["r1", "r2"], "owners": ["e", null]})),
            json!({"moves": [true, false]})
        );
        assert_eq!(
            call(
                json!({"op": "claim", "target": "e", "target_status": "active",
                               "record_exists": true, "record_owner": "f"})
            ),
            json!({"moved": true, "notify_previous": true})
        );
        assert_eq!(
            call(json!({"op": "lifecycle", "status": "active", "previous_claim_found": false})),
            json!({"error": "prior_claim_not_found"})
        );
        assert_eq!(
            call(
                json!({"op": "mediate", "resolution": "distinct", "apply": true,
                               "entity_known": true, "record_b_in_entity": true})
            ),
            json!({"resolution": "distinct", "split": true})
        );
        let out = call(
            json!({"op": "conflicts", "conflicts": [["a", "b"]], "verdicts": [], "include_deferred": true}),
        );
        assert_eq!(out["items"], json!([{"index": 0, "deferred": false}]));
        assert_eq!(
            call(
                json!({"op": "pair_verdict", "a": "b", "b": "a", "verdicts": [["a", "b", "same"]]})
            ),
            json!({"resolution": "same"})
        );
    }

    #[test]
    fn rejects_bad_requests() {
        assert_eq!(call(json!({"op": "nope"}))["error"], "bad_request");
        assert_eq!(
            call(json!({"op": "split", "entity": "e", "record_ids": ["r"], "owners": []}))["error"],
            "bad_request"
        );
        assert_eq!(
            serde_json::from_str::<Value>(&manual_op("{")).unwrap()["error"],
            "bad_request"
        );
    }
}
