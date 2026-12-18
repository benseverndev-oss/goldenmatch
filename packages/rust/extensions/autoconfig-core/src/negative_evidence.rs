//! The negative-evidence gate (`decide_negative_evidence`): which identity-prior
//! columns auto-config promotes to negative evidence on each weighted and exact
//! matchkey, with what scorer and penalty.
//!
//! Migration M8 of `docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md`
//! (section 4, "Negative evidence"). Port oracle:
//! `promote_negative_evidence` in `goldenmatch/core/autoconfig_negative_evidence.py`.
//!
//! Per column (in the host's prior order) and per weighted / exact matchkey:
//!
//! 1. skip a column already in this matchkey's negative evidence;
//! 2. identity gate: `identity_score >= 0.75`, or an FD anchor
//!    (`fd_confidence >= 0.95`) when the name score misses;
//! 3. weighted only: the column backs some exact matchkey (anchor safety);
//! 4. not one of this matchkey's positive fields;
//! 5. not in any blocking KEY (`blocking.keys[*].fields`, passes not counted);
//! 6. the column is on the frame and its cardinality ratio is at least 0.5;
//! 7. scorer picked by column name (`phone` -> `digits_only` + `exact`,
//!    `email` / `address` -> `token_sort`, else `ensemble`);
//! 8. on the full frame, a generic (`ensemble`, no transforms) column unique
//!    on every row is a row key and is skipped (#2986);
//! 9. a generic column whose values are whole numbers compares `exact` (#3012);
//! 10. penalty 0.3, scaled by FD confidence (rounded to 4 places) for an
//!     FD-admitted column; threshold 0.4.
//!
//! An exact matchkey that gains negative evidence with no threshold gets 0.5.
//!
//! The host measures, the core decides (section 3, rule 2). Two facts read the
//! frame and cross as a `need` round-trip, asked only for the columns that
//! reach them, exactly when the Python loop would ask: the cardinality ratio
//! (`n_unique / n_rows`, nulls counted as one value; `null` when the frame lacks
//! the column or cannot count it) and the numeric-id flag (the head of the
//! column holds only whole numbers or digit strings). FD confidence
//! (`fd_identity_scores`, behind `GOLDENMATCH_FD_NEGATIVE_EVIDENCE`) is measured
//! by the host up front and crosses on the column; the core reads no environment.
//!
//! `blocking` takes any blocking config the host has (Python's `BlockingConfig`
//! dump, TS's `BlockingConfig`, or the M7 blocking builder's output): only
//! `keys[*].fields` is read, every other member is ignored.
use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::refit::pyfmt::fixed;

pub const NE_IDENTITY_SCORE_THRESHOLD: f64 = 0.75;
pub const NE_CARDINALITY_THRESHOLD: f64 = 0.5;
pub const NE_DEFAULT_THRESHOLD: f64 = 0.4;
pub const NE_DEFAULT_PENALTY: f64 = 0.3;
pub const NE_FD_ANCHOR_THRESHOLD: f64 = 0.95;
/// Threshold an exact matchkey gets when negative evidence lands on it unset.
pub const NE_EXACT_DEFAULT_THRESHOLD: f64 = 0.5;

// ---------------------------------------------------------------------------
// Wire types
// ---------------------------------------------------------------------------

/// A field reference: `{field}` (other members of a matchkey field ignored).
/// `field` is `None` for a field with no single column (`record_embedding`).
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct NeFieldRef {
    pub field: Option<String>,
}

/// As much of a matchkey as the gate reads. A full matchkey dump deserializes.
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct NeMatchkey {
    pub name: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub fields: Vec<NeFieldRef>,
    /// The negative evidence already on the matchkey, in order.
    pub negative_evidence: Option<Vec<NeFieldRef>>,
    pub threshold: Option<f64>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct NeBlockingKey {
    pub fields: Option<Vec<String>>,
}

/// Any blocking config: only `keys[*].fields` is read.
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct NeBlocking {
    pub keys: Option<Vec<NeBlockingKey>>,
}

/// One column prior, in the host's prior order.
#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct NeColumn {
    pub name: String,
    pub identity_score: f64,
    /// Strongest functional dependency the column determines (0 when the host
    /// did not measure FDs, the default).
    pub fd_confidence: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct NeInput {
    /// Rows on the frame the host measures (no promotion on an empty frame).
    pub n_rows: u64,
    /// The host measured the full frame (the row-key gate applies), not a sample.
    pub full_frame: bool,
    pub matchkeys: Vec<NeMatchkey>,
    pub blocking: Option<NeBlocking>,
    pub columns: Vec<NeColumn>,
    /// Cardinality ratios the host has answered so far (`null`: the frame
    /// lacks the column or could not count it).
    pub cardinality: BTreeMap<String, Option<f64>>,
    /// Numeric-id verdicts the host has answered so far.
    pub numeric_id: BTreeMap<String, bool>,
}

impl Default for NeInput {
    fn default() -> Self {
        Self {
            n_rows: 0,
            full_frame: true,
            matchkeys: Vec::new(),
            blocking: None,
            columns: Vec::new(),
            cardinality: BTreeMap::new(),
            numeric_id: BTreeMap::new(),
        }
    }
}

/// A promoted negative-evidence field.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct NeField {
    pub field: String,
    pub transforms: Vec<String>,
    pub scorer: String,
    pub threshold: f64,
    pub penalty: f64,
}

