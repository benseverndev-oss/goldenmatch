//! The per-field survivorship decision: which member of one cluster supplies a
//! field's golden value, and with what confidence.
//!
//! This is the single owner of strategy semantics. `goldenmatch.core.golden.merge_field`
//! is the reference they reproduce, and the conformance corpus
//! (`tests/fixtures/survivorship_corpus.json`) holds every surface to it. The fused
//! Arrow kernel (`native/src/golden.rs::golden_fused`) calls [`decide_non_null`]
//! for every (cluster, column); the string-level [`crate::merge_field`] /
//! [`crate::merge_field_full`] call [`decide`].
//!
//! Members are cluster-LOCAL indices `0..n`. A member's value is a `code`: equal
//! values share a code, and `-1` is null. Comparing codes, not text, is what the
//! reference does (`set(v)`, `Counter`, `==` on raw values), so a mixed-type
//! column stays exact where comparing `str(v)` would not.
//!
//! Tie-breaks are the semantics, not an implementation detail: Python's `max()`
//! keeps the FIRST maximum, `Counter.most_common` and insertion-ordered dicts keep
//! first-seen order, and `sorted(..., reverse=True)` is stable. Every tally below
//! is an insertion-ordered `Vec` and every arg-max keeps the first maximum
//! ([`first_max_idx`]), never Rust's `max_by_key` (which keeps the last).
//!
//! # Allocation
//!
//! A golden stage calls this once per (cluster, field), so a heap allocation per
//! call is a real cost (it was most of TS's golden-stage overhead through wasm).
//! The hot-path entry points, [`decide_with`] and [`decide_non_null_with`], take
//! a caller-owned [`DecideScratch`] and allocate nothing once its buffers have
//! grown to the largest field seen: the non-null list and the vote tallies live
//! there, every other strategy works over indices into the caller's slices.
//! [`decide`] and [`decide_non_null`] are the same with a throwaway scratch, for
//! callers that decide once.

/// A survivorship strategy. The discriminants are the strategy ids shared with
/// Python's `_GOLDEN_STRATEGY_IDS` (the fused kernel's wire format).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum Strategy {
    MostComplete = 0,
    MajorityVote = 1,
    SourcePriority = 2,
    MostRecent = 3,
    FirstNonNull = 4,
    LongestValue = 5,
    UnanimousOrNull = 6,
    ConfidenceMajority = 7,
}

impl Strategy {
    /// Every strategy, in id order.
    pub const ALL: [Strategy; 8] = [
        Strategy::MostComplete,
        Strategy::MajorityVote,
        Strategy::SourcePriority,
        Strategy::MostRecent,
        Strategy::FirstNonNull,
        Strategy::LongestValue,
        Strategy::UnanimousOrNull,
        Strategy::ConfidenceMajority,
    ];

    /// The strategy with wire id `id`, if any.
    pub fn from_id(id: u8) -> Option<Strategy> {
        Strategy::ALL.get(id as usize).copied()
    }

    /// The strategy `merge_field` calls `name`, if any.
    pub fn from_name(name: &str) -> Option<Strategy> {
        Strategy::ALL.into_iter().find(|s| s.name() == name)
    }

    /// The name `merge_field` uses.
    pub fn name(self) -> &'static str {
        match self {
            Strategy::MostComplete => "most_complete",
            Strategy::MajorityVote => "majority_vote",
            Strategy::SourcePriority => "source_priority",
            Strategy::MostRecent => "most_recent",
            Strategy::FirstNonNull => "first_non_null",
            Strategy::LongestValue => "longest_value",
            Strategy::UnanimousOrNull => "unanimous_or_null",
            Strategy::ConfidenceMajority => "confidence_majority",
        }
    }
}

/// One field of one cluster: everything any strategy reads. Slices are indexed by
/// local member index; a strategy reads only the inputs it needs, so the others
/// may be empty.
pub struct ClusterField<'a, L: Fn(usize) -> usize> {
    /// Value code per member; `-1` is null, equal values share a code.
    pub codes: &'a [i64],
    /// `len(str(v))` of member `l`'s value, in characters (Unicode code points,
    /// as Python counts), for `most_complete` / `longest_value`.
    pub char_len: L,
    /// Quality weight per member, when quality weighting is on. A member past the
    /// end of the slice weighs 1.0, as in the reference.
    pub weights: Option<&'a [f64]>,
    /// Source code per member for `source_priority`; negative is a null source.
    pub sources: &'a [i64],
    /// `source_priority`'s priority list as source codes; a negative code is a
    /// listed source no member has.
    pub priority: &'a [i64],
    /// Date per member for `most_recent`, as an orderable integer.
    pub dates: &'a [i64],
    /// Non-zero where a member's date is null.
    pub date_null: &'a [i64],
    /// Scored edges `(a, b, score)` between members, in the order the reference
    /// iterates `pair_scores` (that order picks the representative member).
    pub edges: &'a [(usize, usize, f64)],
}

