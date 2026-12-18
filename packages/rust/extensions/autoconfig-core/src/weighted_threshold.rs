//! The weighted-matchkey threshold decision (design doc
//! `2026-12-16-autoconfig-decision-ownership-design.md`, migration M9).
//!
//! Python composes the threshold of a weighted matchkey in three places, at
//! three points of the build, and this module owns all three. One JSON entry,
//! [`decide_threshold`], tagged by `step`, so each host keeps calling at the
//! point it calls today (the domain extractor appends fields between the
//! ladder and the nudge, and the blocking is final only at the rebuild):
//!
//! - `ladder` (`autoconfig.py::_adaptive_threshold`, called by
//!   `build_matchkeys`): 0.95 when every scorer is `exact`, 0.70 with an
//!   embedding scorer, 0.85 for a single field, else 0.80.
//! - `nudge` (step 3 of `_legacy_auto_configure_v0`): per weighted matchkey,
//!   from the profiles of its fuzzy fields. Mean null rate above 0.15 lowers it
//!   by 0.05 (floor 0.50); otherwise a mean length under 5 raises it by 0.05
//!   (cap 0.95).
//! - `finalize` (`_rebuild_from_decisions`): first
//!   `_drop_uninformative_blocking_fields` (a field every blocking pass keys on
//!   under equality-preserving transforms is constant inside every block; it is
//!   dropped and the threshold is rescaled over the surviving weight, clamped to
//!   [0.05, 0.99] and rounded to 4 places), then `_drop_constant_scored_fields`
//!   (a field whose column has at most one distinct value in the FULL frame is
//!   dropped; the threshold is left alone, see the Python docstring for why).
//!
//! The host measures, the core decides (design doc §3 rule 2): the only fact
//! read from the frame is `full_n_distinct`, which the host measures for the
//! columns its sample flags as apparently constant and leaves `None` otherwise
//! ("cannot answer" is never "constant"). The final blocking crosses as the
//! `BlockingConfig` it is (`keys` / `passes`, each `{fields, transforms}`);
//! unknown keys are ignored, so the blocking builder's output (M7) passes
//! straight through.
//!
//! Floating point is CPython's, bit for bit: `sum()` is the compensated
//! (Neumaier) summation CPython uses since 3.12, and the rescale's `round(x, 4)`
//! is correctly rounded with ties to even, as `float.__round__` is.
use std::collections::HashSet;

use serde::{Deserialize, Serialize};

// ---------------------------------------------------------------------------
// Input
// ---------------------------------------------------------------------------

/// One field of a matchkey, as much of `MatchkeyField` as the decision reads.
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct ThresholdField {
    /// Column name (`__record__` for a record-embedding field). `None` or empty
    /// matches no profile and no blocking field.
    #[serde(default)]
    pub field: Option<String>,
    #[serde(default)]
    pub scorer: Option<String>,
    /// Required on the fields of a `weighted` matchkey (the schema validates
    /// it); a host never sends `None` there.
    #[serde(default)]
    pub weight: Option<f64>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct ThresholdMatchkey {
    #[serde(default)]
    pub name: String,
    #[serde(rename = "type", default)]
    pub kind: Option<String>,
    #[serde(default)]
    pub threshold: Option<f64>,
    #[serde(default)]
    pub fields: Vec<ThresholdField>,
}

/// One column profile, as much of `ColumnProfile` as the decision reads.
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct ThresholdProfile {
    pub name: String,
    #[serde(default)]
    pub null_rate: f64,
    #[serde(default)]
    pub avg_len: f64,
    /// EXACT distinct count over the full frame (nulls count as one value),
    /// measured by the host only for apparently-constant columns.
    #[serde(default)]
    pub full_n_distinct: Option<i64>,
}

/// One blocking pass or key (`BlockingKeyConfig`): the fields it keys on and
/// the transforms applied to them.
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct ThresholdBlockingKey {
    #[serde(default)]
    pub fields: Vec<String>,
    #[serde(default)]
    pub transforms: Option<Vec<String>>,
}

/// The final `BlockingConfig`. Only `keys` and `passes` are read.
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct ThresholdBlocking {
    #[serde(default)]
    pub keys: Option<Vec<ThresholdBlockingKey>>,
    #[serde(default)]
    pub passes: Option<Vec<ThresholdBlockingKey>>,
}

/// Which of the three steps a call asks for.
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ThresholdStep {
    Ladder,
    Nudge,
    Finalize,
}

/// One call. A flat struct with a `step` field rather than an internally
/// tagged enum: the native wheel builds serde_json with `arbitrary_precision`
/// (another crate in its graph asks for it), under which numbers inside a
/// tagged enum fail to deserialize.
///
/// - `ladder` reads `scorers`: the scorer of each field of the weighted
///   matchkey, in order (`None` for a field with no scorer); the field count
///   is the list's length.
/// - `nudge` reads `matchkeys` and `profiles` (`null_rate`, `avg_len`).
/// - `finalize` reads `matchkeys`, `profiles` (`full_n_distinct`) and `blocking`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ThresholdInput {
    pub step: ThresholdStep,
    #[serde(default)]
    pub scorers: Vec<Option<String>>,
    #[serde(default)]
    pub matchkeys: Vec<ThresholdMatchkey>,
    #[serde(default)]
    pub profiles: Vec<ThresholdProfile>,
    #[serde(default)]
    pub blocking: Option<ThresholdBlocking>,
}

