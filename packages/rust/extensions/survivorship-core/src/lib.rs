//! Golden-record survivorship, pyo3-free: the single owner of strategy
//! semantics, byte-identical to `goldenmatch.core.golden.merge_field`.
//!
//! # Who calls what
//!
//! - [`decide`] is the per-field decision over interned value codes: which
//!   member wins and at what confidence, for all eight strategies with every
//!   input they read (sources, dates, quality weights, pair scores). The fused
//!   Arrow kernel (`native/src/golden.rs::golden_fused`) calls it for every
//!   (cluster, column).
//! - [`merge_field_full`] is the same decision over strings, returning value,
//!   confidence and winning member, as `merge_field` does.
//! - [`merge_field`] is the Spark tier's call: values and a strategy only.
//!
//! The conformance corpus (`tests/fixtures/survivorship_corpus.json`, emitted
//! from Python `merge_field`) holds all three, and every other surface, to one
//! answer.
//!
//! # What is refused, and why
//!
//! A survivor chosen by a different rule is a **wrong golden record that looks
//! right**: no exception, no null, just a plausible value nothing downstream can
//! flag. So where Python raises, this refuses rather than approximates:
//!
//! - `custom:*` -- arbitrary Python from a plugin registry.
//! - `source_priority` without sources, and `most_recent` without dates. Spark's
//!   [`merge_field`] never has them, so it refuses both strategies outright.
//!
//! # Ordering is semantic here, not incidental
//!
//! Python's `Counter.most_common(1)` breaks count ties by INSERTION order, and
//! `max()` over a list keeps the FIRST maximum. Every tie-break below preserves
//! first-encountered order for that reason. A `HashMap` would lose it, so the
//! vote tally is an insertion-ordered `Vec`.

/// A strategy this crate deliberately does not run, and why.
#[derive(Debug, PartialEq, Eq)]
pub struct Refused(pub String);

/// Strategies runnable from values alone -- the Spark call site's whole surface.
pub const SUPPORTED: &[&str] = &[
    "most_complete",
    "majority_vote",
    "first_non_null",
    "longest_value",
    "unanimous_or_null",
    // Falls back to count-majority when pair_scores is None, which is always
    // the case from Spark. Included because that fallback is the DOCUMENTED
    // behaviour, not because the edge-weighted form is implemented.
    "confidence_majority",
];

/// Whether [`merge_field`] can run `strategy`.
///
/// Exposed so a host refuses at PLAN time, naming the strategy, rather than
/// per row inside a distributed job.
pub fn supports(strategy: &str) -> bool {
    SUPPORTED.contains(&strategy)
}

pub mod decide;

pub use decide::Strategy;

/// Interned value codes for `values`: equal strings share a code, `None` is `-1`.
/// `merge_field` compares raw values (`set(v)`, `Counter`), and every value here
/// is a string, so string equality is the comparison.
fn codes_of(values: &[Option<&str>]) -> Vec<i64> {
    let mut seen: Vec<&str> = Vec::new();
    values
        .iter()
        .map(|v| match v {
            None => -1,
            Some(s) => match seen.iter().position(|t| t == s) {
                Some(i) => i as i64,
                None => {
                    seen.push(s);
                    (seen.len() - 1) as i64
                }
            },
        })
        .collect()
}

/// Choose the surviving value for one cluster's collected field values.
///
/// `values` is one entry per cluster member; `None` is a missing value.
/// Returns the survivor, or `None` when there is none (no non-null members, or
/// `unanimous_or_null` on a disagreement).
///
/// This is the Spark call site's whole surface: values and a strategy, nothing
/// else, so the strategies that need sources or dates are refused (see the
/// crate docs). [`merge_field_full`] takes every input.
pub fn merge_field(values: &[Option<&str>], strategy: &str) -> Result<Option<String>, Refused> {
    if strategy.starts_with("custom:") {
        return Err(refuse_custom(strategy));
    }
    if !supports(strategy) {
        return Err(Refused(match strategy {
            "source_priority" => "strategy \"source_priority\" needs a sources \
                list, which the Spark path does not supply -- Python raises \
                rather than guessing, and so does this. Guessing an order would \
                silently prefer the wrong system of record."
                .to_string(),
            "most_recent" => "strategy \"most_recent\" needs a dates list, which \
                the Spark path does not supply -- Python raises rather than \
                guessing. Without dates there is no \"recent\", and picking the \
                first row would be an arbitrary answer wearing a deterministic \
                hat."
                .to_string(),
            other => format!("unknown strategy {other:?}"),
        }));
    }
    let merged = merge_field_full(values, strategy, &FieldInputs::default())?;
    Ok(merged.value)
}