/// Caller-owned working memory for [`decide_with`] / [`decide_non_null_with`]:
/// reuse one across calls (one per thread) and a decision allocates nothing once
/// it has grown to the largest field seen.
///
/// Nothing in it carries over between calls: every buffer is cleared before it
/// is read, so a scratch reused across fields of any size decides exactly what a
/// fresh one does (`tests::reused_scratch_matches_fresh_across_sizes`).
#[derive(Debug, Default)]
pub struct DecideScratch {
    /// The non-null members `(local_idx, code)`, for [`decide_with`].
    non_null: Vec<(usize, i64)>,
    /// `(code, first member, tally)` in first-seen order, for the vote strategies.
    tally: Vec<(i64, usize, f64)>,
}

impl DecideScratch {
    /// An empty scratch; it allocates on first use.
    pub fn new() -> Self {
        Self::default()
    }
}

/// The non-null members as `(local_idx, code)`, in member order.
pub fn non_null(codes: &[i64]) -> Vec<(usize, i64)> {
    let mut out = Vec::new();
    fill_non_null(codes, &mut out);
    out
}

/// [`non_null`] into a reused buffer (cleared first).
pub fn fill_non_null(codes: &[i64], out: &mut Vec<(usize, i64)>) {
    out.clear();
    out.extend(
        codes
            .iter()
            .enumerate()
            .filter(|&(_, &c)| c != -1)
            .map(|(l, &c)| (l, c)),
    );
}

/// Decide one field: `(winning local member index, confidence)`, with `-1` for
/// no winner (a null golden value). Allocates a throwaway scratch; a caller
/// deciding many fields wants [`decide_with`].
pub fn decide<L: Fn(usize) -> usize>(
    strategy: Strategy,
    field: &ClusterField<'_, L>,
) -> (i64, f64) {
    decide_with(strategy, field, &mut DecideScratch::new())
}

/// [`decide`] over a reused [`DecideScratch`]: no allocation once it has grown.
pub fn decide_with<L: Fn(usize) -> usize>(
    strategy: Strategy,
    field: &ClusterField<'_, L>,
    scratch: &mut DecideScratch,
) -> (i64, f64) {
    let DecideScratch { non_null, tally } = scratch;
    fill_non_null(field.codes, non_null);
    decide_core(strategy, field, non_null, tally)
}

/// [`decide`] with the non-null members already computed (`non_null(field.codes)`),
/// so a caller that needs them anyway does not build them twice.
pub fn decide_non_null<L: Fn(usize) -> usize>(
    strategy: Strategy,
    field: &ClusterField<'_, L>,
    non_null: &[(usize, i64)],
) -> (i64, f64) {
    decide_non_null_with(strategy, field, non_null, &mut DecideScratch::new())
}

/// [`decide_non_null`] over a reused [`DecideScratch`] (its own non-null buffer
/// is not used; `non_null` is the caller's).
pub fn decide_non_null_with<L: Fn(usize) -> usize>(
    strategy: Strategy,
    field: &ClusterField<'_, L>,
    non_null: &[(usize, i64)],
    scratch: &mut DecideScratch,
) -> (i64, f64) {
    decide_core(strategy, field, non_null, &mut scratch.tally)
}

