//! Manual identity operations: merge, split, claim, the claim lifecycle
//! (promote / amend / revoke) and conflict mediation.
//!
//! Each function takes what the host read from its store and returns what the
//! operation does, or why it refuses. The host does every read and write and
//! formats its own error messages from [`OpError`]. The rules are in
//! `context-network/architecture/identity-transitions.md` (B.1 to B.6) and the
//! identity conformance suite checks them; the pure-Python functions in
//! `goldenmatch.identity.manual_ops` are the fallback and must agree.

/// The status string of a live entity.
pub const ACTIVE: &str = "active";

/// Why a manual operation refuses.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OpError {
    /// Merge: the kept or the absorbed entity does not exist.
    BothMustExist,
    /// Merge: the kept entity is not active.
    WinnerNotActive,
    /// The entity the operation acts on does not exist.
    EntityNotFound,
    /// Claim / lifecycle: the target entity is not active.
    TargetNotActive,
    /// Split: no record ids were given.
    EmptyRecords,
    /// Claim: the record does not exist.
    RecordNotFound,
    /// Lifecycle: `previous_claim_id` is not an event on the entity.
    PriorClaimNotFound,
    /// Mediation: the resolution is not `same`, `distinct` or `defer`.
    InvalidResolution,
}

impl OpError {
    /// Stable code a host maps to its own message.
    pub fn code(self) -> &'static str {
        match self {
            OpError::BothMustExist => "both_must_exist",
            OpError::WinnerNotActive => "winner_not_active",
            OpError::EntityNotFound => "entity_not_found",
            OpError::TargetNotActive => "target_not_active",
            OpError::EmptyRecords => "empty_records",
            OpError::RecordNotFound => "record_not_found",
            OpError::PriorClaimNotFound => "prior_claim_not_found",
            OpError::InvalidResolution => "invalid_resolution",
        }
    }
}

fn is_active(status: Option<&str>) -> bool {
    status == Some(ACTIVE)
}

/// Merge `absorb` into `keep`. Statuses are `None` when the entity is missing.
pub fn check_merge(keep_status: Option<&str>, absorb_status: Option<&str>) -> Result<(), OpError> {
    if keep_status.is_none() || absorb_status.is_none() {
        return Err(OpError::BothMustExist);
    }
    if !is_active(keep_status) {
        return Err(OpError::WinnerNotActive);
    }
    Ok(())
}

/// Split `record_ids` out of `entity`. `owners[i]` is the entity that holds
/// `record_ids[i]` now (`None` when the record is missing). Returns, per
/// record id, whether it moves: it must belong to `entity`, and a record id
/// listed twice moves once (the first time).
pub fn split_moves(
    entity: &str,
    entity_exists: bool,
    record_ids: &[&str],
    owners: &[Option<&str>],
) -> Result<Vec<bool>, OpError> {
    if !entity_exists {
        return Err(OpError::EntityNotFound);
    }
    if record_ids.is_empty() {
        return Err(OpError::EmptyRecords);
    }
    let mut seen = std::collections::HashSet::new();
    Ok(record_ids
        .iter()
        .enumerate()
        .map(|(i, rid)| owners.get(i).copied().flatten() == Some(entity) && seen.insert(*rid))
        .collect())
}

/// What a claim does.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ClaimPlan {
    /// The record moves into the target (false: it is already there).
    pub moved: bool,
    /// The entity the record leaves gets a `claimed` event too.
    pub notify_previous: bool,
}

/// Claim a record into `target`. `record_owner` is `None` when the record does
/// not exist, `Some(None)` or `Some(Some(""))` when no entity holds it.
pub fn claim_plan(
    target: &str,
    target_status: Option<&str>,
    record_owner: Option<Option<&str>>,
) -> Result<ClaimPlan, OpError> {
    if target_status.is_none() {
        return Err(OpError::EntityNotFound);
    }
    if !is_active(target_status) {
        return Err(OpError::TargetNotActive);
    }
    let owner = record_owner.ok_or(OpError::RecordNotFound)?;
    if owner == Some(target) {
        return Ok(ClaimPlan {
            moved: false,
            notify_previous: false,
        });
    }
    Ok(ClaimPlan {
        moved: true,
        notify_previous: owner.is_some_and(|o| !o.is_empty()),
    })
}