fn refuse_custom(strategy: &str) -> Refused {
    Refused(format!(
        "strategy {strategy:?} dispatches to a Python plugin, which cannot \
         run outside Python. Refused rather than approximated: a survivor \
         chosen by a different rule is a wrong golden record that looks \
         right."
    ))
}

/// Everything besides the values that a strategy can read, one entry per member
/// where it is per-member. Each is optional, as in `merge_field`.
#[derive(Default)]
pub struct FieldInputs<'a> {
    /// Source system per member (`source_priority`).
    pub sources: Option<&'a [Option<&'a str>]>,
    /// `source_priority`'s ordered list of sources.
    pub source_priority: &'a [&'a str],
    /// Date per member (`most_recent`). Compared as strings, which orders ISO
    /// dates the way Python compares them.
    pub dates: Option<&'a [Option<&'a str>]>,
    /// Quality weight per member.
    pub quality_weights: Option<&'a [f64]>,
    /// Scored member pairs `(a, b, score)`, in `pair_scores` iteration order
    /// (`confidence_majority`).
    pub pair_scores: Option<&'a [(usize, usize, f64)]>,
}

/// One field's survivor, as `merge_field` returns it.
#[derive(Debug, Clone, PartialEq)]
pub struct Merged {
    pub value: Option<String>,
    pub confidence: f64,
    /// The winning member's index into `values`.
    pub source_index: Option<usize>,
}

