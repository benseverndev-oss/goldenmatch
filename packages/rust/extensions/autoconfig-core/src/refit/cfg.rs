//! Read access to the host's config (its `model_dump(mode="json")` shape) and
//! the closed vocabulary of edits a refit rule can ask for.
//!
//! The core never builds a config object: it returns `Edit`s and the host
//! applies them with its own config model (`model_copy` in Python), so the
//! host's validators stay the single authority on what a valid config is. The
//! only edit the host's model can refuse is `MatchkeyTypeSwap` (the
//! probabilistic validator); the host then calls again with that rule in
//! `skip_rules`, which is exactly Python's "rule returned None, try the next".
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Python truthiness of a JSON value.
pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|x| x != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

pub fn arr(v: Option<&Value>) -> &[Value] {
    match v {
        Some(Value::Array(a)) => a.as_slice(),
        _ => &[],
    }
}

pub fn str_of<'a>(v: &'a Value, key: &str) -> Option<&'a str> {
    v.get(key).and_then(Value::as_str)
}

pub fn f64_of(v: &Value, key: &str) -> Option<f64> {
    v.get(key).and_then(Value::as_f64)
}

pub fn strings(v: Option<&Value>) -> Vec<String> {
    arr(v)
        .iter()
        .filter_map(|x| x.as_str().map(str::to_string))
        .collect()
}

/// `cfg.matchkeys or []` (top-level only).
pub fn matchkeys(cfg: &Value) -> &[Value] {
    arr(cfg.get("matchkeys"))
}

/// `cfg.get_matchkeys()`: top-level when non-empty, else `match_settings`.
pub fn get_matchkeys(cfg: &Value) -> &[Value] {
    let top = matchkeys(cfg);
    if !top.is_empty() {
        return top;
    }
    match cfg.get("match_settings") {
        Some(ms) if !ms.is_null() => arr(ms.get("matchkeys")),
        _ => &[],
    }
}

pub fn mk_type(mk: &Value) -> Option<&str> {
    str_of(mk, "type")
}

pub fn mk_name(mk: &Value) -> &str {
    str_of(mk, "name").unwrap_or("")
}

pub fn mk_fields(mk: &Value) -> &[Value] {
    arr(mk.get("fields"))
}

pub fn field_name(f: &Value) -> Option<&str> {
    str_of(f, "field")
}

pub fn field_scorer(f: &Value) -> Option<&str> {
    str_of(f, "scorer")
}

/// `_first_weighted_mk`: index into the top-level matchkeys.
pub fn first_weighted_mk(cfg: &Value) -> Option<(usize, &Value)> {
    matchkeys(cfg)
        .iter()
        .enumerate()
        .find(|(_, mk)| mk_type(mk) == Some("weighted"))
}

pub fn blocking(cfg: &Value) -> Option<&Value> {
    match cfg.get("blocking") {
        Some(b) if !b.is_null() => Some(b),
        _ => None,
    }
}

pub fn strategy(b: &Value) -> &str {
    str_of(b, "strategy").unwrap_or("static")
}

pub fn keys(b: &Value) -> &[Value] {
    arr(b.get("keys"))
}

pub fn passes(b: &Value) -> &[Value] {
    arr(b.get("passes"))
}

pub fn key_fields(k: &Value) -> Vec<String> {
    strings(k.get("fields"))
}

pub fn key_transforms(k: &Value) -> Vec<String> {
    strings(k.get("transforms"))
}

/// `_near_dup_locked` (#1082).
pub fn near_dup_locked(cfg: &Value) -> bool {
    blocking(cfg).is_some_and(|b| matches!(strategy(b), "lsh" | "simhash"))
}

/// `_existing_blocking_fields`: keys + passes, as an insertion-ordered set.
pub fn existing_blocking_fields(cfg: &Value) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    if let Some(b) = blocking(cfg) {
        for k in keys(b).iter().chain(passes(b).iter()) {
            for f in key_fields(k) {
                if !out.contains(&f) {
                    out.push(f);
                }
            }
        }
    }
    out
}

/// Which existing list a reused blocking key comes from.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum KeyRef {
    /// `blocking.keys[i]`, reused as-is.
    Keys(usize),
    /// `blocking.passes[i]`, reused as-is.
    Passes(usize),
    /// A new `BlockingKeyConfig(fields=..., transforms=...)`.
    New {
        fields: Vec<String>,
        transforms: Vec<String>,
    },
}

