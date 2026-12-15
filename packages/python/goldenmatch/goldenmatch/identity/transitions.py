"""Identity-transition decisions for one resolve cluster, with no I/O.

``apply_batch`` (``resolve.py``) used to decide what a cluster does to the identity
graph in the middle of its store reads and writes. This module is the deciding
half, split out (design
``docs/superpowers/specs/2026-12-15-identity-transition-core-design.md`` §5.1):

- ``decide_cluster`` takes the cluster and what the store already knows about
  its records and returns a ``ClusterDecision``: create, absorb or merge, the
  winner and losers, the records the run changed, and the evidence edges to
  write.
- ``carried_conflicts`` takes a merge's winner and the losers' recorded conflicts
  and returns the conflicts to copy onto the winner.

Nothing here touches a store, reads a clock or mints an id; ``apply_batch``
does those, in the same order as before. The rules are written down in
``context-network/architecture/identity-transitions.md`` and checked by the
identity conformance suite. Phase B moves these two functions into a shared Rust
core, which has to make the same decisions.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

Action = Literal["create", "absorb", "merge"]


@dataclass(frozen=True)
class ClusterDecision:
    """What one cluster does to the identity graph.

    ``entity`` is the entity the cluster resolves to: ``None`` for ``create``
    (the caller mints the id), the existing entity for ``absorb``, the winner for
    ``merge``. ``losers`` are the merged-away entities, ranked. ``changed`` are
    the records the run created, merged or newly absorbed; for an absorb that is
    the newly added records, in cluster order. ``same_as`` are the evidence edges
    as ``(record_a, record_b, score)``, in pair order, not yet canonicalized.
    ``conflict`` is the weak-cluster bottleneck edge ``(record_a, record_b,
    score)`` or ``None``.
    """

    action: Action
    entity: str | None
    losers: tuple[str, ...]
    record_ids: tuple[str, ...]
    changed: tuple[str, ...]
    same_as: tuple[tuple[str, str, float], ...]
    conflict: tuple[str, str, float | None] | None

    @property
    def structural_change(self) -> bool:
        """True when the run created, merged or added a record. An unchanged
        cluster seen again writes no evidence (#2197)."""
        return bool(self.changed)


def decide_cluster(
    *,
    members: Sequence[int],
    record_id_of: Mapping[int, str],
    owner_of: Mapping[str, str],
    entity_age: Callable[[str], Any],
    pair_scores: Callable[[], Mapping[Any, float]],
    confidence: float | None,
    bottleneck: Any,
    emit_singletons: bool,
    weak_confidence_threshold: float,
) -> ClusterDecision | None:
    """Decide what one cluster does. ``None`` means the cluster is skipped.

    ``record_id_of`` maps a member row to its record id. ``owner_of`` maps a
    record id to the entity that already holds it, for records the store knows.
    ``entity_age`` gives an existing entity's sort age (older first); it is only
    called for a merge. ``pair_scores`` returns the cluster's scored pairs
    ``{(row_a, row_b): score}``; it is only called when the run changed
    something, so an unchanged re-observation never builds it.
    """
    if not members:
        return None
    if len(members) == 1 and not emit_singletons:
        return None
    record_ids = tuple(record_id_of[m] for m in members if m in record_id_of)
    if not record_ids:
        return None

    existing = {rid: owner_of[rid] for rid in record_ids if rid in owner_of}
    owners = set(existing.values())
    losers: tuple[str, ...] = ()
    if not owners:
        action: Action = "create"
        entity: str | None = None
        changed = record_ids
    elif len(owners) == 1:
        action = "absorb"
        entity = next(iter(owners))
        changed = tuple(rid for rid in record_ids if rid not in existing)
    else:
        # The entity holding the most of the cluster's records wins; on a tie, the
        # oldest. Counter keeps first-seen order, so a full tie (equal count and
        # age) still resolves the same way every time.
        action = "merge"
        ranked = sorted(
            Counter(existing.values()).items(),
            key=lambda kv: (-kv[1], entity_age(kv[0])),
        )
        entity = ranked[0][0]
        losers = tuple(eid for eid, _ in ranked[1:])
        changed = record_ids

    if not changed:
        return ClusterDecision(action, entity, losers, record_ids, (), (), None)

    scores = pair_scores()
    changed_set = set(changed)
    same_as = []
    for key, score in scores.items():
        if not (isinstance(key, tuple) and len(key) == 2):
            continue
        ra = record_id_of.get(int(key[0]))
        rb = record_id_of.get(int(key[1]))
        if not ra or not rb:
            continue
        if ra not in changed_set and rb not in changed_set:
            continue
        same_as.append((ra, rb, float(score)))

    conflict = None
    if (
        weak_confidence_threshold > 0
        and confidence is not None
        and confidence < weak_confidence_threshold
        and isinstance(bottleneck, tuple)
        and len(bottleneck) == 2
    ):
        ba, bb = int(bottleneck[0]), int(bottleneck[1])
        ra = record_id_of.get(ba)
        rb = record_id_of.get(bb)
        if ra and rb:
            b_score = scores.get((min(ba, bb), max(ba, bb)))
            conflict = (ra, rb, float(b_score) if b_score is not None else None)

    return ClusterDecision(
        action, entity, losers, record_ids, changed, tuple(same_as), conflict,
    )


def carried_conflicts(
    winner: str,
    prior_conflicts: Mapping[str, Sequence[Any]],
) -> list[tuple[str, Any]]:
    """The conflicts a merge copies onto its winner: every ``conflicts_with`` edge
    a loser had, so a steward re-checks it after the merge. ``prior_conflicts``
    maps each loser, in rank order, to its edges; edges of other kinds are
    ignored. Returns ``(loser, edge)`` pairs in that order."""
    out = []
    for loser, edges in prior_conflicts.items():
        if loser == winner:
            continue
        for edge in edges:
            if edge.kind == "conflicts_with":
                out.append((loser, edge))
    return out