/// Promote / amend / revoke a claim on an entity. `previous_claim_found` is
/// `None` when no previous claim id was given.
pub fn check_claim_lifecycle(
    status: Option<&str>,
    previous_claim_found: Option<bool>,
) -> Result<(), OpError> {
    if status.is_none() {
        return Err(OpError::EntityNotFound);
    }
    if !is_active(status) {
        return Err(OpError::TargetNotActive);
    }
    if previous_claim_found == Some(false) {
        return Err(OpError::PriorClaimNotFound);
    }
    Ok(())
}

/// A steward's verdict on a conflict pair.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Resolution {
    Same,
    Distinct,
    Defer,
}

impl Resolution {
    pub fn parse(s: &str) -> Option<Resolution> {
        match s {
            "same" => Some(Resolution::Same),
            "distinct" => Some(Resolution::Distinct),
            "defer" => Some(Resolution::Defer),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Resolution::Same => "same",
            Resolution::Distinct => "distinct",
            Resolution::Defer => "defer",
        }
    }

    /// `same` and `distinct` close a conflict; `defer` leaves it open.
    pub fn is_terminal(self) -> bool {
        matches!(self, Resolution::Same | Resolution::Distinct)
    }
}

/// Mediate a conflict. Returns the parsed resolution and whether record b is
/// split out of the entity: only for `distinct`, with `apply`, when the pair
/// belongs to an entity and record b is still in it.
pub fn mediation_action(
    resolution: &str,
    apply: bool,
    entity_known: bool,
    record_b_in_entity: bool,
) -> Result<(Resolution, bool), OpError> {
    let res = Resolution::parse(resolution).ok_or(OpError::InvalidResolution)?;
    let split = res == Resolution::Distinct && apply && entity_known && record_b_in_entity;
    Ok((res, split))
}

fn canon<'a>(a: &'a str, b: &'a str) -> (&'a str, &'a str) {
    if a <= b {
        (a, b)
    } else {
        (b, a)
    }
}

/// The latest verdict per canonical pair. `verdicts` is newest first; an entry
/// whose resolution is empty or unknown still counts as the latest (it is the
/// latest edge), and reads as no verdict.
fn latest_verdicts<'a>(
    verdicts: &[(&'a str, &'a str, &'a str)],
) -> std::collections::HashMap<(&'a str, &'a str), Option<Resolution>> {
    let mut out = std::collections::HashMap::new();
    for &(a, b, res) in verdicts {
        out.entry(canon(a, b))
            .or_insert_with(|| Resolution::parse(res));
    }
    out
}

/// The current verdict on a pair, `None` if never (validly) mediated.
pub fn pair_verdict(a: &str, b: &str, verdicts: &[(&str, &str, &str)]) -> Option<Resolution> {
    latest_verdicts(verdicts)
        .get(&canon(a, b))
        .copied()
        .flatten()
}

/// One open conflict: the index of its (most recent) `conflicts_with` edge and
/// whether it carries a standing `defer` verdict.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct OpenConflict {
    pub index: usize,
    pub deferred: bool,
}

/// Counts over the distinct conflict pairs.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ConflictSummary {
    pub total: usize,
    pub open: usize,
    pub deferred: usize,
    pub resolved_same: usize,
    pub resolved_distinct: usize,
}