fn decide_core<L: Fn(usize) -> usize>(
    strategy: Strategy,
    field: &ClusterField<'_, L>,
    non_null: &[(usize, i64)],
    tally: &mut Vec<(i64, usize, f64)>,
) -> (i64, f64) {
    // merge_field's two early-outs, before any strategy: all null -> no winner;
    // one distinct non-null value -> its first member at full confidence.
    if non_null.is_empty() {
        return (-1, 0.0);
    }
    let first = non_null[0].1;
    if non_null.iter().all(|&(_, c)| c == first) {
        return (non_null[0].0 as i64, 1.0);
    }
    let w = field.weights;
    match strategy {
        Strategy::MostComplete => {
            longest_pick(field, non_null, 0.7, WeightedTieConf::ScaledByWeight)
        }
        Strategy::LongestValue => longest_pick(field, non_null, 0.5, WeightedTieConf::Flat),
        Strategy::MajorityVote => majority_vote(non_null, w, tally),
        Strategy::SourcePriority => source_priority(field),
        Strategy::MostRecent => most_recent(field),
        Strategy::FirstNonNull => first_non_null(non_null, w),
        // Members disagree (the unanimous case returned above): null, on purpose.
        // The strategy is for fields where a guessed value is worse than none.
        Strategy::UnanimousOrNull => (-1, 0.0),
        Strategy::ConfidenceMajority => {
            confidence_majority(field.codes, non_null, field.edges, w, tally)
        }
    }
}

/// The FIRST index in `0..n` whose `key` is maximal (strict `>`), as Python's
/// `max()` keeps the first maximum. `max_by_key` keeps the last and would flip a
/// tie to a different member.
pub fn first_max_idx(n: usize, key: impl Fn(usize) -> f64) -> usize {
    let mut best = 0usize;
    for i in 1..n {
        if key(i) > key(best) {
            best = i;
        }
    }
    best
}

fn weight(w: &[f64], l: usize) -> f64 {
    w.get(l).copied().unwrap_or(1.0)
}

/// The confidence on a QUALITY-WEIGHTED length tie, where `most_complete` and
/// `longest_value` part ways (they share the pick, not the confidence):
/// `most_complete` scales by the winner's weight, `longest_value` is flat 0.7.
#[derive(Clone, Copy)]
enum WeightedTieConf {
    /// `min(1.0, 0.7 * w_winner)`.
    ScaledByWeight,
    /// `0.7`.
    Flat,
}

/// Longest `str(v)` wins (`_most_complete` / `_longest_value`). A unique longest
/// scores 1.0. On a length tie: unweighted, the first longest at `tie_conf` (0.7
/// most_complete, 0.5 longest_value); weighted, the heaviest longest (first on a
/// weight tie) at the `wtie` confidence.
fn longest_pick<L: Fn(usize) -> usize>(
    field: &ClusterField<'_, L>,
    non_null: &[(usize, i64)],
    tie_conf: f64,
    wtie: WeightedTieConf,
) -> (i64, f64) {
    let len = &field.char_len;
    let max_len = non_null.iter().map(|&(l, _)| len(l)).max().unwrap_or(0);
    // One pass over the longest members, in member order: how many there are,
    // the first, and (weighted) the first of the heaviest -- the reference's
    // `longest[0]` and `max(longest, key=weight)`, without building `longest`.
    let mut n_longest = 0usize;
    let mut first = 0usize;
    let mut heaviest = 0usize;
    for &(l, _) in non_null {
        if len(l) != max_len {
            continue;
        }
        if n_longest == 0 {
            first = l;
            heaviest = l;
        } else if let Some(w) = field.weights {
            if weight(w, l) > weight(w, heaviest) {
                heaviest = l;
            }
        }
        n_longest += 1;
    }
    if n_longest == 1 {
        return (first as i64, 1.0);
    }
    match field.weights {
        None => (first as i64, tie_conf),
        Some(w) => {
            let best = heaviest;
            let conf = match wtie {
                WeightedTieConf::ScaledByWeight => (0.7 * weight(w, best)).min(1.0),
                WeightedTieConf::Flat => 0.7,
            };
            (best as i64, conf)
        }
    }
}

/// `_majority_vote`. Unweighted: the most frequent code wins, first-seen on a
/// count tie, `conf = count / n_non_null`. Weighted: the heaviest weight-sum wins,
/// first-seen on a tie, `conf = winner / total` (0.0 when total is 0). The winner
/// member is the winning code's first occurrence.
fn majority_vote(
    non_null: &[(usize, i64)],
    weights: Option<&[f64]>,
    order: &mut Vec<(i64, usize, f64)>,
) -> (i64, f64) {
    // (code, first member, tally) in first-seen order.
    order.clear();
    for &(l, c) in non_null {
        let add = weights.map_or(1.0, |w| weight(w, l));
        match order.iter_mut().find(|e| e.0 == c) {
            Some(e) => e.2 += add,
            None => order.push((c, l, add)),
        }
    }
    let best = first_max_idx(order.len(), |i| order[i].2);
    let conf = match weights {
        Some(_) => {
            let total: f64 = order.iter().map(|e| e.2).sum();
            if total > 0.0 {
                order[best].2 / total
            } else {
                0.0
            }
        }
        None => order[best].2 / non_null.len() as f64,
    };
    (order[best].1 as i64, conf)
}

