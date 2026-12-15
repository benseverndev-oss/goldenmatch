//! Identity-transition decisions for resolve clusters.
//!
//! The one owner of the rule that decides what a resolve cluster does to the
//! identity graph: create a new entity, absorb records into the one entity that
//! already holds some of them, or merge several entities into a winner. The
//! rules are written down in `context-network/architecture/identity-transitions.md`
//! and checked by the identity conformance suite. The pure-Python
//! `goldenmatch.identity.transitions.decide_cluster` is the fallback and must
//! decide the same way.
//!
//! Nothing here touches a store, reads a clock or mints an id. Input and output
//! are integers, so a host can decide a whole chunk of clusters in one call
//! without sending record or entity ids across the boundary:
//!
//! - a cluster is a run of member slots (`member_offsets`, CSR style);
//! - each member slot carries its owner (`owner`): [`NO_RECORD`] when the member
//!   has no record id, [`UNOWNED`] when no entity holds its record yet, else an
//!   index into the host's entity table;
//! - an owned member also carries `owned_record`, an index that is equal for two
//!   members with the same record id, so a record counts once per cluster;
//! - `entity_age_rank[e]` orders entities by age, oldest lowest. Equal ranks are
//!   a tie, which goes to the entity seen first in the cluster.

pub mod ops;
#[cfg(feature = "json")]
pub mod ops_json;

/// `owner` value for a member with no record id. It is skipped.
pub const NO_RECORD: i64 = -2;
/// `owner` value for a member whose record no entity holds yet.
pub const UNOWNED: i64 = -1;

/// What a cluster does.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum Action {
    /// Nothing: no members, a suppressed singleton, or no member has a record id.
    Skip = 0,
    /// No member's record is held by an entity: mint a new one.
    Create = 1,
    /// Exactly one entity holds some of the records: add the rest to it.
    Absorb = 2,
    /// Several entities hold records: merge them into the winner.
    Merge = 3,
}

/// The decisions for a chunk of clusters, in columns.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Decisions {
    /// One per cluster.
    pub action: Vec<Action>,
    /// One per cluster: the entity the cluster resolves to (the absorbing
    /// entity, or the merge winner). `-1` for create and skip.
    pub entity: Vec<i64>,
    /// `losers[loser_offsets[c]..loser_offsets[c + 1]]` are cluster `c`'s
    /// merged-away entities, best-ranked first. Length is clusters + 1.
    pub loser_offsets: Vec<u32>,
    /// Flat loser entity indexes.
    pub losers: Vec<u32>,
    /// One per member slot: the run created, merged or newly absorbed this
    /// member's record. Always false for a skipped cluster or a member with no
    /// record id. A cluster with none changed is an unchanged re-observation
    /// and writes no evidence (#2197).
    pub changed: Vec<bool>,
}

/// Errors in the encoded input.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum DecideError {
    /// `member_offsets` is empty, does not start at 0, decreases, or does not
    /// end at the member count.
    BadOffsets,
    /// `owner` and `owned_record` have different lengths.
    LengthMismatch,
    /// An owner is below [`NO_RECORD`] or not a valid entity index, or an owned
    /// member has a negative `owned_record`.
    BadOwner { member: usize },
}

impl std::fmt::Display for DecideError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            DecideError::BadOffsets => write!(
                f,
                "member_offsets must start at 0, not decrease, and end at the member count"
            ),
            DecideError::LengthMismatch => {
                write!(f, "owner and owned_record must have the same length")
            }
            DecideError::BadOwner { member } => {
                write!(f, "member {member}: owner or owned_record is out of range")
            }
        }
    }
}

impl std::error::Error for DecideError {}