/// The decision for one input matchkey, in input order.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct NeMatchkeyOut {
    pub name: String,
    /// False for a matchkey type the gate does not walk (probabilistic): the
    /// host keeps it as it is.
    pub walked: bool,
    /// Appended after the matchkey's existing negative evidence.
    pub add: Vec<NeField>,
    /// The matchkey's threshold after the gate.
    pub threshold: Option<f64>,
    /// Columns skipped as row keys (for the host's log line).
    pub row_keys: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum NeOutput {
    /// Measure these on the frame, add them to the input, call again.
    Need {
        cardinality: Vec<String>,
        numeric_id: Vec<String>,
    },
    Decided {
        /// No promotion was attempted (empty frame or no priors): the host
        /// returns its config untouched.
        unchanged: bool,
        matchkeys: Vec<NeMatchkeyOut>,
    },
}

// ---------------------------------------------------------------------------
// Decision
// ---------------------------------------------------------------------------

/// `_pick_scorer_for_column(col, "")`: name-keyed.
pub fn pick_ne_scorer(column: &str) -> (Vec<String>, &'static str) {
    let n = column.to_lowercase();
    if n.contains("phone") {
        return (vec!["digits_only".to_string()], "exact");
    }
    if n.contains("email") || n.contains("address") || n.contains("addr") {
        return (Vec::new(), "token_sort");
    }
    (Vec::new(), "ensemble")
}

fn in_fields(col: &str, fields: &[NeFieldRef]) -> bool {
    fields.iter().any(|f| f.field.as_deref() == Some(col))
}

fn in_blocking(col: &str, blocking: Option<&NeBlocking>) -> bool {
    let Some(b) = blocking else { return false };
    b.keys
        .iter()
        .flatten()
        .any(|k| k.fields.iter().flatten().any(|f| f == col))
}

/// Python `round(x, 4)`: correctly rounded on the exact value, read back.
fn round4(x: f64) -> f64 {
    fixed(x, 4).parse().unwrap_or(x)
}