// ---------------------------------------------------------------------------
// Output
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct NudgedMatchkey {
    pub threshold: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct FinalMatchkey {
    pub threshold: Option<f64>,
    /// Indices (into the input `fields`) of the fields that stay, in order.
    pub keep: Vec<usize>,
    /// Fields dropped because blocking makes them agree on every pair.
    pub blocking_dropped: Vec<String>,
    /// Percent of the matchkey's weight those fields carried (for the host's
    /// log line); `None` when nothing was dropped for blocking.
    pub blocking_share_pct: Option<f64>,
    /// Fields dropped because their column is constant in the data.
    pub constant_dropped: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "step", rename_all = "snake_case")]
pub enum ThresholdOutput {
    Ladder { threshold: f64 },
    Nudge { matchkeys: Vec<NudgedMatchkey> },
    Finalize { matchkeys: Vec<FinalMatchkey> },
}

// ---------------------------------------------------------------------------
// CPython float semantics
// ---------------------------------------------------------------------------

/// CPython's `sum()` over floats (3.12+): Neumaier compensated summation, the
/// compensation added once at the end when it is finite and non-zero.
pub fn py_sum(xs: impl IntoIterator<Item = f64>) -> f64 {
    let mut f = 0.0_f64;
    let mut c = 0.0_f64;
    for x in xs {
        let t = f + x;
        if f.abs() >= x.abs() {
            c += (f - t) + x;
        } else {
            c += (x - t) + f;
        }
        f = t;
    }
    if c != 0.0 && c.is_finite() {
        f + c
    } else {
        f
    }
}

/// CPython's `round(x, 4)`: the exact binary value rounded to 4 decimals, ties
/// to even. A tie needs `x * 10^4` to end in exactly .5, which for a double
/// means `x` is an odd multiple of 1/32; everything else is rounded once,
/// correctly, by the shortest-exact formatter.
pub fn py_round4(x: f64) -> f64 {
    if !x.is_finite() {
        return x;
    }
    let s32 = x * 32.0; // exact: a power-of-two scale
    if s32.fract() == 0.0 && (s32 % 2.0).abs() == 1.0 {
        // x = m / 32, m odd: x has exactly 5 decimals and the 5th is a 5.
        let down = format!("{:.5}", x); // exact, no rounding happens
        let kept = &down[..down.len() - 1];
        let last = kept.as_bytes()[kept.len() - 1] - b'0';
        let lo: f64 = kept.parse().unwrap_or(x);
        if last & 1 == 0 {
            return lo; // the kept digit is even: round half down
        }
        let step = if x < 0.0 { -1e-4 } else { 1e-4 };
        // Re-round the up neighbour through the formatter so it is the
        // correctly rounded double of the 4-decimal string.
        return format!("{:.4}", lo + step).parse().unwrap_or(x);
    }
    format!("{:.4}", x).parse().unwrap_or(x)
}

// ---------------------------------------------------------------------------
// The three steps
// ---------------------------------------------------------------------------

const EXACT_SCORERS: [&str; 1] = ["exact"];
const EMBEDDING_SCORERS: [&str; 2] = ["embedding", "record_embedding"];