/// `_first_non_null`: the first non-null member, or the heaviest when weighted
/// (first on a weight tie). Confidence 0.6 either way.
fn first_non_null(non_null: &[(usize, i64)], weights: Option<&[f64]>) -> (i64, f64) {
    match weights {
        None => (non_null[0].0 as i64, 0.6),
        Some(w) => {
            let best = non_null[first_max_idx(non_null.len(), |i| weight(w, non_null[i].0))].0;
            (best as i64, 0.6)
        }
    }
}

/// `_source_priority`. Each source is represented by its FIRST member (null value
/// or not); walking the priority list, the first source whose first member has a
/// non-null value wins at `max(0.1, 1.0 - rank * 0.1)`. A later member of the same
/// source never stands in for a null first member. No match: no winner.
fn source_priority<L: Fn(usize) -> usize>(field: &ClusterField<'_, L>) -> (i64, f64) {
    // A source's first member is the first `l` (within the members) carrying it;
    // found by scanning, so nothing is collected.
    let members = field.sources.len().min(field.codes.len());
    for (rank, &pc) in field.priority.iter().enumerate() {
        if pc < 0 {
            continue;
        }
        if let Some(l) = field.sources[..members].iter().position(|&s| s == pc) {
            if field.codes[l] != -1 {
                return (l as i64, (1.0 - rank as f64 * 0.1).max(0.1));
            }
        }
    }
    (-1, 0.0)
}

/// `_most_recent`. Among members with both a value and a date, the latest date
/// wins; on a tie the FIRST such member (Python's sort is stable), at 0.5 when two
/// or more share the latest date, else 1.0. None eligible: no winner.
fn most_recent<L: Fn(usize) -> usize>(field: &ClusterField<'_, L>) -> (i64, f64) {
    let eligible = |l: usize| {
        field.codes[l] != -1
            && field.date_null.get(l).is_some_and(|&n| n == 0)
            && l < field.dates.len()
    };
    let n = field.codes.len();
    let Some(latest) = (0..n)
        .filter(|&l| eligible(l))
        .map(|l| field.dates[l])
        .max()
    else {
        return (-1, 0.0);
    };
    let mut winner = -1i64;
    let mut ties = 0usize;
    for l in (0..n).filter(|&l| eligible(l) && field.dates[l] == latest) {
        if winner < 0 {
            winner = l as i64;
        }
        ties += 1;
    }
    (winner, if ties > 1 { 0.5 } else { 1.0 })
}

/// `_confidence_majority`. Each edge whose endpoints hold the SAME non-null code
/// adds its score to that code; the heaviest code wins (first-seen on a tie),
/// `conf = winner / total`. The winner member is endpoint `a` of the code's first
/// agreeing edge, so edge order matters. No edges, or none agreeing: the
/// (weighted) majority vote, as the reference falls back.
fn confidence_majority(
    codes: &[i64],
    non_null: &[(usize, i64)],
    edges: &[(usize, usize, f64)],
    weights: Option<&[f64]>,
    order: &mut Vec<(i64, usize, f64)>,
) -> (i64, f64) {
    order.clear();
    for &(a, b, s) in edges {
        let (Some(&va), Some(&vb)) = (codes.get(a), codes.get(b)) else {
            continue;
        };
        if va == -1 || va != vb {
            continue;
        }
        match order.iter_mut().find(|e| e.0 == va) {
            Some(e) => e.2 += s,
            None => order.push((va, a, s)),
        }
    }
    if order.is_empty() {
        return majority_vote(non_null, weights, order);
    }
    let best = first_max_idx(order.len(), |i| order[i].2);
    let total: f64 = order.iter().map(|e| e.2).sum();
    let conf = if total > 0.0 {
        order[best].2 / total
    } else {
        0.5
    };
    (order[best].1 as i64, conf)
}
