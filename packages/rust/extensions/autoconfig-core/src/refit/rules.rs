//! The controller's refit rules (`autoconfig_rules.py::DEFAULT_RULES`).
//!
//! Each rule is a pure function of (profile, config, history, indicators) and
//! returns a `Proposal` (edits + the audit-trail decision) or `None`. The text
//! of every rationale is rendered exactly as the Python f-string does, because
//! the oscillation guard compares it and it is user-visible.
//!
//! Two indicators are lazy in Python (`IndicatorContext.full_pop_matchkey_hits`
//! and `.cross_blocking_overlap`): they scan the frame and are memoized per
//! run. The host measures, the core decides, so a rule that reaches one the
//! host has not supplied returns `Err(Need)` and the host calls again with it.
use indexmap::IndexMap;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use super::cfg::*;
use super::profile::{
    ClusterProfile, ComplexityProfile, Health, CAP_SATURATION_FRACTION, GIANT_CLUSTER_FRACTION,
};
use super::pyfmt::{fixed, float_repr, percent0, round2, str_list_repr, str_repr, thousands};
use crate::classify::{classify_by_name, ColType};

// ---------------------------------------------------------------------------
// Inputs
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct ColumnPrior {
    pub identity_score: f64,
    pub corruption_score: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OverlapEntry {
    pub a: String,
    pub b: String,
    pub value: Option<f64>,
}

/// `IndicatorContext`, as host-measured values.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct Indicators {
    pub column_priors: IndexMap<String, ColumnPrior>,
    pub is_sparse: bool,
    pub estimated_n_true_pairs: i64,
    /// `ctx._df.columns`; `None` when the context carries no frame.
    pub df_columns: Option<Vec<String>>,
    /// Rules already marked fired this run (`ctx._fired`).
    pub fired: Vec<String>,
    /// Measured `full_pop_matchkey_hits(col)`; a present key with `null` is a
    /// measured None (fast mode). An absent key is not measured yet.
    pub full_pop_matchkey_hits: IndexMap<String, Option<i64>>,
    /// Measured `cross_blocking_overlap(a, b)`, keyed by the sorted pair.
    pub cross_blocking_overlap: Vec<OverlapEntry>,
}

impl Indicators {
    fn overlap(&self, a: &str, b: &str) -> Result<Option<f64>, Need> {
        let (lo, hi) = if a <= b { (a, b) } else { (b, a) };
        self.cross_blocking_overlap
            .iter()
            .find(|e| e.a == lo && e.b == hi)
            .map(|e| e.value)
            .ok_or_else(|| Need {
                indicator: "cross_blocking_overlap".into(),
                args: vec![lo.to_string(), hi.to_string()],
            })
    }

    fn full_pop_hits(&self, col: &str) -> Result<Option<i64>, Need> {
        self.full_pop_matchkey_hits
            .get(col)
            .copied()
            .ok_or_else(|| Need {
                indicator: "full_pop_matchkey_hits".into(),
                args: vec![col.to_string()],
            })
    }
}

/// A prior controller decision, as the rules read it.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct DecisionIn {
    pub rule_name: String,
    pub rationale: String,
    pub predicts: Option<String>,
    pub predicts_direction: Option<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct HistoryEntryIn {
    pub profile: ComplexityProfile,
    pub decision: Option<DecisionIn>,
}

/// A lazy indicator the host must measure before the call can finish.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Need {
    pub indicator: String,
    pub args: Vec<String>,
}

/// What a rule asks for.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Proposal {
    pub rule_name: String,
    pub rationale: String,
    pub config_diff: Value,
    pub predicts: Option<String>,
    pub predicts_direction: String,
    pub expand_sample: Option<f64>,
    pub edits: Vec<Edit>,
}

impl Proposal {
    fn new(rule: &str, rationale: String, config_diff: Value, edits: Vec<Edit>) -> Self {
        Self {
            rule_name: rule.into(),
            rationale,
            config_diff,
            predicts: None,
            predicts_direction: "up".into(),
            expand_sample: None,
            edits,
        }
    }
    fn predicting(mut self, metric: &str, direction: &str) -> Self {
        self.predicts = Some(metric.into());
        self.predicts_direction = direction.into();
        self
    }
}

pub struct RuleInput<'a> {
    pub profile: &'a ComplexityProfile,
    pub health: Health,
    pub cfg: &'a Value,
    pub history: &'a [HistoryEntryIn],
    pub ctx: Option<&'a Indicators>,
}

pub type RuleResult = Result<Option<Proposal>, Need>;

pub struct RuleDef {
    pub name: &'static str,
    pub targets: &'static [&'static str],
    pub run: fn(&RuleInput, &mut Vec<String>) -> RuleResult,
}

/// `DEFAULT_RULES`, in order.
pub const DEFAULT_RULES: &[RuleDef] = &[
    RuleDef {
        name: "blocking_field_null_heavy",
        targets: &["blocking_no_blocks"],
        run: rule_blocking_field_null_heavy,
    },
    RuleDef {
        name: "blocking_singleton_trap",
        targets: &["scoring_no_candidates"],
        run: rule_blocking_singleton_trap,
    },
    RuleDef {
        name: "blocking_key_swap",
        targets: &["scoring_nothing_above_threshold"],
        run: rule_blocking_key_swap,
    },
    RuleDef {
        name: "blocking_adaptive_on_p99_outlier",
        targets: &["blocking_skewed"],
        run: rule_blocking_adaptive_on_p99_outlier,
    },
    RuleDef {
        name: "blocking_too_coarse",
        targets: &["blocking_skewed", "blocking_too_coarse"],
        run: rule_blocking_too_coarse,
    },
    RuleDef {
        name: "uniform_heavy_blocking",
        targets: &["blocking_too_coarse"],
        run: rule_uniform_heavy_blocking,
    },
    RuleDef {
        name: "corruption_normalize",
        targets: &["scoring_nothing_above_threshold"],
        run: rule_corruption_normalize,
    },
    RuleDef {
        name: "unimodal_scoring",
        targets: &["scoring_unimodal"],
        run: rule_unimodal_scoring,
    },
    RuleDef {
        name: "low_reduction_ratio",
        targets: &["blocking_too_coarse"],
        run: rule_low_reduction_ratio,
    },
    RuleDef {
        name: "cross_blocking_disagreement",
        targets: &["scoring_no_candidates"],
        run: rule_cross_blocking_disagreement,
    },
    RuleDef {
        name: "cluster_giant",
        targets: &["cluster_giant"],
        run: rule_cluster_giant,
    },
    RuleDef {
        name: "low_transitivity",
        targets: &["cluster_low_transitivity"],
        run: rule_low_transitivity,
    },
    RuleDef {
        name: "no_matches",
        targets: &["scoring_nothing_above_threshold"],
        run: rule_no_matches,
    },
    RuleDef {
        name: "matchkey_collapsed_field",
        targets: &["matchkey_collapsed_field"],
        run: rule_matchkey_collapsed_field,
    },
    RuleDef {
        name: "matchkey_demote_high_cardinality_field",
        targets: &["blocking_no_blocks"],
        run: rule_matchkey_demote_high_cardinality_field,
    },
    RuleDef {
        name: "select_probabilistic_matchkey",
        targets: &["scoring_nothing_above_threshold"],
        run: rule_select_probabilistic_matchkey,
    },
    RuleDef {
        name: "recall_gap_suspected",
        targets: &["scoring_no_candidates"],
        run: rule_recall_gap_suspected,
    },
    RuleDef {
        name: "precision_anchor_threshold_raise",
        targets: &["scoring_unimodal"],
        run: rule_precision_anchor_threshold_raise,
    },
    RuleDef {
        name: "sparse_match_expand",
        targets: &["scoring_no_candidates"],
        run: rule_sparse_match_expand,
    },
];