/// The conflicts a steward still has to act on, and the summary counts.
/// `conflicts` and `verdicts` are both newest first. One item per canonical
/// pair (the newest edge); a pair with a terminal verdict is closed; a `defer`
/// verdict keeps it open but marked, and `include_deferred = false` drops it.
pub fn open_conflicts(
    conflicts: &[(&str, &str)],
    verdicts: &[(&str, &str, &str)],
    include_deferred: bool,
) -> (Vec<OpenConflict>, ConflictSummary) {
    let latest = latest_verdicts(verdicts);
    let mut seen = std::collections::HashSet::new();
    let mut items = Vec::new();
    let mut summary = ConflictSummary::default();
    for (index, &(a, b)) in conflicts.iter().enumerate() {
        let pair = canon(a, b);
        if !seen.insert(pair) {
            continue;
        }
        summary.total += 1;
        let verdict = latest.get(&pair).copied().flatten();
        match verdict {
            Some(Resolution::Same) => summary.resolved_same += 1,
            Some(Resolution::Distinct) => summary.resolved_distinct += 1,
            Some(Resolution::Defer) => {
                summary.deferred += 1;
                summary.open += 1;
            }
            None => summary.open += 1,
        }
        if verdict.is_some_and(Resolution::is_terminal) {
            continue;
        }
        let deferred = verdict == Some(Resolution::Defer);
        if deferred && !include_deferred {
            continue;
        }
        items.push(OpenConflict { index, deferred });
    }
    (items, summary)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn merge_needs_both_and_an_active_winner() {
        assert_eq!(
            check_merge(None, Some("active")),
            Err(OpError::BothMustExist)
        );
        assert_eq!(
            check_merge(Some("active"), None),
            Err(OpError::BothMustExist)
        );
        assert_eq!(
            check_merge(Some("merged"), Some("active")),
            Err(OpError::WinnerNotActive)
        );
        assert_eq!(check_merge(Some("active"), Some("merged")), Ok(()));
    }

    #[test]
    fn split_moves_owned_records_once() {
        let moves = split_moves(
            "e1",
            true,
            &["r1", "r2", "r1", "r3"],
            &[Some("e1"), Some("e2"), Some("e1"), None],
        )
        .unwrap();
        assert_eq!(moves, vec![true, false, false, false]);
        assert_eq!(
            split_moves("e1", false, &["r1"], &[Some("e1")]),
            Err(OpError::EntityNotFound)
        );
        assert_eq!(
            split_moves("e1", true, &[], &[]),
            Err(OpError::EmptyRecords)
        );
    }

    #[test]
    fn claim_plans() {
        assert_eq!(
            claim_plan("e1", None, Some(None)),
            Err(OpError::EntityNotFound)
        );
        assert_eq!(
            claim_plan("e1", Some("merged"), Some(None)),
            Err(OpError::TargetNotActive)
        );
        assert_eq!(
            claim_plan("e1", Some("active"), None),
            Err(OpError::RecordNotFound)
        );
        let stay = claim_plan("e1", Some("active"), Some(Some("e1"))).unwrap();
        assert_eq!(
            stay,
            ClaimPlan {
                moved: false,
                notify_previous: false
            }
        );
        let from = claim_plan("e1", Some("active"), Some(Some("e2"))).unwrap();
        assert_eq!(
            from,
            ClaimPlan {
                moved: true,
                notify_previous: true
            }
        );
        let loose = claim_plan("e1", Some("active"), Some(Some(""))).unwrap();
        assert_eq!(
            loose,
            ClaimPlan {
                moved: true,
                notify_previous: false
            }
        );
    }

    #[test]
    fn lifecycle_checks() {
        assert_eq!(
            check_claim_lifecycle(None, None),
            Err(OpError::EntityNotFound)
        );
        assert_eq!(
            check_claim_lifecycle(Some("retired"), None),
            Err(OpError::TargetNotActive)
        );
        assert_eq!(
            check_claim_lifecycle(Some("active"), Some(false)),
            Err(OpError::PriorClaimNotFound)
        );
        assert_eq!(check_claim_lifecycle(Some("active"), Some(true)), Ok(()));
    }

    #[test]
    fn mediation_splits_only_applied_distinct() {
        assert_eq!(
            mediation_action("bogus", true, true, true),
            Err(OpError::InvalidResolution)
        );
        assert_eq!(
            mediation_action("distinct", true, true, true),
            Ok((Resolution::Distinct, true))
        );
        assert_eq!(
            mediation_action("distinct", false, true, true),
            Ok((Resolution::Distinct, false))
        );
        assert_eq!(
            mediation_action("distinct", true, true, false),
            Ok((Resolution::Distinct, false))
        );
        assert_eq!(
            mediation_action("same", true, true, true),
            Ok((Resolution::Same, false))
        );
    }

    #[test]
    fn conflicts_dedupe_close_and_defer() {
        let conflicts = [("b", "a"), ("a", "b"), ("c", "d"), ("e", "f"), ("g", "h")];
        let verdicts = [
            ("d", "c", "same"),
            ("c", "d", "defer"),
            ("e", "f", "defer"),
            ("g", "h", "?"),
        ];
        let (items, summary) = open_conflicts(&conflicts, &verdicts, true);
        assert_eq!(
            items,
            vec![
                OpenConflict {
                    index: 0,
                    deferred: false
                },
                OpenConflict {
                    index: 3,
                    deferred: true
                },
                OpenConflict {
                    index: 4,
                    deferred: false
                },
            ]
        );
        assert_eq!(
            summary,
            ConflictSummary {
                total: 4,
                open: 3,
                deferred: 1,
                resolved_same: 1,
                resolved_distinct: 0
            }
        );
        let (items, _) = open_conflicts(&conflicts, &verdicts, false);
        assert_eq!(items.len(), 2);
        assert_eq!(pair_verdict("d", "c", &verdicts), Some(Resolution::Same));
        assert_eq!(pair_verdict("g", "h", &verdicts), None);
    }
}
