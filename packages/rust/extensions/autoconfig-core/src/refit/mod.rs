//! The auto-config controller's decisions (design doc
//! `2026-12-16-autoconfig-decision-ownership-design.md`, migration M3).
//!
//! The controller loop stays on the host (it samples, runs the pipeline and
//! owns the wall-clock budget, AC-5). What the loop *asks* lives here:
//!
//! - `decide_refit`: `HeuristicRefitPolicy.propose` over `DEFAULT_RULES`, with
//!   the policy's guards (GREEN gate, the no-op bug guard, the #127 oscillation
//!   guard) and each rule's own (`rule_effect_was_negative`, the near-dup lock,
//!   the key-swap veto).
//! - `decide_stop`: the per-iteration stop check (GREEN with the iteration-0
//!   tight-blocking override, CONVERGED, OSCILLATING).
//! - `pick_committed`: `RunHistory.pick_committed`.
//! - `profile_health`: the `ComplexityProfile` health rollup.
//!
//! JSON at the boundary; nothing bulk crosses. The host measures, the core
//! decides.
pub mod cfg;
pub mod profile;
pub mod pyfmt;
pub mod rules;

use serde::{Deserialize, Serialize};
use serde_json::Value;

pub use cfg::{Edit, KeyRef};
pub use profile::{ComplexityProfile, Health};
pub use rules::{
    precision_anchor_trigger, rule_effect_was_negative, ColumnPrior, DecisionIn, HistoryEntryIn,
    Indicators, Need, Proposal, DEFAULT_RULES,
};