/// The negative-evidence promotion of `promote_negative_evidence`.
pub fn decide_negative_evidence(input: &NeInput) -> NeOutput {
    if input.n_rows == 0 || input.columns.is_empty() {
        return NeOutput::Decided {
            unchanged: true,
            matchkeys: Vec::new(),
        };
    }
    let exact_anchor = |col: &str| {
        input
            .matchkeys
            .iter()
            .any(|mk| mk.kind == "exact" && in_fields(col, &mk.fields))
    };
    let blocking = input.blocking.as_ref();

    let mut need_card: Vec<String> = Vec::new();
    let mut need_num: Vec<String> = Vec::new();
    let mut out = Vec::with_capacity(input.matchkeys.len());

    for mk in &input.matchkeys {
        if mk.kind != "weighted" && mk.kind != "exact" {
            out.push(NeMatchkeyOut {
                name: mk.name.clone(),
                walked: false,
                add: Vec::new(),
                threshold: mk.threshold,
                row_keys: Vec::new(),
            });
            continue;
        }
        let existing: &[NeFieldRef] = mk.negative_evidence.as_deref().unwrap_or(&[]);
        let mut existing_names: Vec<&str> = Vec::new();
        for n in existing {
            if let Some(f) = n.field.as_deref() {
                if !existing_names.contains(&f) {
                    existing_names.push(f);
                }
            }
        }
        // Python sizes the set over the field values (None counts once).
        let existing_set_len =
            existing_names.len() + usize::from(existing.iter().any(|n| n.field.is_none()));

        let mut add = Vec::new();
        let mut row_keys = Vec::new();
        for c in &input.columns {
            let col = c.name.as_str();
            if existing_names.contains(&col) {
                continue;
            }
            let via_fd = c.identity_score < NE_IDENTITY_SCORE_THRESHOLD
                && c.fd_confidence >= NE_FD_ANCHOR_THRESHOLD;
            if c.identity_score < NE_IDENTITY_SCORE_THRESHOLD && !via_fd {
                continue;
            }
            if mk.kind == "weighted" && !exact_anchor(col) {
                continue;
            }
            if in_fields(col, &mk.fields) {
                continue;
            }
            if in_blocking(col, blocking) {
                continue;
            }
            let ratio = match input.cardinality.get(col) {
                None => {
                    if !need_card.iter().any(|x| x == col) {
                        need_card.push(col.to_string());
                    }
                    continue;
                }
                Some(None) => continue,
                Some(Some(r)) => *r,
            };
            if ratio < NE_CARDINALITY_THRESHOLD {
                continue;
            }
            let (transforms, mut scorer) = pick_ne_scorer(col);
            let generic = scorer == "ensemble" && transforms.is_empty();
            if input.full_frame && ratio >= 1.0 && generic {
                row_keys.push(col.to_string());
                continue;
            }
            if generic {
                match input.numeric_id.get(col) {
                    None => {
                        if !need_num.iter().any(|x| x == col) {
                            need_num.push(col.to_string());
                        }
                        continue;
                    }
                    Some(true) => scorer = "exact",
                    Some(false) => {}
                }
            }
            let penalty = if via_fd {
                round4(NE_DEFAULT_PENALTY * c.fd_confidence)
            } else {
                NE_DEFAULT_PENALTY
            };
            add.push(NeField {
                field: col.to_string(),
                transforms,
                scorer: scorer.to_string(),
                threshold: NE_DEFAULT_THRESHOLD,
                penalty,
            });
        }

        let mut threshold = mk.threshold;
        if mk.kind == "exact"
            && existing.len() + add.len() > existing_set_len
            && threshold.is_none()
        {
            threshold = Some(NE_EXACT_DEFAULT_THRESHOLD);
        }
        out.push(NeMatchkeyOut {
            name: mk.name.clone(),
            walked: true,
            add,
            threshold,
            row_keys,
        });
    }

    if !(need_card.is_empty() && need_num.is_empty()) {
        return NeOutput::Need {
            cardinality: need_card,
            numeric_id: need_num,
        };
    }
    NeOutput::Decided {
        unchanged: false,
        matchkeys: out,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk(name: &str, kind: &str, fields: &[&str]) -> NeMatchkey {
        NeMatchkey {
            name: name.into(),
            kind: kind.into(),
            fields: fields
                .iter()
                .map(|f| NeFieldRef {
                    field: Some(f.to_string()),
                })
                .collect(),
            negative_evidence: None,
            threshold: if kind == "weighted" { Some(0.8) } else { None },
        }
    }

    fn col(name: &str, score: f64) -> NeColumn {
        NeColumn {
            name: name.into(),
            identity_score: score,
            fd_confidence: 0.0,
        }
    }

    #[test]
    fn asks_then_promotes_phone_on_both_keys() {
        let mut input = NeInput {
            n_rows: 100,
            matchkeys: vec![
                mk("exact_email", "exact", &["email"]),
                mk("exact_phone", "exact", &["phone"]),
                mk("fuzzy", "weighted", &["first_name"]),
            ],
            columns: vec![col("phone", 0.9), col("email", 0.9)],
            ..NeInput::default()
        };
        let NeOutput::Need { cardinality, .. } = decide_negative_evidence(&input) else {
            panic!("expected a need");
        };
        assert_eq!(cardinality, ["phone", "email"]);
        input.cardinality.insert("phone".into(), Some(0.8));
        input.cardinality.insert("email".into(), Some(0.9));
        let NeOutput::Decided { matchkeys, .. } = decide_negative_evidence(&input) else {
            panic!("expected a decision");
        };
        assert_eq!(matchkeys[0].add[0].field, "phone");
        assert_eq!(matchkeys[0].threshold, Some(0.5));
        assert_eq!(matchkeys[2].add.len(), 2);
    }

    #[test]
    fn row_key_and_numeric_id() {
        let mut input = NeInput {
            n_rows: 10,
            matchkeys: vec![mk("exact_a", "exact", &["a"])],
            columns: vec![col("id", 0.9), col("acct", 0.9)],
            ..NeInput::default()
        };
        input.cardinality.insert("id".into(), Some(1.0));
        input.cardinality.insert("acct".into(), Some(0.7));
        let NeOutput::Need { numeric_id, .. } = decide_negative_evidence(&input) else {
            panic!("expected the numeric-id need");
        };
        assert_eq!(numeric_id, ["acct"]);
        input.numeric_id.insert("acct".into(), true);
        let NeOutput::Decided { matchkeys, .. } = decide_negative_evidence(&input) else {
            panic!("expected a decision");
        };
        assert_eq!(matchkeys[0].row_keys, ["id"]);
        assert_eq!(matchkeys[0].add[0].scorer, "exact");
    }

    #[test]
    fn fd_penalty_rounds_like_python() {
        assert_eq!(round4(0.3 * 0.9512), 0.2854);
        assert_eq!(round4(0.3 * 0.97), 0.291);
    }
}