/// `_adaptive_threshold`: the ladder over the weighted matchkey's scorers.
pub fn adaptive_threshold(scorers: &[Option<String>]) -> f64 {
    let set: HashSet<&str> = scorers
        .iter()
        .filter_map(|s| s.as_deref())
        .filter(|s| !s.is_empty())
        .collect();
    if set.iter().all(|s| EXACT_SCORERS.contains(s)) {
        return 0.95;
    }
    if set.iter().any(|s| EMBEDDING_SCORERS.contains(s)) {
        return 0.70;
    }
    if scorers.len() == 1 {
        return 0.85;
    }
    0.80
}

fn is_weighted(mk: &ThresholdMatchkey) -> bool {
    mk.kind.as_deref() == Some("weighted")
}

fn field_name(f: &ThresholdField) -> Option<&str> {
    f.field.as_deref()
}

/// Step 3 of `_legacy_auto_configure_v0`: the null-rate / length nudge.
pub fn nudge_threshold(mk: &ThresholdMatchkey, profiles: &[ThresholdProfile]) -> Option<f64> {
    let t = mk.threshold?;
    if !is_weighted(mk) {
        return Some(t);
    }
    // `{f.field for f in mk.fields if f.field}`
    let names: HashSet<&str> = mk
        .fields
        .iter()
        .filter_map(field_name)
        .filter(|s| !s.is_empty())
        .collect();
    let fuzzy: Vec<&ThresholdProfile> = profiles
        .iter()
        .filter(|p| names.contains(p.name.as_str()))
        .collect();
    if fuzzy.is_empty() {
        return Some(t);
    }
    let n = fuzzy.len() as f64;
    let avg_null = py_sum(fuzzy.iter().map(|p| p.null_rate)) / n;
    let avg_len = py_sum(fuzzy.iter().map(|p| p.avg_len)) / n;
    if avg_null > 0.15 {
        Some((t - 0.05).max(0.50))
    } else if avg_len < 5.0 {
        Some((t + 0.05).min(0.95))
    } else {
        Some(t)
    }
}

/// Transforms that only normalise case / surrounding whitespace, so sharing a
/// block under them means sharing the value (`_EQUALITY_PRESERVING_TRANSFORMS`).
const EQUALITY_PRESERVING: [&str; 6] =
    ["lowercase", "uppercase", "lower", "upper", "strip", "trim"];

/// `_always_agreeing_blocking_fields`: the fields EVERY pass keys on, provided
/// every pass's transforms preserve equality (one lossy pass -> none).
pub fn always_agreeing_fields(blocking: Option<&ThresholdBlocking>) -> HashSet<String> {
    let Some(b) = blocking else {
        return HashSet::new();
    };
    let passes = b.passes.as_deref().unwrap_or(&[]);
    let keys: &[ThresholdBlockingKey] = if passes.is_empty() {
        b.keys.as_deref().unwrap_or(&[])
    } else {
        passes
    };
    if keys.is_empty() {
        return HashSet::new();
    }
    let mut out: Option<HashSet<String>> = None;
    for k in keys {
        let lossless = k
            .transforms
            .as_deref()
            .unwrap_or(&[])
            .iter()
            .all(|t| EQUALITY_PRESERVING.contains(&t.as_str()));
        if !lossless {
            return HashSet::new();
        }
        let fields: HashSet<String> = k.fields.iter().cloned().collect();
        out = Some(match out {
            None => fields,
            Some(acc) => acc.intersection(&fields).cloned().collect(),
        });
    }
    out.unwrap_or_default()
}