// ---------------------------------------------------------------------------
// decide_refit
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct RefitInput {
    /// The profile just measured (`history.entries[-1].profile` normally).
    pub profile: ComplexityProfile,
    /// The current config, as the host's `model_dump(mode="json")`, with
    /// `tf_freqs` reduced to its truthiness (the table itself is bulk).
    pub config: Value,
    /// `BlockingKeyConfig` defaults (everything but `fields` / `transforms`),
    /// so a re-proposed key can be compared with an existing one.
    pub blocking_key_defaults: Value,
    /// The run so far, oldest first; the last entry is the current iteration.
    pub history: Vec<HistoryEntryIn>,
    /// `IndicatorContext`; `None` when the controller built none.
    pub ctx: Option<Indicators>,
    /// `(rule_name, rationale)` of the policy's previous fire (#127).
    pub last_fire: Option<(String, String)>,
    /// Rules whose edit the host's config model refused this call.
    pub skip_rules: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum RefitOutput {
    /// The policy is satisfied: `propose` returns None (POLICY_SATISFIED).
    Satisfied { mark_fired: Vec<String> },
    /// A rule fired; the host applies `edits` and records the decision.
    Propose {
        rule_index: usize,
        targets: Vec<String>,
        #[serde(flatten)]
        proposal: Proposal,
        mark_fired: Vec<String>,
    },
    /// Measure this lazy indicator, add it to `ctx`, call again.
    Need {
        indicator: String,
        args: Vec<String>,
    },
}

/// `HeuristicRefitPolicy(DEFAULT_RULES).propose`.
pub fn decide_refit(input: &RefitInput) -> RefitOutput {
    let health = input.profile.health();
    if health == Health::Green {
        return RefitOutput::Satisfied { mark_fired: vec![] };
    }
    let ri = rules::RuleInput {
        profile: &input.profile,
        health,
        cfg: &input.config,
        history: &input.history,
        ctx: input.ctx.as_ref(),
    };
    let mut marks: Vec<String> = Vec::new();
    for (idx, rule) in DEFAULT_RULES.iter().enumerate() {
        if input.skip_rules.iter().any(|s| s == rule.name) {
            continue;
        }
        let proposal = match (rule.run)(&ri, &mut marks) {
            Err(need) => {
                return RefitOutput::Need {
                    indicator: need.indicator,
                    args: need.args,
                }
            }
            Ok(None) => continue,
            Ok(Some(p)) => p,
        };
        // Bug guard: a rule that "decided to do nothing" ends the policy.
        if cfg::edits_are_noop(&input.config, &proposal.edits, &input.blocking_key_defaults) {
            return RefitOutput::Satisfied { mark_fired: marks };
        }
        // #127 oscillation guard: same rule, same rationale as last time.
        if let Some((n, r)) = &input.last_fire {
            if *n == proposal.rule_name && *r == proposal.rationale {
                continue;
            }
        }
        return RefitOutput::Propose {
            rule_index: idx,
            targets: rule.targets.iter().map(|s| s.to_string()).collect(),
            proposal,
            mark_fired: marks,
        };
    }
    RefitOutput::Satisfied { mark_fired: marks }
}

// ---------------------------------------------------------------------------
// decide_stop
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct StopEntry {
    pub profile: ComplexityProfile,
    /// A host-computed identity of the entry's config (Python:
    /// `hash(repr(config))`); only equality is used.
    pub config_sig: String,
    /// The rule that fired after this entry, if any.
    pub rule_name: Option<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct StopInput {
    /// The iteration just run (0-based).
    pub iteration: i64,
    /// The history including the entry just appended.
    pub entries: Vec<StopEntry>,
    pub converge_epsilon: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct StopOutput {
    /// `"green" | "converged" | "oscillating"`, or null to ask the policy.
    pub stop: Option<String>,
    pub health: Health,
}

/// `RunHistory.is_oscillating`: a repeated (config, decision) signature in the
/// last four entries.
pub fn is_oscillating(entries: &[StopEntry]) -> bool {
    if entries.len() < 4 {
        return false;
    }
    let window = &entries[entries.len() - 4..];
    for (a, ea) in window.iter().enumerate() {
        for eb in &window[a + 1..] {
            if ea.config_sig == eb.config_sig && ea.rule_name == eb.rule_name {
                return true;
            }
        }
    }
    false
}

/// `RunHistory.profile_distance_to_prev` (L1 over the signal vector).
pub fn profile_distance_to_prev(entries: &[StopEntry]) -> f64 {
    if entries.len() < 2 {
        return f64::INFINITY;
    }
    let a = entries[entries.len() - 1]
        .profile
        .normalized_signal_vector();
    let b = entries[entries.len() - 2]
        .profile
        .normalized_signal_vector();
    a.iter().zip(b.iter()).map(|(x, y)| (x - y).abs()).sum()
}

/// The controller's per-iteration stop check, before it asks the policy.
pub fn decide_stop(input: &StopInput) -> StopOutput {
    let stop = |s: &str, h: Health| StopOutput {
        stop: Some(s.into()),
        health: h,
    };
    let Some(last) = input.entries.last() else {
        return StopOutput {
            stop: None,
            health: Health::Red,
        };
    };
    let p = &last.profile;
    let health = p.health();
    if health == Health::Green {
        let (sp, bp) = (&p.scoring, &p.blocking);
        let n = p.data.n_rows;
        let suspicious_tight = input.iteration == 0
            && sp.mass_above_threshold >= 1.0
            && sp.candidates_compared > 0
            && n > 0
            && (sp.candidates_compared as f64) < n as f64 * 0.5
            && bp.reduction_ratio > 0.995;
        if !suspicious_tight {
            return stop("green", health);
        }
    }
    if profile_distance_to_prev(&input.entries) < input.converge_epsilon {
        let prev_fired =
            input.entries.len() >= 2 && input.entries[input.entries.len() - 2].rule_name.is_some();
        if !prev_fired {
            return stop("converged", health);
        }
    }
    if is_oscillating(&input.entries) {
        return stop("oscillating", health);
    }
    StopOutput { stop: None, health }
}

// ---------------------------------------------------------------------------
// pick_committed
// ---------------------------------------------------------------------------

const SATURATION_TIEBREAK_FLOOR: f64 = 0.5;

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct CommitEntry {
    pub iteration: i64,
    pub errored: bool,
    pub profile: ComplexityProfile,
    /// The entry's config (same shape as `RefitInput.config`); read only for
    /// the precision-anchor demotion.
    pub config: Value,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct CommitInput {
    pub entries: Vec<CommitEntry>,
    pub precision_collapse_floor: Option<f64>,
    pub use_zero_label_confidence: bool,
    /// Demote entries the precision-anchor rule would still flag (#1319);
    /// the host sets it when that rule fired this run.
    pub demote_precision_anchor: bool,
    /// `IndicatorContext` (only `column_priors` is read here).
    pub ctx: Option<Indicators>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CommitOutput {
    /// Index into `entries` of the entry to commit, or null if every one errored.
    pub index: Option<usize>,
}

fn commit_key(e: &CommitEntry, input: &CommitInput) -> (i64, f64, f64, i64) {
    let verdict = e.profile.health();
    let rank = verdict.rank();
    let demoted = i64::from(
        input.demote_precision_anchor
            && precision_anchor_trigger(&e.config, &e.profile, input.ctx.as_ref()).is_some(),
    );
    let sp = &e.profile.scoring;
    let sep = sp.mass_above_threshold - sp.mass_in_borderline;
    let collapse = sp.admitted_fraction.unwrap_or(sp.mass_above_threshold);
    if let Some(floor) = input.precision_collapse_floor {
        if verdict == Health::Red && collapse > floor {
            return (3 + demoted, 0.0, 0.0, e.iteration);
        }
    }
    let cp = &e.profile.cluster;
    let n_rows = e.profile.data.n_rows;
    let empty = i64::from(n_rows > 0 && cp.n_clusters > 0 && cp.n_clusters >= n_rows);
    let mut sat = 0.0;
    if cp.max_cluster_size > 0 {
        let ratio = cp.cluster_size_max as f64 / cp.max_cluster_size as f64;
        if ratio >= SATURATION_TIEBREAK_FLOOR {
            sat = ratio;
        }
    }
    if input.use_zero_label_confidence {
        if let Some(z) = &e.profile.zero_label {
            return (
                rank + demoted + empty,
                -z.overall_confidence,
                sat,
                e.iteration,
            );
        }
    }
    (rank + demoted + empty, -sep, sat, e.iteration)
}

fn key_less(a: &(i64, f64, f64, i64), b: &(i64, f64, f64, i64)) -> bool {
    use std::cmp::Ordering::*;
    match a.0.cmp(&b.0) {
        Less => return true,
        Greater => return false,
        Equal => {}
    }
    match a.1.partial_cmp(&b.1) {
        Some(Less) => return true,
        Some(Greater) => return false,
        _ => {}
    }
    match a.2.partial_cmp(&b.2) {
        Some(Less) => return true,
        Some(Greater) => return false,
        _ => {}
    }
    a.3 < b.3
}

/// `RunHistory.pick_committed`: the first entry with the smallest lex key.
pub fn pick_committed(input: &CommitInput) -> CommitOutput {
    let mut best: Option<(usize, (i64, f64, f64, i64))> = None;
    for (i, e) in input.entries.iter().enumerate() {
        if e.errored {
            continue;
        }
        let k = commit_key(e, input);
        match &best {
            Some((_, bk)) if !key_less(&k, bk) => {}
            _ => best = Some((i, k)),
        }
    }
    CommitOutput {
        index: best.map(|(i, _)| i),
    }
}

// ---------------------------------------------------------------------------
// profile_health
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct HealthOutput {
    pub health: Health,
    /// Every named RED condition the profile reports, in sub-profile order.
    pub red_reasons: Vec<String>,
}

/// `ComplexityProfile.health()` plus the named RED reasons.
pub fn profile_health(p: &ComplexityProfile) -> HealthOutput {
    let mut reasons = Vec::new();
    if p.data.n_rows == 0 {
        reasons.push("data_empty".to_string());
    }
    if p.matchkey
        .per_field
        .values()
        .any(|f| f.post_transform_cardinality_ratio == 0.0)
    {
        reasons.push("matchkey_collapsed_field".into());
    }
    if let Some(r) = p.blocking.red_reason() {
        reasons.push(r.into());
    }
    if let Some(r) = p.scoring.red_reason() {
        reasons.push(r.into());
    }
    if let Some(r) = p.cluster.red_reason(p.data.n_rows) {
        reasons.push(r.into());
    }
    HealthOutput {
        health: p.health(),
        red_reasons: reasons,
    }
}
