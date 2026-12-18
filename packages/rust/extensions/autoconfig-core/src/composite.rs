//! Composite identity matchkeys (design doc
//! `2026-12-16-autoconfig-decision-ownership-design.md`, migration M5).
//!
//! Port of the composite block of `autoconfig.py::build_matchkeys`: the
//! OR'd exact matchkeys that pair a person name with a date anchor.
//!
//! - `exact_identity`: the two highest-cardinality `name` columns plus every
//!   `date` / `year` column (null rate under 0.3 each), lowercased and
//!   stripped. Emitted only when at least one name and one date exist.
//! - `phonetic_identity`: the same names with `soundex` added, anchored on the
//!   date columns that are SPECIFIC (#510 scale gate): at least 150 distinct
//!   values on the host's sample, or a cardinality ratio of at least 0.2 when
//!   the host had no sample to count.
//! - `exact_identity_name`: the two highest-cardinality columns whose NAME
//!   pattern says person name (`classify_by_name`), plus the date columns,
//!   when that set differs from the cardinality pick (Febrl3's address columns
//!   classify `name` and outrank the real names).
//!
//! The host measures, the core decides (design doc §3 rule 2): the only fact
//! that reads the frame is the sample `n_unique` of each date column, which
//! crosses as `anchor_n_unique`. The decision does not depend on the per-field
//! scorer choice (M4's `decide_fields`): it reads column profiles only.
use serde::{Deserialize, Serialize};

use crate::classify::{classify_by_name, ColType};

/// One column profile, as much of `ColumnProfile` as the decision reads.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CompositeColumn {
    pub name: String,
    pub col_type: String,
    pub null_rate: f64,
    pub cardinality_ratio: f64,
    /// Distinct values of the column on the host's sample frame (`n_unique`,
    /// nulls counted as one value). Measured for date / year columns only;
    /// `None` when the host has no frame or the frame lacks the column.
    #[serde(default)]
    pub anchor_n_unique: Option<u64>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct CompositeInput {
    /// Column profiles in the host's profile order (ties keep it).
    pub columns: Vec<CompositeColumn>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CompositeField {
    pub field: String,
    pub transforms: Vec<String>,
}

/// An exact matchkey the host appends after its single-field exact keys.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CompositeMatchkey {
    pub name: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub fields: Vec<CompositeField>,
}

/// Distinct-value floor for a specific phonetic anchor (#510).
pub const PHONETIC_ANCHOR_MIN_DISTINCT: u64 = 150;
/// Cardinality-ratio fallback when the host could not count distinct values.
pub const PHONETIC_ANCHOR_MIN_RATIO: f64 = 0.2;
/// Columns at or above this null rate never join a composite.
pub const COMPOSITE_MAX_NULL_RATE: f64 = 0.3;

/// Python `sorted(..., key=cardinality_ratio, reverse=True)[:2]`: stable, so
/// equal ratios keep the host's order.
fn top_two_by_cardinality(cols: Vec<&CompositeColumn>) -> Vec<&CompositeColumn> {
    let mut cols = cols;
    cols.sort_by(|a, b| {
        b.cardinality_ratio
            .partial_cmp(&a.cardinality_ratio)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    cols.truncate(2);
    cols
}

fn field(name: &str, transforms: &[&str]) -> CompositeField {
    CompositeField {
        field: name.to_string(),
        transforms: transforms.iter().map(|t| t.to_string()).collect(),
    }
}

fn anchor_specific(c: &CompositeColumn) -> bool {
    match c.anchor_n_unique {
        Some(n) => n >= PHONETIC_ANCHOR_MIN_DISTINCT,
        None => c.cardinality_ratio >= PHONETIC_ANCHOR_MIN_RATIO,
    }
}

const LS: &[&str] = &["lowercase", "strip"];
const LSS: &[&str] = &["lowercase", "strip", "soundex"];

/// The composite identity matchkeys, in the order the host appends them.
pub fn decide_composite_matchkeys(input: &CompositeInput) -> Vec<CompositeMatchkey> {
    let cols = &input.columns;
    let low_null = |c: &&CompositeColumn| c.null_rate < COMPOSITE_MAX_NULL_RATE;

    let name_fields = top_two_by_cardinality(
        cols.iter()
            .filter(low_null)
            .filter(|c| c.col_type == "name")
            .collect(),
    );
    let date_fields: Vec<&CompositeColumn> = cols
        .iter()
        .filter(low_null)
        .filter(|c| c.col_type == "year" || c.col_type == "date")
        .collect();

    let mut out = Vec::new();
    if !name_fields.is_empty() && !date_fields.is_empty() {
        out.push(CompositeMatchkey {
            name: "exact_identity".into(),
            kind: "exact".into(),
            fields: name_fields
                .iter()
                .chain(date_fields.iter())
                .map(|c| field(&c.name, LS))
                .collect(),
        });
        let anchors: Vec<&&CompositeColumn> =
            date_fields.iter().filter(|c| anchor_specific(c)).collect();
        if !anchors.is_empty() {
            out.push(CompositeMatchkey {
                name: "phonetic_identity".into(),
                kind: "exact".into(),
                fields: name_fields
                    .iter()
                    .map(|c| field(&c.name, LSS))
                    .chain(anchors.iter().map(|c| field(&c.name, LS)))
                    .collect(),
            });
        }
    }

    let pattern_names = top_two_by_cardinality(
        cols.iter()
            .filter(low_null)
            .filter(|c| classify_by_name(&c.name) == Some(ColType::Name))
            .collect(),
    );
    let as_set = |v: &[&CompositeColumn]| -> std::collections::BTreeSet<String> {
        v.iter().map(|c| c.name.clone()).collect()
    };
    if !date_fields.is_empty()
        && !pattern_names.is_empty()
        && as_set(&pattern_names) != as_set(&name_fields)
    {
        out.push(CompositeMatchkey {
            name: "exact_identity_name".into(),
            kind: "exact".into(),
            fields: pattern_names
                .iter()
                .chain(date_fields.iter())
                .map(|c| field(&c.name, LS))
                .collect(),
        });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn col(name: &str, t: &str, card: f64, n: Option<u64>) -> CompositeColumn {
        CompositeColumn {
            name: name.into(),
            col_type: t.into(),
            null_rate: 0.0,
            cardinality_ratio: card,
            anchor_n_unique: n,
        }
    }

    #[test]
    fn person_gets_exact_and_phonetic() {
        let out = decide_composite_matchkeys(&CompositeInput {
            columns: vec![
                col("first_name", "name", 0.4, None),
                col("last_name", "name", 0.6, None),
                col("dob", "date", 0.9, Some(400)),
            ],
        });
        let names: Vec<_> = out.iter().map(|m| m.name.as_str()).collect();
        assert_eq!(names, ["exact_identity", "phonetic_identity"]);
        assert_eq!(out[0].fields[0].field, "last_name");
    }

    #[test]
    fn year_anchor_is_not_specific() {
        let out = decide_composite_matchkeys(&CompositeInput {
            columns: vec![
                col("venue", "name", 0.1, None),
                col("year", "year", 0.05, Some(40)),
            ],
        });
        let names: Vec<_> = out.iter().map(|m| m.name.as_str()).collect();
        assert_eq!(names, ["exact_identity"]);
    }
}