/// `merge_field(values, rule, sources, dates, quality_weights, pair_scores)`:
/// value, confidence and winning member, for every built-in strategy. Refuses
/// `custom:*`, an unknown strategy, and the inputs Python raises without
/// (`source_priority` with no sources, `most_recent` with no dates).
pub fn merge_field_full(
    values: &[Option<&str>],
    strategy: &str,
    inputs: &FieldInputs<'_>,
) -> Result<Merged, Refused> {
    if strategy.starts_with("custom:") {
        return Err(refuse_custom(strategy));
    }
    let Some(strat) = Strategy::from_name(strategy) else {
        return Err(Refused(format!("unknown strategy {strategy:?}")));
    };
    let codes = codes_of(values);

    // Sources and priority as codes over one shared vocabulary.
    let (mut source_codes, mut priority) = (Vec::new(), Vec::new());
    if strat == Strategy::SourcePriority {
        let Some(srcs) = inputs.sources else {
            return Err(Refused(
                "source_priority strategy requires sources list".to_string(),
            ));
        };
        let mut vocab: Vec<&str> = Vec::new();
        for s in srcs.iter().flatten() {
            if !vocab.contains(s) {
                vocab.push(s);
            }
        }
        let code = |s: &str| vocab.iter().position(|t| *t == s).map_or(-1, |i| i as i64);
        source_codes = srcs.iter().map(|s| s.map_or(-1, code)).collect();
        priority = inputs.source_priority.iter().map(|s| code(s)).collect();
    }

    // Dates as ranks: equal dates share a rank and order is kept.
    let (mut date_rank, mut date_null) = (Vec::new(), Vec::new());
    if strat == Strategy::MostRecent {
        let Some(dates) = inputs.dates else {
            return Err(Refused(
                "most_recent strategy requires dates list".to_string(),
            ));
        };
        let mut sorted: Vec<&str> = dates.iter().flatten().copied().collect();
        sorted.sort_unstable();
        sorted.dedup();
        for d in dates.iter().take(values.len()) {
            match d {
                Some(d) => {
                    date_rank.push(sorted.binary_search(d).unwrap_or(0) as i64);
                    date_null.push(0);
                }
                None => {
                    date_rank.push(0);
                    date_null.push(1);
                }
            }
        }
    }

    let field = decide::ClusterField {
        codes: &codes,
        char_len: |l: usize| values[l].map_or(0, |s| s.chars().count()),
        weights: inputs.quality_weights,
        sources: &source_codes,
        priority: &priority,
        dates: &date_rank,
        date_null: &date_null,
        edges: inputs.pair_scores.unwrap_or(&[]),
    };
    let (idx, confidence) = decide::decide(strat, &field);
    let source_index = usize::try_from(idx).ok();
    Ok(Merged {
        value: source_index.and_then(|i| values[i]).map(str::to_string),
        confidence,
        source_index,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn m(vals: &[Option<&str>], s: &str) -> Option<String> {
        merge_field(vals, s).unwrap()
    }

    #[test]
    fn all_null_yields_none_for_every_strategy() {
        for s in SUPPORTED {
            assert_eq!(m(&[None, None], s), None, "{s}");
        }
    }

    #[test]
    fn a_single_distinct_value_wins_regardless_of_strategy() {
        // merge_field's early-out, before any strategy runs.
        for s in SUPPORTED {
            assert_eq!(m(&[Some("a"), None, Some("a")], s), Some("a".into()), "{s}");
        }
    }

    #[test]
    fn most_complete_takes_the_longest_then_first() {
        assert_eq!(
            m(&[Some("ab"), Some("abcd")], "most_complete"),
            Some("abcd".into())
        );
        // Tie -> FIRST, matching Python's longest[0].
        assert_eq!(
            m(&[Some("ab"), Some("cd")], "most_complete"),
            Some("ab".into())
        );
    }

    #[test]
    fn length_is_counted_in_characters_not_bytes() {
        // "café" is 4 chars / 5 bytes; "abcde" is 5 chars / 5 bytes. A byte
        // comparison would call these tied and take the first.
        assert_eq!(
            m(&[Some("café"), Some("abcde")], "longest_value"),
            Some("abcde".into())
        );
    }

    #[test]
    fn majority_vote_breaks_count_ties_by_first_seen() {
        assert_eq!(
            m(&[Some("b"), Some("a"), Some("a")], "majority_vote"),
            Some("a".into())
        );
        // 1-1 tie: Python's Counter.most_common keeps insertion order, so "b".
        assert_eq!(
            m(&[Some("b"), Some("a")], "majority_vote"),
            Some("b".into())
        );
    }

    #[test]
    fn confidence_majority_falls_back_to_count_majority() {
        // Without pair_scores -- which Spark never supplies -- Python documents
        // this as vanilla count-majority.
        assert_eq!(
            m(&[Some("b"), Some("a"), Some("a")], "confidence_majority"),
            Some("a".into())
        );
    }

    #[test]
    fn first_non_null_skips_leading_nulls() {
        assert_eq!(
            m(&[None, Some("x"), Some("y")], "first_non_null"),
            Some("x".into())
        );
    }

    #[test]
    fn unanimous_or_null_emits_null_on_disagreement() {
        assert_eq!(
            m(&[Some("a"), Some("a")], "unanimous_or_null"),
            Some("a".into())
        );
        // A heuristic value would be worse than none for this strategy's whole
        // use case (medical IDs, licence numbers).
        assert_eq!(m(&[Some("a"), Some("b")], "unanimous_or_null"), None);
        // Nulls are ignored: absence is not contradiction.
        assert_eq!(
            m(&[Some("a"), None, Some("a")], "unanimous_or_null"),
            Some("a".into())
        );
    }

    #[test]
    fn strategies_needing_arguments_spark_never_passes_are_refused() {
        for s in ["source_priority", "most_recent", "custom:mine", "nope"] {
            assert!(!supports(s) || s.starts_with("custom:"), "{s}");
            let err = merge_field(&[Some("a"), Some("b")], s).unwrap_err();
            assert!(!err.0.is_empty(), "{s} refused without a reason");
        }
    }

    #[test]
    fn a_refusal_beats_a_plausible_wrong_survivor() {
        // The property the refusals exist for: these must NOT quietly return a
        // value. A wrong golden record raises nothing and looks right.
        assert!(merge_field(&[Some("a"), Some("b")], "most_recent").is_err());
        assert!(merge_field(&[Some("a"), Some("b")], "source_priority").is_err());
    }
}