// ---------------------------------------------------------------------------
// History guard
// ---------------------------------------------------------------------------

/// `rule_effect_was_negative`: did `rule_name`'s own last action fail to move
/// what it predicted? False when it never fired, predicted nothing, or the
/// metric is unreadable (absence of evidence is not evidence of failure).
pub fn rule_effect_was_negative(history: &[HistoryEntryIn], rule_name: &str, margin: f64) -> bool {
    let Some(last) = history.last() else {
        return false;
    };
    for entry in history.iter().rev() {
        let Some(d) = &entry.decision else { continue };
        if d.rule_name != rule_name {
            continue;
        }
        let Some(metric) = d.predicts.as_deref().filter(|m| !m.is_empty()) else {
            return false;
        };
        let (Some(before), Some(after)) = (
            entry.profile.read_metric(metric),
            last.profile.read_metric(metric),
        ) else {
            return false;
        };
        return if d.predicts_direction.as_deref() == Some("down") {
            after >= before - margin
        } else {
            after <= before + margin
        };
    }
    false
}

// ---------------------------------------------------------------------------
// Helpers shared by several rules
// ---------------------------------------------------------------------------

const THRESHOLD_FLOOR: f64 = 0.5;

fn default_normalize_rules(col: &str) -> Vec<String> {
    let v: &[&str] = match col {
        "email" => &["email", "strip"],
        "phone" => &["phone"],
        "first_name" | "last_name" => &["strip", "name_lower"],
        _ => &["strip"],
    };
    v.iter().map(|s| s.to_string()).collect()
}

/// `_with_lower_threshold`: `None` when unchanged.
fn with_lower_threshold(cfg: &Value, delta: f64) -> Option<(Vec<Edit>, String)> {
    let primary = get_matchkeys(cfg).first()?;
    let t = f64_of(primary, "threshold")?;
    let new_t = round2(t - delta);
    if new_t < THRESHOLD_FLOOR {
        return None;
    }
    Some((
        vec![Edit::PrimaryThreshold { threshold: new_t }],
        format!("lowered threshold to {}", float_repr(new_t)),
    ))
}

/// `_with_normalize_standardization`: `None` when the column already has one.
fn with_normalize_standardization(cfg: &Value, col: &str) -> Option<(Vec<Edit>, String)> {
    let has = cfg
        .get("standardization")
        .filter(|s| !s.is_null())
        .and_then(|s| s.get("rules"))
        .and_then(Value::as_object)
        .is_some_and(|r| r.contains_key(col));
    if has {
        return None;
    }
    let rules = default_normalize_rules(col);
    let rationale = format!(
        "added normalize_standardization({col}={})",
        str_list_repr(&rules)
    );
    Some((
        vec![Edit::AddStandardization {
            column: col.into(),
            rules,
        }],
        rationale,
    ))
}

/// `_orthogonal_key`: the first unused, non-derived column (keys only).
fn orthogonal_key(cfg: &Value, df_columns: &[String]) -> Option<String> {
    let b = blocking(cfg)?;
    let used: Vec<String> = keys(b).iter().flat_map(key_fields).collect();
    df_columns
        .iter()
        .find(|c| !used.contains(c) && !c.starts_with("__"))
        .cloned()
}

/// `_with_multi_pass(cfg, BlockingKeyConfig([col], ["lowercase"]))`.
fn with_multi_pass(cfg: &Value, col: &str) -> Option<(Vec<Edit>, String)> {
    let b = blocking(cfg)?;
    let add = vec![col.to_string()];
    if keys(b).iter().any(|k| key_fields(k) == add) {
        return None;
    }
    let mut refs = key_refs(b);
    refs.push(KeyRef::New {
        fields: add.clone(),
        transforms: vec!["lowercase".into()],
    });
    Some((
        vec![Edit::Blocking {
            strategy: Some("multi_pass".into()),
            keys: Some(refs.clone()),
            passes: Some(refs),
        }],
        format!("added multi_pass({})", str_list_repr(&add)),
    ))
}

/// `_blocking_recovery_target`: surname soundex for names, else first_token.
fn blocking_recovery_target(
    mk: &Value,
    profile: &ComplexityProfile,
) -> Option<(String, Vec<String>)> {
    let mut text_fallback: Option<String> = None;
    let mut name_fields: Vec<String> = Vec::new();
    for f in mk_fields(mk) {
        let Some(name) = field_name(f) else { continue };
        if classify_by_name(name) == Some(ColType::Name) {
            name_fields.push(name.to_string());
        } else if text_fallback.is_none() {
            let ct = profile
                .data
                .column_types
                .get(name)
                .map(String::as_str)
                .unwrap_or("unknown");
            if ct == "text" || ct == "name" {
                text_fallback = Some(name.to_string());
            }
        }
    }
    if !name_fields.is_empty() {
        let surname = name_fields
            .iter()
            .find(|n| {
                let l = n.to_lowercase();
                l.contains("last") || l.contains("surname")
            })
            .cloned();
        return Some((
            surname.unwrap_or_else(|| name_fields[0].clone()),
            vec!["lowercase".into(), "soundex".into()],
        ));
    }
    text_fallback.map(|t| (t, vec!["lowercase".into(), "first_token".into()]))
}

