"""Identity-transition decisions for resolve clusters, with no I/O.

``apply_batch`` (``resolve.py``) used to decide what a cluster does to the identity
graph in the middle of its store reads and writes. This module is the deciding
half (design ``docs/superpowers/specs/2026-12-15-identity-transition-core-design.md``
§5):

- ``decide_actions`` decides a chunk of clusters: create, absorb or merge, the
  winner and ranked losers, and the records the run changed. The rule is owned by
  the Rust ``identity-core`` crate; this calls it through the native module when
  the wheel has it, and otherwise runs ``decide_action``, the pure-Python fallback,
  which must decide the same way.
- ``with_evidence`` adds what the decided cluster writes as evidence: the
  ``same_as`` edges for the pairs the run changed and the weak-cluster conflict.
- ``decide_cluster`` is both steps for one cluster.
- ``carried_conflicts`` takes a merge's winner and the losers' recorded conflicts
  and returns the conflicts to copy onto the winner.

Nothing here touches a store, reads a clock or mints an id; ``apply_batch``
does those. The rules are written down in
``context-network/architecture/identity-transitions.md`` and checked by the
identity conformance suite.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

Action = Literal["create", "absorb", "merge"]

# What a missing entity ages as: younger than any real one, and tied with any
# other missing one, so a tie between them goes to the one seen first. The native
# core ranks missing entities the same way.
MISSING_AGE: tuple[int] = (1,)


def entity_age_key(created_at: Any) -> tuple[Any, ...]:
    """The sort key for an entity created at ``created_at`` (older sorts first);
    ``None`` for an entity the store has no node for."""
    return MISSING_AGE if created_at is None else (0, created_at)


@dataclass(frozen=True)
class ClusterAction:
    """What one cluster does to the identity graph, before its evidence.

    ``entity`` is the entity the cluster resolves to: ``None`` for ``create``
    (the caller mints the id), the existing entity for ``absorb``, the winner for
    ``merge``. ``losers`` are the merged-away entities, ranked. ``changed`` are
    the records the run created, merged or newly absorbed, in member order.
    """

    action: Action
    entity: str | None
    losers: tuple[str, ...]
    record_ids: tuple[str, ...]
    changed: tuple[str, ...]


@dataclass(frozen=True)
class ClusterDecision(ClusterAction):
    """A ``ClusterAction`` plus its evidence. ``same_as`` are the evidence edges
    as ``(record_a, record_b, score)``, in pair order, not yet canonicalized.
    ``conflict`` is the weak-cluster bottleneck edge ``(record_a, record_b,
    score)`` or ``None``.
    """

    same_as: tuple[tuple[str, str, float], ...] = ()
    conflict: tuple[str, str, float | None] | None = None

    @property
    def structural_change(self) -> bool:
        """True when the run created, merged or added a record. An unchanged
        cluster seen again writes no evidence (#2197)."""
        return bool(self.changed)


def decide_action(
    *,
    members: Sequence[int],
    record_id_of: Mapping[int, str],
    owner_of: Mapping[str, str],
    entity_age: Callable[[str], Any],
    emit_singletons: bool,
) -> ClusterAction | None:
    """Decide one cluster in pure Python. ``None`` means the cluster is skipped.

    ``record_id_of`` maps a member row to its record id. ``owner_of`` maps a
    record id to the entity that already holds it, for records the store knows.
    ``entity_age`` gives an existing entity's sort key (``entity_age_key``); it is
    only called for a merge.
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
    if not owners:
        return ClusterAction("create", None, (), record_ids, record_ids)
    if len(owners) == 1:
        changed = tuple(rid for rid in record_ids if rid not in existing)
        return ClusterAction("absorb", next(iter(owners)), (), record_ids, changed)
    # The entity holding the most of the cluster's records wins; on a tie, the
    # oldest. Counter keeps first-seen order, so a full tie (equal count and age)
    # still resolves the same way every time.
    ranked = sorted(
        Counter(existing.values()).items(),
        key=lambda kv: (-kv[1], entity_age(kv[0])),
    )
    losers = tuple(eid for eid, _ in ranked[1:])
    return ClusterAction("merge", ranked[0][0], losers, record_ids, record_ids)


_ACTIONS: tuple[Action | None, ...] = (None, "create", "absorb", "merge")


def _decide_native(
    native: Any,
    chunk: Sequence[Sequence[int]],
    record_id_of: Mapping[int, str],
    owner_of: Mapping[str, str],
    entity_created_at: Callable[[str], Any],
    emit_singletons: bool,
) -> list[ClusterAction | None]:
    """``decide_actions`` through the native core. Record and entity ids stay
    here; the core gets indexes (see ``identity-core``'s module docs)."""
    offsets = [0]
    owner: list[int] = []
    owned_record: list[int] = []
    entities: dict[str, int] = {}
    owned_records: dict[str, int] = {}
    for members in chunk:
        for m in members:
            if m not in record_id_of:
                owner.append(-2)
                owned_record.append(-1)
                continue
            rid = record_id_of[m]
            eid = owner_of.get(rid)
            if eid is None:
                owner.append(-1)
                owned_record.append(-1)
            else:
                owner.append(entities.setdefault(eid, len(entities)))
                owned_record.append(owned_records.setdefault(rid, len(owned_records)))
        offsets.append(len(owner))

    names = list(entities)
    keys = [entity_age_key(entity_created_at(e)) for e in names]
    rank_of = {k: i for i, k in enumerate(sorted(set(keys)))}
    ranks = [rank_of[k] for k in keys]

    action, entity, loser_offsets, losers, changed = native.identity_decide_clusters(
        offsets, owner, owned_record, ranks, emit_singletons,
    )
    out: list[ClusterAction | None] = []
    for c, members in enumerate(chunk):
        kind = _ACTIONS[action[c]]
        if kind is None:
            out.append(None)
            continue
        lo = offsets[c]
        record_ids = tuple(record_id_of[m] for m in members if m in record_id_of)
        changed_ids = tuple(
            record_id_of[m] for i, m in enumerate(members) if changed[lo + i]
        )
        out.append(ClusterAction(
            kind,
            names[entity[c]] if entity[c] >= 0 else None,
            tuple(names[e] for e in losers[loser_offsets[c]:loser_offsets[c + 1]]),
            record_ids,
            changed_ids,
        ))
    return out


def decide_actions(
    chunk: Sequence[Sequence[int]],
    *,
    record_id_of: Mapping[int, str],
    owner_of: Mapping[str, str],
    entity_created_at: Callable[[str], Any],
    emit_singletons: bool,
    native: bool | None = None,
) -> list[ClusterAction | None]:
    """Decide a chunk of clusters (each a list of member rows), in order.

    ``entity_created_at`` gives an existing entity's creation time, or ``None``
    when the store has no node for it. ``native=None`` uses the native core when
    the loader allows it (``GOLDENMATCH_NATIVE``); ``True`` / ``False`` force a
    path, for parity tests.
    """
    if native is None:
        from goldenmatch.core._native_loader import native_enabled

        native = native_enabled("identity", "identity_decide_clusters")
    if native:
        from goldenmatch.core._native_loader import native_module

        return _decide_native(
            native_module(), chunk, record_id_of, owner_of, entity_created_at,
            emit_singletons,
        )

    def age(eid: str) -> tuple[Any, ...]:
        return entity_age_key(entity_created_at(eid))

    return [
        decide_action(
            members=members, record_id_of=record_id_of, owner_of=owner_of,
            entity_age=age, emit_singletons=emit_singletons,
        )
        for members in chunk
    ]


def iter_decided(
    items: Iterable[tuple[Any, dict]],
    *,
    chunk_clusters: int,
    **kwargs: Any,
) -> Iterator[tuple[Any, dict, ClusterAction | None]]:
    """Yield ``(cluster_id, info, action)`` for every ``(cluster_id, info)``,
    deciding ``chunk_clusters`` clusters per ``decide_actions`` call so the
    native path costs one call per chunk, not one per cluster, and memory stays
    bounded by the chunk. ``kwargs`` go to ``decide_actions``."""
    buf: list[tuple[Any, dict]] = []

    def flush() -> Iterator[tuple[Any, dict, ClusterAction | None]]:
        decided = decide_actions(
            [list(info.get("members") or ()) for _cid, info in buf], **kwargs,
        )
        for (cid, info), action in zip(buf, decided, strict=True):
            yield cid, info, action
        buf.clear()

    for item in items:
        buf.append(item)
        if len(buf) >= chunk_clusters:
            yield from flush()
    if buf:
        yield from flush()


def with_evidence(
    action: ClusterAction,
    *,
    record_id_of: Mapping[int, str],
    pair_scores: Callable[[], Mapping[Any, float]],
    confidence: float | None,
    bottleneck: Any,
    weak_confidence_threshold: float,
) -> ClusterDecision:
    """Add a decided cluster's evidence. ``pair_scores`` returns the cluster's
    scored pairs ``{(row_a, row_b): score}``; it is only called when the run
    changed something, so an unchanged re-observation never builds it."""
    if not action.changed:
        return ClusterDecision(
            action.action, action.entity, action.losers, action.record_ids, (),
        )

    scores = pair_scores()
    changed_set = set(action.changed)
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
        action.action, action.entity, action.losers, action.record_ids,
        action.changed, tuple(same_as), conflict,
    )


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
    """``decide_action`` then ``with_evidence``, for one cluster, in pure Python."""
    action = decide_action(
        members=members, record_id_of=record_id_of, owner_of=owner_of,
        entity_age=entity_age, emit_singletons=emit_singletons,
    )
    if action is None:
        return None
    return with_evidence(
        action, record_id_of=record_id_of, pair_scores=pair_scores,
        confidence=confidence, bottleneck=bottleneck,
        weak_confidence_threshold=weak_confidence_threshold,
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