/// `BlockingConfig.resolved_keys()` as references into the existing lists.
pub fn resolved_key_refs(b: &Value) -> Vec<KeyRef> {
    let (k, p) = (keys(b), passes(b));
    let use_passes = if strategy(b) == "multi_pass" {
        !p.is_empty()
    } else {
        k.is_empty() && !p.is_empty()
    };
    if use_passes {
        (0..p.len()).map(KeyRef::Passes).collect()
    } else {
        (0..k.len()).map(KeyRef::Keys).collect()
    }
}

pub fn key_refs(b: &Value) -> Vec<KeyRef> {
    (0..keys(b).len()).map(KeyRef::Keys).collect()
}

/// One config change. Applied by the host, in order, as one `model_copy`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum Edit {
    /// `blocking.model_copy(update={...})` with the fields that are `Some`.
    Blocking {
        #[serde(skip_serializing_if = "Option::is_none")]
        strategy: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        keys: Option<Vec<KeyRef>>,
        #[serde(skip_serializing_if = "Option::is_none")]
        passes: Option<Vec<KeyRef>>,
    },
    /// `cfg.matchkeys[index].threshold = threshold`.
    MatchkeyThreshold { index: usize, threshold: f64 },
    /// `_with_lower_threshold`: `get_matchkeys()[0]` gets the threshold and
    /// the result is written to top-level `matchkeys`.
    PrimaryThreshold { threshold: f64 },
    /// `cfg.matchkeys[index].fields = [fields[i] for i in keep]`.
    MatchkeyFields { index: usize, keep: Vec<usize> },
    /// `cfg.matchkeys[index].fields[i].scorer = scorer` for each i.
    FieldScorer {
        index: usize,
        fields: Vec<usize>,
        scorer: String,
    },
    /// Remove `cfg.matchkeys[i]` for each i.
    DropMatchkeys { indices: Vec<usize> },
    /// `cluster.split_weak_bridges = True` (a default `ClusterConfig` if none).
    SplitWeakBridges,
    /// `standardization.rules[column] = rules` (a new `StandardizationConfig`).
    AddStandardization { column: String, rules: Vec<String> },
    /// `MatchkeyTypeSwap(matchkey=name, target_type=...).apply(cfg)`.
    MatchkeyTypeSwap { name: String, target_type: String },
}

fn key_json(b: &Value, r: &KeyRef, key_defaults: &Value) -> Value {
    match r {
        KeyRef::Keys(i) => keys(b).get(*i).cloned().unwrap_or(Value::Null),
        KeyRef::Passes(i) => passes(b).get(*i).cloned().unwrap_or(Value::Null),
        KeyRef::New { fields, transforms } => {
            let mut obj = match key_defaults {
                Value::Object(m) => m.clone(),
                _ => serde_json::Map::new(),
            };
            obj.insert("fields".into(), serde_json::json!(fields));
            obj.insert("transforms".into(), serde_json::json!(transforms));
            Value::Object(obj)
        }
    }
}

/// Would `edits` leave the config equal to `cfg` (Python's `new_config ==
/// current` bug guard)? Every rule except `blocking_singleton_trap` already
/// guarantees a change by its own preconditions; that one can re-propose the
/// blocking it is already on, so blocking edits are compared field by field,
/// with new keys built from the host's `BlockingKeyConfig` defaults.
pub fn edits_are_noop(cfg: &Value, edits: &[Edit], key_defaults: &Value) -> bool {
    let Some(b) = blocking(cfg) else {
        return false;
    };
    for e in edits {
        let Edit::Blocking {
            strategy: s,
            keys: k,
            passes: p,
        } = e
        else {
            return false;
        };
        if let Some(s) = s {
            if s != strategy(b) {
                return false;
            }
        }
        if let Some(k) = k {
            let new: Vec<Value> = k.iter().map(|r| key_json(b, r, key_defaults)).collect();
            if new.as_slice() != keys(b) {
                return false;
            }
        }
        if let Some(p) = p {
            let new: Vec<Value> = p.iter().map(|r| key_json(b, r, key_defaults)).collect();
            let cur = b.get("passes");
            let same = match cur {
                Some(Value::Array(a)) => a == &new,
                // `passes=None` never equals a list, even an empty one.
                _ => false,
            };
            if !same {
                return false;
            }
        }
    }
    true
}