fn finalize_one(
    mk: &ThresholdMatchkey,
    dead: &HashSet<String>,
    constant: &HashSet<&str>,
) -> FinalMatchkey {
    let all: Vec<usize> = (0..mk.fields.len()).collect();
    let mut out = FinalMatchkey {
        threshold: mk.threshold,
        keep: all,
        blocking_dropped: Vec::new(),
        blocking_share_pct: None,
        constant_dropped: Vec::new(),
    };
    if !is_weighted(mk) {
        return out;
    }
    let in_set = |f: &ThresholdField, set: &dyn Fn(&str) -> bool| field_name(f).is_some_and(set);

    // `_drop_uninformative_blocking_fields`
    if !dead.is_empty() {
        let is_dead = |s: &str| dead.contains(s);
        let keep: Vec<usize> = out
            .keep
            .iter()
            .copied()
            .filter(|&i| !in_set(&mk.fields[i], &is_dead))
            .collect();
        if !keep.is_empty() && keep.len() != out.keep.len() {
            let w = |i: usize| mk.fields[i].weight.unwrap_or(0.0);
            let total = py_sum(out.keep.iter().map(|&i| w(i)));
            let kept = py_sum(keep.iter().map(|&i| w(i)));
            if total > 0.0 && kept > 0.0 {
                if let Some(t) = out.threshold {
                    let rescaled = (t * total - (total - kept)) / kept;
                    out.threshold = Some(py_round4(rescaled.clamp(0.05, 0.99)));
                }
            }
            out.blocking_dropped = out
                .keep
                .iter()
                .filter(|&&i| in_set(&mk.fields[i], &is_dead))
                .map(|&i| field_name(&mk.fields[i]).unwrap_or_default().to_string())
                .collect();
            out.blocking_share_pct = Some(if total != 0.0 {
                100.0 * (total - kept) / total
            } else {
                0.0
            });
            out.keep = keep;
        }
    }

    // `_drop_constant_scored_fields`
    if !constant.is_empty() {
        let is_const = |s: &str| constant.contains(s);
        let keep: Vec<usize> = out
            .keep
            .iter()
            .copied()
            .filter(|&i| !in_set(&mk.fields[i], &is_const))
            .collect();
        if !keep.is_empty() && keep.len() != out.keep.len() {
            out.constant_dropped = out
                .keep
                .iter()
                .filter(|&&i| in_set(&mk.fields[i], &is_const))
                .map(|&i| field_name(&mk.fields[i]).unwrap_or_default().to_string())
                .collect();
            out.keep = keep;
        }
    }
    out
}

/// The weighted threshold decision, one step per call (see the module doc).
pub fn decide_threshold(input: &ThresholdInput) -> ThresholdOutput {
    match input.step {
        ThresholdStep::Ladder => ThresholdOutput::Ladder {
            threshold: adaptive_threshold(&input.scorers),
        },
        ThresholdStep::Nudge => ThresholdOutput::Nudge {
            matchkeys: input
                .matchkeys
                .iter()
                .map(|mk| NudgedMatchkey {
                    threshold: nudge_threshold(mk, &input.profiles),
                })
                .collect(),
        },
        ThresholdStep::Finalize => {
            let dead = always_agreeing_fields(input.blocking.as_ref());
            let constant: HashSet<&str> = input
                .profiles
                .iter()
                .filter(|p| p.full_n_distinct.is_some_and(|n| n <= 1))
                .map(|p| p.name.as_str())
                .collect();
            ThresholdOutput::Finalize {
                matchkeys: input
                    .matchkeys
                    .iter()
                    .map(|mk| finalize_one(mk, &dead, &constant))
                    .collect(),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round4_matches_cpython_on_ties() {
        // CPython: round(0.15625, 4) == 0.1562, round(0.09375, 4) == 0.0938,
        // round(0.03125, 4) == 0.0312, round(0.96875, 4) == 0.9688.
        assert_eq!(py_round4(0.15625), 0.1562);
        assert_eq!(py_round4(0.09375), 0.0938);
        assert_eq!(py_round4(0.03125), 0.0312);
        assert_eq!(py_round4(0.96875), 0.9688);
        assert_eq!(py_round4(0.636842105263158), 0.6368);
        assert_eq!(py_round4(0.5), 0.5);
    }

    #[test]
    fn sum_is_compensated_like_cpython() {
        // CPython 3.12+: sum([0.1] * 10) == 1.0 (plain addition gives 0.9999999999999999).
        assert_eq!(py_sum(std::iter::repeat_n(0.1, 10)), 1.0);
    }

    #[test]
    fn ladder() {
        let s = |v: &[&str]| v.iter().map(|x| Some(x.to_string())).collect::<Vec<_>>();
        assert_eq!(adaptive_threshold(&s(&["exact", "exact"])), 0.95);
        assert_eq!(adaptive_threshold(&[None]), 0.95);
        assert_eq!(
            adaptive_threshold(&s(&["jaro_winkler", "record_embedding"])),
            0.70
        );
        assert_eq!(adaptive_threshold(&s(&["jaro_winkler"])), 0.85);
        assert_eq!(adaptive_threshold(&s(&["jaro_winkler", "exact"])), 0.80);
    }
}