/// Decide every cluster in a chunk. See the module docs for the encoding.
pub fn decide_clusters(
    member_offsets: &[u32],
    owner: &[i64],
    owned_record: &[i64],
    entity_age_rank: &[u32],
    emit_singletons: bool,
) -> Result<Decisions, DecideError> {
    if owner.len() != owned_record.len() {
        return Err(DecideError::LengthMismatch);
    }
    if member_offsets.first() != Some(&0)
        || member_offsets.last().map(|&x| x as usize) != Some(owner.len())
        || member_offsets.windows(2).any(|w| w[0] > w[1])
    {
        return Err(DecideError::BadOffsets);
    }
    for (m, (&o, &r)) in owner.iter().zip(owned_record).enumerate() {
        let bad = o < NO_RECORD || (o >= 0 && ((o as usize) >= entity_age_rank.len() || r < 0));
        if bad {
            return Err(DecideError::BadOwner { member: m });
        }
    }

    let n_clusters = member_offsets.len() - 1;
    let mut out = Decisions {
        action: Vec::with_capacity(n_clusters),
        entity: Vec::with_capacity(n_clusters),
        loser_offsets: Vec::with_capacity(n_clusters + 1),
        losers: Vec::new(),
        changed: vec![false; owner.len()],
    };
    out.loser_offsets.push(0);

    // Reused per cluster: owned records already counted, and per-owner counts
    // in first-seen order.
    let mut seen_records: Vec<i64> = Vec::new();
    let mut counts: Vec<(u32, u32)> = Vec::new(); // (entity, count)

    for c in 0..n_clusters {
        let lo = member_offsets[c] as usize;
        let hi = member_offsets[c + 1] as usize;
        let slots = &owner[lo..hi];
        let skip = slots.is_empty()
            || (slots.len() == 1 && !emit_singletons)
            || slots.iter().all(|&o| o == NO_RECORD);
        if skip {
            out.action.push(Action::Skip);
            out.entity.push(-1);
            out.loser_offsets.push(out.losers.len() as u32);
            continue;
        }

        // Count each owned record once, per owner, owners in first-seen order.
        seen_records.clear();
        counts.clear();
        for m in lo..hi {
            if owner[m] < 0 {
                continue;
            }
            let rec = owned_record[m];
            if seen_records.contains(&rec) {
                continue;
            }
            seen_records.push(rec);
            let e = owner[m] as u32;
            match counts.iter_mut().find(|(x, _)| *x == e) {
                Some((_, n)) => *n += 1,
                None => counts.push((e, 1)),
            }
        }

        let (action, entity) = match counts.len() {
            0 => (Action::Create, -1),
            1 => (Action::Absorb, counts[0].0 as i64),
            _ => {
                // Most records first, then oldest. The sort is stable, so a full
                // tie keeps first-seen order.
                counts.sort_by_key(|&(e, n)| (std::cmp::Reverse(n), entity_age_rank[e as usize]));
                out.losers.extend(counts[1..].iter().map(|&(e, _)| e));
                (Action::Merge, counts[0].0 as i64)
            }
        };
        for m in lo..hi {
            out.changed[m] = match action {
                Action::Absorb => owner[m] == UNOWNED,
                _ => owner[m] != NO_RECORD,
            };
        }
        out.action.push(action);
        out.entity.push(entity);
        out.loser_offsets.push(out.losers.len() as u32);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    const N: i64 = NO_RECORD;
    const U: i64 = UNOWNED;

    fn one(owner: &[i64], owned: &[i64], ages: &[u32], singles: bool) -> Decisions {
        decide_clusters(&[0, owner.len() as u32], owner, owned, ages, singles).unwrap()
    }

    #[test]
    fn skips_empty_suppressed_singletons_and_recordless() {
        let d = decide_clusters(&[0, 0, 1, 3], &[U, N, N], &[-1, -1, -1], &[], false).unwrap();
        assert_eq!(d.action, vec![Action::Skip; 3]);
        assert_eq!(d.entity, vec![-1; 3]);
        assert_eq!(d.changed, vec![false; 3]);
        assert_eq!(one(&[U], &[-1], &[], true).action, vec![Action::Create]);
    }

    #[test]
    fn creates_when_nothing_is_owned() {
        let d = one(&[U, N, U], &[-1, -1, -1], &[], true);
        assert_eq!((d.action[0], d.entity[0]), (Action::Create, -1));
        assert_eq!(d.changed, vec![true, false, true]);
    }

    #[test]
    fn absorb_changes_only_unowned_members() {
        let d = one(&[0, U, 0, N], &[0, -1, 1, -1], &[0], true);
        assert_eq!((d.action[0], d.entity[0]), (Action::Absorb, 0));
        assert_eq!(d.changed, vec![false, true, false, false]);
    }

    #[test]
    fn unchanged_reobservation_has_nothing_changed() {
        let d = one(&[0, 0], &[0, 1], &[0], true);
        assert_eq!(d.action[0], Action::Absorb);
        assert!(d.changed.iter().all(|&c| !c));
    }

    #[test]
    fn merge_most_records_then_oldest_then_first_seen() {
        // entity 1 holds two records, entity 0 one, though 0 is older
        let d = one(&[0, 1, 1], &[0, 1, 2], &[0, 5], true);
        assert_eq!((d.action[0], d.entity[0]), (Action::Merge, 1));
        assert_eq!(d.losers, vec![0]);
        assert_eq!(d.changed, vec![true, true, true]);
        // equal counts: older wins
        let d = one(&[1, 0], &[0, 1], &[0, 5], true);
        assert_eq!((d.entity[0], &d.losers[..]), (0, &[1u32][..]));
        // equal counts and ages: first seen wins
        let d = one(&[1, 0, 2], &[0, 1, 2], &[3, 3, 3], true);
        assert_eq!((d.entity[0], &d.losers[..]), (1, &[0u32, 2][..]));
    }

    #[test]
    fn a_duplicate_record_counts_once() {
        // records 0 and 0 both owned by entity 1; record 1 and 2 by entity 0
        let d = one(&[1, 1, 0, 0], &[0, 0, 1, 2], &[0, 0], true);
        assert_eq!(d.entity[0], 0);
    }

    #[test]
    fn losers_are_laid_out_per_cluster() {
        let d = decide_clusters(
            &[0, 2, 3, 6],
            &[0, 1, U, 0, 1, 2],
            &[0, 1, -1, 2, 3, 4],
            &[0, 1, 2],
            true,
        )
        .unwrap();
        assert_eq!(d.action, vec![Action::Merge, Action::Create, Action::Merge]);
        assert_eq!(d.loser_offsets, vec![0, 1, 1, 3]);
        assert_eq!(d.losers, vec![1, 1, 2]);
    }

    #[test]
    fn rejects_bad_input() {
        assert_eq!(
            decide_clusters(&[0, 2], &[U], &[-1], &[], true),
            Err(DecideError::BadOffsets)
        );
        assert_eq!(
            decide_clusters(&[0, 1], &[U], &[], &[], true),
            Err(DecideError::LengthMismatch)
        );
        assert_eq!(
            decide_clusters(&[0, 1], &[3], &[0], &[0], true),
            Err(DecideError::BadOwner { member: 0 })
        );
        assert_eq!(
            decide_clusters(&[0, 1], &[0], &[-1], &[0], true),
            Err(DecideError::BadOwner { member: 0 })
        );
        assert_eq!(
            decide_clusters(&[], &[], &[], &[], true),
            Err(DecideError::BadOffsets)
        );
    }
}