fn blocking_col(cfg: &Value) -> Option<String> {
    let b = blocking(cfg)?;
    let first = keys(b).first()?;
    key_fields(first).into_iter().next()
}

// ---------------------------------------------------------------------------
// The rules, in DEFAULT_RULES order
// ---------------------------------------------------------------------------

fn rule_blocking_field_null_heavy(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    if near_dup_locked(i.cfg) {
        return Ok(None);
    }
    let Some(b) = blocking(i.cfg) else {
        return Ok(None);
    };
    if keys(b).is_empty() {
        return Ok(None);
    }
    if strategy(b) == "multi_pass" && passes(b).len() > 1 {
        return Ok(None);
    }
    if keys(b).len() > 1 {
        return Ok(None);
    }
    let Some(primary) = key_fields(&keys(b)[0]).into_iter().next() else {
        return Ok(None);
    };
    let d = &i.profile.data;
    let null_rate = d.null_rate.get(&primary).copied().unwrap_or(0.0);
    if null_rate <= 0.10 {
        return Ok(None);
    }
    let used = existing_blocking_fields(i.cfg);
    let mut cands: Vec<(&String, f64)> = d
        .cardinality_ratio
        .keys()
        .filter(|c| !used.contains(c))
        .filter(|c| d.null_rate.get(*c).copied().unwrap_or(1.0) < 0.05)
        .filter(|c| {
            let r = d.cardinality_ratio.get(*c).copied().unwrap_or(0.0);
            (0.05..=0.95).contains(&r)
        })
        .map(|c| (c, d.cardinality_ratio.get(c).copied().unwrap_or(0.0)))
        .collect();
    cands.sort_by(|a, b| {
        (-a.1)
            .partial_cmp(&-b.1)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    let Some((second, _)) = cands.first() else {
        return Ok(None);
    };
    let second = second.to_string();
    let mut refs = key_refs(b);
    refs.push(KeyRef::New {
        fields: vec![second.clone()],
        transforms: vec!["lowercase".into()],
    });
    Ok(Some(Proposal::new(
        "blocking_field_null_heavy",
        format!(
            "blocking field {} has null_rate={} > 0.10; adding multi-pass on low-null alternate {}",
            str_repr(&primary),
            fixed(null_rate, 2),
            str_repr(&second)
        ),
        json!({"blocking.strategy": "multi_pass", "blocking.passes[+]": [second]}),
        vec![Edit::Blocking {
            strategy: Some("multi_pass".into()),
            keys: None,
            passes: Some(refs),
        }],
    )))
}

fn rule_blocking_singleton_trap(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    if near_dup_locked(i.cfg) {
        return Ok(None);
    }
    let (bp, sp) = (&i.profile.blocking, &i.profile.scoring);
    if !sp.candidates_counted || sp.candidates_compared > 0 || bp.n_blocks == 0 {
        return Ok(None);
    }
    if blocking(i.cfg).is_none() {
        return Ok(None);
    }
    let Some((_, mk)) = first_weighted_mk(i.cfg) else {
        return Ok(None);
    };
    let Some((target, transforms)) = blocking_recovery_target(mk, i.profile) else {
        return Ok(None);
    };
    let last = transforms.last().cloned().unwrap_or_default();
    Ok(Some(Proposal::new(
        "blocking_singleton_trap",
        format!(
            "candidates_compared=0 with n_blocks={}; singletons={}/{} ({}); switching blocking to {}({})",
            bp.n_blocks,
            bp.singleton_block_count,
            bp.n_blocks,
            percent0(bp.singleton_block_count as f64 / bp.n_blocks as f64),
            last,
            str_repr(&target)
        ),
        json!({"blocking.keys[0].fields": [target], "blocking.keys[0].transforms": transforms}),
        vec![Edit::Blocking {
            strategy: Some("static".into()),
            keys: Some(vec![KeyRef::New {
                fields: vec![target],
                transforms,
            }]),
            passes: None,
        }],
    )))
}

fn rule_blocking_key_swap(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    if near_dup_locked(i.cfg) {
        return Ok(None);
    }
    let sp = &i.profile.scoring;
    if sp.candidates_compared == 0 || sp.mass_above_threshold > 0.0 {
        return Ok(None);
    }
    let n_decisions = i.history.iter().filter(|e| e.decision.is_some()).count();
    if n_decisions == 0 {
        return Ok(None);
    }
    let Some(b) = blocking(i.cfg) else {
        return Ok(None);
    };
    if let (Some(ctx), false) = (i.ctx, keys(b).is_empty()) {
        if let Some(col) = blocking_col(i.cfg) {
            if let Some(cp) = ctx.column_priors.get(&col) {
                if cp.identity_score >= 0.8 {
                    if let Some(hits) = ctx.full_pop_hits(&col)? {
                        if hits > 0 {
                            return Ok(None);
                        }
                    }
                }
            }
        }
    }
    let Some((_, wmk)) = first_weighted_mk(i.cfg) else {
        return Ok(None);
    };
    let Some((target, transforms)) = blocking_recovery_target(wmk, i.profile) else {
        return Ok(None);
    };
    let last = transforms.last().cloned().unwrap_or_default();
    if let Some(first) = keys(b).first() {
        if key_fields(first) == vec![target.clone()] && key_transforms(first).contains(&last) {
            return Ok(None);
        }
    }
    let mut dropped_idx = Vec::new();
    let mut dropped_names = Vec::new();
    for (idx, mk) in matchkeys(i.cfg).iter().enumerate() {
        if mk_type(mk) == Some("exact") && !mk_fields(mk).is_empty() {
            let names: Vec<&str> = mk_fields(mk).iter().filter_map(field_name).collect();
            if !names.is_empty() && names.iter().all(|n| n.starts_with("__")) {
                dropped_idx.push(idx);
                dropped_names.push(mk_name(mk).to_string());
            }
        }
    }
    let mut rationale = format!(
        "after {} prior decision(s), candidates_compared={} but mass_above_threshold={}; swapping blocking to {}({})",
        n_decisions,
        sp.candidates_compared,
        float_repr(sp.mass_above_threshold),
        last,
        str_repr(&target)
    );
    let mut diff = json!({
        "blocking.keys[0].fields": [target],
        "blocking.keys[0].transforms": transforms,
    });
    let mut edits = vec![Edit::Blocking {
        strategy: Some("static".into()),
        keys: Some(vec![KeyRef::New {
            fields: vec![target],
            transforms,
        }]),
        passes: None,
    }];
    if !dropped_names.is_empty() {
        rationale.push_str(&format!(
            "; dropped {} stale derived-column exact matchkey(s): {}",
            dropped_names.len(),
            str_list_repr(&dropped_names)
        ));
        diff["matchkeys.dropped"] = json!(dropped_names);
        edits.push(Edit::DropMatchkeys {
            indices: dropped_idx,
        });
    }
    Ok(Some(Proposal::new(
        "blocking_key_swap",
        rationale,
        diff,
        edits,
    )))
}

fn rule_blocking_adaptive_on_p99_outlier(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    if near_dup_locked(i.cfg) {
        return Ok(None);
    }
    let Some(b) = blocking(i.cfg) else {
        return Ok(None);
    };
    if strategy(b) != "static" || keys(b).is_empty() {
        return Ok(None);
    }
    let bp = &i.profile.blocking;
    if bp.block_sizes_p50 == 0 || bp.block_sizes_p99 < 1000 {
        return Ok(None);
    }
    if bp.block_sizes_p99 <= 10 * bp.block_sizes_p50 {
        return Ok(None);
    }
    Ok(Some(Proposal::new(
        "blocking_adaptive_on_p99_outlier",
        format!(
            "block_sizes p99={} >> p50={}; promoting strategy=static -> adaptive so oversized blocks are recursively sub-partitioned at runtime instead of swapping keys",
            bp.block_sizes_p99, bp.block_sizes_p50
        ),
        json!({"blocking.strategy": "adaptive"}),
        vec![Edit::Blocking {
            strategy: Some("adaptive".into()),
            keys: None,
            passes: None,
        }],
    )))
}

fn rule_blocking_too_coarse(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    if near_dup_locked(i.cfg) {
        return Ok(None);
    }
    let bp = &i.profile.blocking;
    let n_rows = i.profile.data.n_rows;
    if bp.n_blocks == 0 || n_rows == 0 {
        return Ok(None);
    }
    let avg = n_rows as f64 / bp.n_blocks as f64;
    if bp.block_sizes_p99 as f64 <= 10.0 * avg {
        return Ok(None);
    }
    if blocking(i.cfg).is_none() {
        return Ok(None);
    }
    let used = existing_blocking_fields(i.cfg);
    let Some((col, ratio)) = i
        .profile
        .data
        .cardinality_ratio
        .iter()
        .find(|(c, r)| (0.01..=0.95).contains(*r) && !used.contains(c))
    else {
        return Ok(None);
    };
    Ok(Some(Proposal::new(
        "blocking_too_coarse",
        format!(
            "block_sizes_p99={} > 10 * avg ({}); trying more selective key '{}' (cardinality {})",
            bp.block_sizes_p99,
            fixed(10.0 * avg, 0),
            col,
            fixed(*ratio, 2)
        ),
        json!({"blocking.keys[0].fields": [col]}),
        vec![Edit::Blocking {
            strategy: None,
            keys: Some(vec![KeyRef::New {
                fields: vec![col.clone()],
                transforms: vec!["lowercase".into()],
            }]),
            passes: None,
        }],
    )))
}

fn rule_uniform_heavy_blocking(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    if near_dup_locked(i.cfg) {
        return Ok(None);
    }
    let (bp, sp, dp) = (&i.profile.blocking, &i.profile.scoring, &i.profile.data);
    let n_rows = dp.n_rows;
    if bp.n_blocks == 0 || n_rows == 0 {
        return Ok(None);
    }
    let avg = n_rows as f64 / bp.n_blocks as f64;
    if avg < 30.0
        || sp.candidates_compared < n_rows
        || sp.mass_above_threshold < 0.5
        || sp.mass_in_borderline < 0.5
    {
        return Ok(None);
    }
    if blocking(i.cfg).is_none() {
        return Ok(None);
    }
    let used = existing_blocking_fields(i.cfg);
    let prio = |t: &str| match t {
        "email" => Some(0),
        "name" => Some(1),
        "text" => Some(2),
        "id-like" => Some(3),
        _ => None,
    };
    let mut cands: Vec<(i32, f64, String, String)> = Vec::new();
    for (col, ratio) in &dp.cardinality_ratio {
        if used.contains(col) || !(0.3..=0.95).contains(ratio) {
            continue;
        }
        let ct = dp
            .column_types
            .get(col)
            .cloned()
            .unwrap_or_else(|| "unknown".into());
        if let Some(p) = prio(&ct) {
            cands.push((p, -ratio, col.clone(), ct));
        }
    }
    cands.sort_by(|a, b| {
        a.0.cmp(&b.0)
            .then(a.1.partial_cmp(&b.1).unwrap_or(std::cmp::Ordering::Equal))
            .then(a.2.cmp(&b.2))
            .then(a.3.cmp(&b.3))
    });
    let Some((_, _, new_field, new_type)) = cands.into_iter().next() else {
        return Ok(None);
    };
    let card = dp.cardinality_ratio.get(&new_field).copied().unwrap_or(0.0);
    Ok(Some(Proposal::new(
        "uniform_heavy_blocking",
        format!(
            "avg_block_size={} (uniform-heavy: p99/avg ratio low) with mass_above={} and mass_borderline={} \u{2014} blocking creates ambiguous candidates. Switching to {} ({}, cardinality {})",
            fixed(avg, 1),
            fixed(sp.mass_above_threshold, 2),
            fixed(sp.mass_in_borderline, 2),
            str_repr(&new_field),
            new_type,
            fixed(card, 2)
        ),
        json!({"blocking.strategy": "static", "blocking.keys[0].fields": [new_field]}),
        vec![Edit::Blocking {
            strategy: Some("static".into()),
            keys: Some(vec![KeyRef::New {
                fields: vec![new_field],
                transforms: vec!["lowercase".into(), "strip".into()],
            }]),
            passes: Some(vec![]),
        }],
    )))
}

fn rule_corruption_normalize(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    let Some(ctx) = i.ctx else { return Ok(None) };
    if i.health == Health::Green {
        return Ok(None);
    }
    let Some(b) = blocking(i.cfg) else {
        return Ok(None);
    };
    if keys(b).is_empty() {
        return Ok(None);
    }
    let Some(col) = blocking_col(i.cfg) else {
        return Ok(None);
    };
    let Some(cp) = ctx.column_priors.get(&col) else {
        return Ok(None);
    };
    if cp.corruption_score <= 0.4 || cp.identity_score <= 0.6 {
        return Ok(None);
    }
    let Some((edits, rationale)) = with_normalize_standardization(i.cfg, &col) else {
        return Ok(None);
    };
    Ok(Some(Proposal::new(
        "corruption_normalize",
        rationale,
        json!({}),
        edits,
    )))
}

fn rule_unimodal_scoring(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    let sp = &i.profile.scoring;
    if sp.dip_statistic >= 0.01 || sp.n_pairs_scored == 0 {
        return Ok(None);
    }
    let Some((idx, mk)) = first_weighted_mk(i.cfg) else {
        return Ok(None);
    };
    let names: Vec<&str> = mk_fields(mk).iter().filter_map(field_name).collect();
    let mut sorted: Vec<(&String, f64)> = i
        .profile
        .matchkey
        .per_field
        .iter()
        .filter(|(n, _)| names.contains(&n.as_str()))
        .map(|(n, fs)| (n, fs.post_transform_cardinality_ratio))
        .collect();
    sorted.sort_by(|a, b| {
        (-a.1)
            .partial_cmp(&-b.1)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    let Some((target, _)) = sorted.first() else {
        return Ok(None);
    };
    let target = target.to_string();
    let changed: Vec<usize> = mk_fields(mk)
        .iter()
        .enumerate()
        .filter(|(_, f)| {
            field_name(f) == Some(target.as_str()) && field_scorer(f) != Some("ensemble")
        })
        .map(|(j, _)| j)
        .collect();
    if changed.is_empty() {
        return Ok(None);
    }
    let mut diff = serde_json::Map::new();
    diff.insert(
        format!("matchkeys[].fields[{target}].scorer"),
        json!("ensemble"),
    );
    Ok(Some(Proposal::new(
        "unimodal_scoring",
        format!(
            "dip_statistic={} < 0.01; swapping scorer on '{}' to ensemble",
            fixed(sp.dip_statistic, 4),
            target
        ),
        Value::Object(diff),
        vec![Edit::FieldScorer {
            index: idx,
            fields: changed,
            scorer: "ensemble".into(),
        }],
    )))
}

fn rule_low_reduction_ratio(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    if near_dup_locked(i.cfg) {
        return Ok(None);
    }
    let bp = &i.profile.blocking;
    if bp.n_blocks == 0 || bp.reduction_ratio >= 0.5 {
        return Ok(None);
    }
    let Some(b) = blocking(i.cfg) else {
        return Ok(None);
    };
    if keys(b).is_empty() {
        return Ok(None);
    }
    let text_cols: Vec<&String> = i
        .profile
        .data
        .column_types
        .iter()
        .filter(|(_, t)| t.as_str() == "text" || t.as_str() == "name")
        .map(|(c, _)| c)
        .collect();
    if text_cols.is_empty() {
        return Ok(None);
    }
    let used = existing_blocking_fields(i.cfg);
    let cand = text_cols
        .iter()
        .find(|c| !used.contains(c))
        .copied()
        .unwrap_or(text_cols[0])
        .clone();
    let mut refs = resolved_key_refs(b);
    refs.push(KeyRef::New {
        fields: vec![cand.clone()],
        transforms: vec!["soundex".into()],
    });
    Ok(Some(Proposal::new(
        "low_reduction_ratio",
        format!(
            "reduction_ratio={} < 0.5; adding soundex pass on '{}'",
            fixed(bp.reduction_ratio, 2),
            cand
        ),
        json!({"blocking.strategy": "multi_pass"}),
        vec![Edit::Blocking {
            strategy: Some("multi_pass".into()),
            keys: None,
            passes: Some(refs),
        }],
    )))
}

fn rule_cross_blocking_disagreement(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    if near_dup_locked(i.cfg) {
        return Ok(None);
    }
    let Some(ctx) = i.ctx else { return Ok(None) };
    if i.history.is_empty() || i.health != Health::Red {
        return Ok(None);
    }
    if i.profile.scoring.mass_above_threshold >= 0.1 {
        return Ok(None);
    }
    let Some(b) = blocking(i.cfg) else {
        return Ok(None);
    };
    if keys(b).is_empty() {
        return Ok(None);
    }
    let Some(col) = blocking_col(i.cfg) else {
        return Ok(None);
    };
    let cols = ctx.df_columns.clone().unwrap_or_default();
    let Some(ortho) = orthogonal_key(i.cfg, &cols) else {
        return Ok(None);
    };
    let Some(overlap) = ctx.overlap(&col, &ortho)? else {
        return Ok(None);
    };
    if overlap >= 0.3 {
        return Ok(None);
    }
    let Some((edits, rationale)) = with_multi_pass(i.cfg, &ortho) else {
        return Ok(None);
    };
    Ok(Some(Proposal::new(
        "cross_blocking_disagreement",
        format!("cross_blocking_overlap={}; {rationale}", fixed(overlap, 2)),
        json!({}),
        edits,
    )))
}

const GIANT_THRESHOLD_STEP: f64 = 0.05;
const GIANT_THRESHOLD_STEP_MAX: f64 = 0.20;
const GIANT_THRESHOLD_CEILING: f64 = 0.95;
const TRANSITIVITY_PROGRESS_MARGIN: f64 = 0.01;

fn giant_threshold_step(cp: &ClusterProfile) -> f64 {
    let cap = cp.max_cluster_size;
    if cap <= 0 {
        return GIANT_THRESHOLD_STEP;
    }
    let span = 1.0 - CAP_SATURATION_FRACTION;
    if span <= 0.0 {
        return GIANT_THRESHOLD_STEP;
    }
    let ratio = cp.cluster_size_max as f64 / cap as f64;
    // Python's `max(0.0, min(1.0, x))`: a NaN ratio lands on 1.0, where
    // `clamp` would pass the NaN through.
    #[allow(clippy::manual_clamp)]
    let frac = f64::max(0.0, f64::min(1.0, (ratio - CAP_SATURATION_FRACTION) / span));
    GIANT_THRESHOLD_STEP + frac * (GIANT_THRESHOLD_STEP_MAX - GIANT_THRESHOLD_STEP)
}

fn split_is_on(cfg: &Value) -> bool {
    cfg.get("cluster")
        .filter(|c| !c.is_null())
        .and_then(|c| c.get("split_weak_bridges"))
        .is_some_and(truthy)
}

fn rule_cluster_giant(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    let n_rows = i.profile.data.n_rows;
    let cp = &i.profile.cluster;
    if n_rows <= 0 || cp.red_reason(n_rows) != Some("cluster_giant") {
        return Ok(None);
    }
    if precision_anchor_trigger(i.cfg, i.profile, i.ctx).is_some() {
        return Ok(None);
    }
    let pct = percent0(GIANT_CLUSTER_FRACTION);
    if !split_is_on(i.cfg) {
        return Ok(Some(
            Proposal::new(
                "cluster_giant",
                format!(
                    "largest cluster {} is over {pct} of {n_rows} rows; splitting clusters held together by a weak transitive bridge",
                    cp.cluster_size_max
                ),
                json!({"cluster.split_weak_bridges": true}),
                vec![Edit::SplitWeakBridges],
            )
            .predicting("cluster.bridge_edge_count", "down"),
        ));
    }
    let Some((idx, mk)) = first_weighted_mk(i.cfg) else {
        return Ok(None);
    };
    let Some(t) = f64_of(mk, "threshold") else {
        return Ok(None);
    };
    let step = giant_threshold_step(cp);
    let new_t = f64::min(GIANT_THRESHOLD_CEILING, t + step);
    if new_t == t {
        return Ok(None);
    }
    let sat = if cp.max_cluster_size != 0 {
        cp.cluster_size_max as f64 / cp.max_cluster_size as f64
    } else {
        0.0
    };
    Ok(Some(
        Proposal::new(
            "cluster_giant",
            format!(
                "largest cluster {} still over {pct} of {n_rows} rows with splitting on; raising threshold {} -> {} (step {}, saturation {})",
                cp.cluster_size_max,
                fixed(t, 2),
                fixed(new_t, 2),
                fixed(step, 3),
                fixed(sat, 2)
            ),
            json!({"matchkeys[0].threshold": new_t}),
            vec![Edit::MatchkeyThreshold {
                index: idx,
                threshold: new_t,
            }],
        )
        .predicting("cluster.cluster_size_max", "down"),
    ))
}

fn rule_low_transitivity(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    let cp = &i.profile.cluster;
    if cp.transitivity_rate >= 0.85 || cp.n_clusters == 0 {
        return Ok(None);
    }
    if rule_effect_was_negative(i.history, "low_transitivity", TRANSITIVITY_PROGRESS_MARGIN) {
        return Ok(None);
    }
    if !split_is_on(i.cfg) {
        return Ok(Some(
            Proposal::new(
                "low_transitivity",
                format!(
                    "transitivity={} < 0.85; splitting clusters held together by a weak transitive bridge",
                    fixed(cp.transitivity_rate, 2)
                ),
                json!({"cluster.split_weak_bridges": true}),
                vec![Edit::SplitWeakBridges],
            )
            .predicting("cluster.bridge_edge_count", "down"),
        ));
    }
    let Some((idx, mk)) = first_weighted_mk(i.cfg) else {
        return Ok(None);
    };
    let Some(t) = f64_of(mk, "threshold") else {
        return Ok(None);
    };
    let new_t = f64::max(0.5, t - 0.05);
    if new_t == t {
        return Ok(None);
    }
    Ok(Some(
        Proposal::new(
            "low_transitivity",
            format!(
                "transitivity={} < 0.85; lowering threshold {} \u{2192} {}",
                fixed(cp.transitivity_rate, 2),
                fixed(t, 2),
                fixed(new_t, 2)
            ),
            json!({"matchkeys[0].threshold": new_t}),
            vec![Edit::MatchkeyThreshold {
                index: idx,
                threshold: new_t,
            }],
        )
        .predicting("cluster.transitivity_rate", "up"),
    ))
}

fn rule_no_matches(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    let sp = &i.profile.scoring;
    if sp.candidates_counted && sp.candidates_compared == 0 {
        return Ok(None);
    }
    if sp.mass_above_threshold > 0.0 {
        return Ok(None);
    }
    let Some(b) = blocking(i.cfg) else {
        return Ok(None);
    };
    if keys(b).is_empty() {
        return Ok(None);
    }
    let col = blocking_col(i.cfg).unwrap_or_default();
    let mut cands: Vec<Option<(Vec<Edit>, String)>> = Vec::new();
    match i.ctx {
        Some(ctx) => {
            let prior = ctx.column_priors.get(&col);
            if prior.is_some_and(|p| p.identity_score >= 0.7) {
                cands.push(with_lower_threshold(i.cfg, 0.05));
                cands.push(with_normalize_standardization(i.cfg, &col));
                let cols = ctx.df_columns.clone().unwrap_or_default();
                if let Some(ortho) = orthogonal_key(i.cfg, &cols) {
                    cands.push(with_multi_pass(i.cfg, &ortho));
                }
            } else if ctx.is_sparse {
                cands.push(with_lower_threshold(i.cfg, 0.10));
            } else {
                cands.push(with_lower_threshold(i.cfg, 0.05));
            }
        }
        None => cands.push(with_lower_threshold(i.cfg, 0.05)),
    }
    if let Some((edits, rationale)) = cands.into_iter().flatten().next() {
        return Ok(Some(Proposal::new(
            "no_matches",
            rationale,
            json!({}),
            edits,
        )));
    }
    Ok(None)
}

fn rule_matchkey_collapsed_field(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    let Some((idx, mk)) = first_weighted_mk(i.cfg) else {
        return Ok(None);
    };
    let fields = mk_fields(mk);
    if fields.is_empty() {
        return Ok(None);
    }
    let collapsed: Vec<&String> = i
        .profile
        .matchkey
        .per_field
        .iter()
        .filter(|(_, fs)| fs.post_transform_cardinality_ratio == 0.0)
        .map(|(n, _)| n)
        .collect();
    if collapsed.is_empty() {
        return Ok(None);
    }
    let is_collapsed =
        |f: &Value| field_name(f).is_some_and(|n| collapsed.iter().any(|c| c.as_str() == n));
    let keep: Vec<usize> = (0..fields.len())
        .filter(|j| !is_collapsed(&fields[*j]))
        .collect();
    if keep.len() == fields.len() || keep.is_empty() {
        return Ok(None);
    }
    let mut dropped: Vec<String> = fields
        .iter()
        .filter(|f| is_collapsed(f))
        .filter_map(|f| field_name(f).map(str::to_string))
        .collect();
    dropped.sort();
    dropped.dedup();
    let kept_names: Vec<Value> = keep
        .iter()
        .map(|j| fields[*j].get("field").cloned().unwrap_or(Value::Null))
        .collect();
    Ok(Some(Proposal::new(
        "matchkey_collapsed_field",
        format!(
            "matchkey field(s) {} hold a single distinct value after transforms, carrying weight with no discrimination; dropping them",
            str_list_repr(&dropped)
        ),
        json!({"matchkeys[0].fields": kept_names}),
        vec![Edit::MatchkeyFields { index: idx, keep }],
    )))
}

fn rule_matchkey_demote_high_cardinality_field(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    let n_full = i.profile.data.effective_n_rows();
    for (idx, mk) in matchkeys(i.cfg).iter().enumerate() {
        if mk_type(mk) != Some("weighted") {
            continue;
        }
        let fields = mk_fields(mk);
        let names: Vec<&str> = fields.iter().filter_map(field_name).collect();
        let mut cands: Vec<(String, f64)> = i
            .profile
            .matchkey
            .per_field
            .iter()
            .filter(|(n, _)| names.contains(&n.as_str()))
            .map(|(n, fs)| (n.clone(), fs.estimated_full_cardinality(n_full)))
            .filter(|(_, c)| *c > 0.99)
            .collect();
        if cands.is_empty() {
            continue;
        }
        if (fields.len() as i64) - 1 < 2 {
            continue;
        }
        cands.sort_by(|a, b| {
            (-a.1)
                .partial_cmp(&-b.1)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then(a.0.cmp(&b.0))
        });
        let (target, card) = cands.swap_remove(0);
        let keep: Vec<usize> = (0..fields.len())
            .filter(|j| field_name(&fields[*j]) != Some(target.as_str()))
            .collect();
        let name = mk_name(mk);
        let mut diff = serde_json::Map::new();
        diff.insert(
            format!("matchkeys[{name}].fields"),
            json!(format!("removed:{target}")),
        );
        return Ok(Some(Proposal::new(
            "matchkey_demote_high_cardinality_field",
            format!(
                "matchkey '{name}' field '{target}' chao1_estimated_full_cardinality={} > 0.99 (essentially unique at n_full_rows={}); removing from matchkey fields (NE retention handled separately by auto-config)",
                fixed(card, 3),
                thousands(n_full)
            ),
            Value::Object(diff),
            vec![Edit::MatchkeyFields { index: idx, keep }],
        )));
    }
    Ok(None)
}

const FUZZY_GRADED_SCORERS: &[&str] = &[
    "jaro_winkler",
    "levenshtein",
    "token_sort",
    "soundex_match",
    "embedding",
    "record_embedding",
    "ensemble",
    "dice",
    "jaccard",
    "qgram",
];

fn rule_select_probabilistic_matchkey(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    let mks = matchkeys(i.cfg);
    if mks.iter().any(|mk| mk_type(mk) == Some("exact")) {
        return Ok(None);
    }
    let fuzzy = |mk: &Value| {
        mk_fields(mk)
            .iter()
            .filter(|f| field_scorer(f).is_some_and(|s| FUZZY_GRADED_SCORERS.contains(&s)))
            .count()
    };
    let Some(target) = mks
        .iter()
        .find(|mk| mk_type(mk) == Some("weighted") && fuzzy(mk) >= 3)
    else {
        return Ok(None);
    };
    let sp = &i.profile.scoring;
    if !(sp.n_pairs_scored > 0 && sp.dip_statistic < 0.02 && sp.mass_above_threshold < 0.15) {
        return Ok(None);
    }
    let name = mk_name(target).to_string();
    // MatchkeyTypeSwap iterates get_matchkeys() by name; with top-level
    // matchkeys present that is this list, and the target is weighted, so the
    // swap changes it. Only the host's validator can still refuse it.
    let mut diff = serde_json::Map::new();
    diff.insert(format!("matchkeys[{name}].type"), json!("probabilistic"));
    Ok(Some(Proposal::new(
        "select_probabilistic_matchkey",
        format!(
            "weighted matchkey {} has {} graded fuzzy fields, no exact anchor, and scoring is recall-limited (dip_statistic={} < 0.02, mass_above_threshold={} < 0.15); swapping to probabilistic (EM-learned field weights)",
            str_repr(&name),
            fuzzy(target),
            fixed(sp.dip_statistic, 4),
            fixed(sp.mass_above_threshold, 3)
        ),
        Value::Object(diff),
        vec![Edit::MatchkeyTypeSwap {
            name,
            target_type: "probabilistic".into(),
        }],
    )))
}

fn rule_recall_gap_suspected(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    if near_dup_locked(i.cfg) {
        return Ok(None);
    }
    let sp = &i.profile.scoring;
    let Some(b) = blocking(i.cfg) else {
        return Ok(None);
    };
    if strategy(b) == "multi_pass" && passes(b).len() > 1 {
        return Ok(None);
    }
    let probe_fires = sp
        .random_pair_above_threshold_rate
        .is_some_and(|r| r >= 0.05);
    let n_rows = i.profile.data.n_rows;
    let tight = sp.mass_above_threshold >= 1.0
        && sp.candidates_compared > 0
        && n_rows > 0
        && (sp.candidates_compared as f64) < n_rows as f64 * 0.5
        && i.profile.blocking.reduction_ratio > 0.995;
    if !probe_fires && !tight {
        return Ok(None);
    }
    let d = &i.profile.data;
    let used = existing_blocking_fields(i.cfg);
    let card = |c: &str| d.cardinality_ratio.get(c).copied().unwrap_or(0.0);
    let eligible = |c: &String| {
        !used.contains(c)
            && d.null_rate.get(c).copied().unwrap_or(1.0) < 0.20
            && (0.05..=0.95).contains(&card(c))
    };
    let name_cols: Vec<&String> = d
        .cardinality_ratio
        .keys()
        .filter(|c| eligible(c))
        .filter(|c| {
            matches!(
                d.column_types.get(*c).map(String::as_str),
                Some("name") | Some("text")
            )
        })
        .collect();
    let mut all: Vec<(&String, f64)> = d
        .cardinality_ratio
        .keys()
        .filter(|c| eligible(c))
        .map(|c| (c, card(c)))
        .collect();
    all.sort_by(|a, b| {
        (-a.1)
            .partial_cmp(&-b.1)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    if all.is_empty() {
        return Ok(None);
    }
    let (second, transforms): (String, Vec<String>) = if tight && !name_cols.is_empty() {
        let mut nc = name_cols.clone();
        nc.sort_by(|a, b| {
            (-card(a))
                .partial_cmp(&-card(b))
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        (nc[0].clone(), vec!["soundex".into()])
    } else {
        (all[0].0.clone(), vec!["lowercase".into()])
    };
    let mut refs = key_refs(b);
    refs.push(KeyRef::New {
        fields: vec![second.clone()],
        transforms,
    });
    let rationale = if probe_fires {
        format!(
            "random_pair_above_threshold_rate={} > 0.05 \u{2014} blocking may exclude real matches; adding multi-pass on {}",
            fixed(sp.random_pair_above_threshold_rate.unwrap_or(0.0), 3),
            str_repr(&second)
        )
    } else {
        format!(
            "mass_above_threshold={}==1.0 with candidates_compared={} < n_rows*0.5 ({}) and rr={}>0.995 \u{2014} blocking too tight (identifier key may miss perturbed values); adding multi-pass on {}",
            fixed(sp.mass_above_threshold, 3),
            sp.candidates_compared,
            fixed(n_rows as f64 * 0.5, 0),
            fixed(i.profile.blocking.reduction_ratio, 4),
            str_repr(&second)
        )
    };
    Ok(Some(Proposal::new(
        "recall_gap_suspected",
        rationale,
        json!({"blocking.strategy": "multi_pass", "blocking.passes[+]": [second]}),
        vec![Edit::Blocking {
            strategy: Some("multi_pass".into()),
            keys: None,
            passes: Some(refs),
        }],
    )))
}

const ANCHOR_NAME_SCORERS: &[&str] = &["name_freq_weighted_jw", "given_name_aliased_jw"];
const ANCHOR_IDENTITY_MIN: f64 = 0.75;
const ANCHOR_MASS_MIN: f64 = 0.95;
const ANCHOR_RAISED_THRESHOLD: f64 = 0.9;

/// `_precision_anchor_trigger`: `(index of the target weighted matchkey, anchor field)`.
pub fn precision_anchor_trigger(
    cfg: &Value,
    profile: &ComplexityProfile,
    ctx: Option<&Indicators>,
) -> Option<(usize, String)> {
    let ctx = ctx?;
    if profile.scoring.mass_above_threshold < ANCHOR_MASS_MIN {
        return None;
    }
    let mks = matchkeys(cfg);
    let (tidx, _) = mks.iter().enumerate().find(|(_, mk)| {
        let fields = mk_fields(mk);
        if mk_type(mk) != Some("weighted") || fields.is_empty() {
            return false;
        }
        if fields
            .iter()
            .any(|f| !field_scorer(f).is_some_and(|s| ANCHOR_NAME_SCORERS.contains(&s)))
        {
            return false;
        }
        match f64_of(mk, "threshold") {
            Some(t) if t < ANCHOR_RAISED_THRESHOLD => {}
            _ => return false,
        }
        fields.iter().any(|f| f.get("tf_freqs").is_some_and(truthy))
    })?;
    for mk in mks {
        if mk_type(mk) != Some("exact") {
            continue;
        }
        for f in mk_fields(mk) {
            let Some(name) = field_name(f) else { continue };
            if ctx
                .column_priors
                .get(name)
                .is_some_and(|p| p.identity_score >= ANCHOR_IDENTITY_MIN)
            {
                return Some((tidx, name.to_string()));
            }
        }
    }
    None
}

fn rule_precision_anchor_threshold_raise(i: &RuleInput, _m: &mut Vec<String>) -> RuleResult {
    let Some((idx, anchor)) = precision_anchor_trigger(i.cfg, i.profile, i.ctx) else {
        return Ok(None);
    };
    let target = &matchkeys(i.cfg)[idx];
    let name = mk_name(target);
    let t = f64_of(target, "threshold").unwrap_or(0.0);
    let name_fields: Vec<&str> = mk_fields(target)
        .iter()
        .map(|f| field_name(f).unwrap_or(""))
        .collect();
    let mut diff = serde_json::Map::new();
    diff.insert(
        format!("matchkeys[{name}].threshold"),
        json!(format!(
            "{} -> {}",
            float_repr(t),
            float_repr(ANCHOR_RAISED_THRESHOLD)
        )),
    );
    Ok(Some(Proposal::new(
        "precision_anchor_threshold_raise",
        format!(
            "#1319 over-merge shape: mass_above_threshold={} >= {} with name-only weighted matchkey '{name}' (fields: {}) at threshold {}; strong-id exact anchor '{anchor}' keeps recall free; tf_freqs live on the name fields; raising threshold to {} (measured operating point)",
            fixed(i.profile.scoring.mass_above_threshold, 2),
            float_repr(ANCHOR_MASS_MIN),
            name_fields.join(", "),
            float_repr(t),
            float_repr(ANCHOR_RAISED_THRESHOLD)
        ),
        Value::Object(diff),
        vec![Edit::MatchkeyThreshold {
            index: idx,
            threshold: ANCHOR_RAISED_THRESHOLD,
        }],
    )))
}

fn rule_sparse_match_expand(i: &RuleInput, marks: &mut Vec<String>) -> RuleResult {
    let Some(ctx) = i.ctx else { return Ok(None) };
    if !ctx.is_sparse || i.history.len() > 1 {
        return Ok(None);
    }
    let fired = |n: &str| ctx.fired.iter().any(|f| f == n) || marks.iter().any(|f| f == n);
    if fired("rule_sparse_match_expand") {
        return Ok(None);
    }
    let Some((edits, rationale)) = with_lower_threshold(i.cfg, 0.10) else {
        return Ok(None);
    };
    marks.push("rule_sparse_match_expand".into());
    let mut p = Proposal::new(
        "sparse_match_expand",
        format!(
            "sparse_sample (n_true_pairs={}); {rationale}; ExpandSample(2.0)",
            ctx.estimated_n_true_pairs
        ),
        json!({}),
        edits,
    );
    p.expand_sample = Some(2.0);
    Ok(Some(p))
}
