"""Conflict mediation workflow -- Identity v3 (#1113, epic #1108).

Resolution flags weak links as ``conflicts_with`` evidence edges (a cluster's
weak bottleneck pair, and conflicts carried forward through a merge). These edges
are *intra-entity*: both records sit inside ONE entity, and the conflict asks
"is this entity an over-merge?". Today they pile up in the conflicts feed with no
way for a steward to actually adjudicate them -- so the same conflict resurfaces
every run.

This module is the mediation workflow on top of that feed:

1. **Queue** (``open_conflicts``) -- the ``conflicts_with`` edges a steward still
   has to act on: every conflict pair MINUS the ones already given a terminal
   verdict (same / distinct). Deferred conflicts stay in the queue.
2. **Adjudicate** (``mediate_conflict``) -- record a steward's verdict and act on
   it:
     * ``same``     -> confirmed one person: keep the entity intact (dismiss).
     * ``distinct`` -> confirmed over-merge: split the conflicting record out
       into its own identity (``manual_split``).
     * ``defer``    -> needs more info: stays open, but the decision is logged.
   Every verdict is persisted as a durable ``mediation_verdict`` evidence edge
   (so it survives, suppresses re-surfacing, and is auditable) plus a
   ``CONFLICT_MEDIATED`` event.
3. **Audit** (``pair_verdict`` / ``mediation_summary``) -- the current verdict on
   a pair and a roll-up of the queue's state.

Reuses the existing store + ``manual_split``; adds no schema migration (the new
edge / event kinds are values in existing ``kind`` columns).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from goldenmatch.identity.manual_ops import manual_op
from goldenmatch.identity.model import (
    EdgeKind,
    EventKind,
    EvidenceEdge,
    IdentityEvent,
    canon_record_pair,
)

if TYPE_CHECKING:
    from goldenmatch.config.schemas import MediationConfig
    from goldenmatch.identity.store import IdentityStore


class ConflictResolution(StrEnum):
    SAME = "same"          # confirmed one person -> keep entity intact
    DISTINCT = "distinct"  # confirmed over-merge -> split the record out
    DEFER = "defer"        # needs more info -> stays open


@dataclass
class ConflictItem:
    """One open conflict awaiting a steward verdict."""

    record_a_id: str
    record_b_id: str
    entity_id: str | None      # the entity both records currently sit in
    score: float | None
    matchkey_name: str | None
    run_name: str | None
    reason: str | None         # why it was flagged (from the edge's negative_evidence)
    recorded_at: datetime
    deferred: bool = False     # a prior ``defer`` verdict is in effect

    @property
    def pair(self) -> tuple[str, str]:
        return canon_record_pair(self.record_a_id, self.record_b_id)


@dataclass
class MediationVerdict:
    record_a_id: str
    record_b_id: str
    resolution: str
    steward: str | None
    reason: str | None
    resolved_at: datetime

    @property
    def pair(self) -> tuple[str, str]:
        return canon_record_pair(self.record_a_id, self.record_b_id)


# ── Verdict storage / lookup ────────────────────────────────────────────────


def _verdict_rows(store: IdentityStore, dataset: str | None) -> list[list[str]]:
    """``[a, b, resolution]`` per verdict edge, newest first (``edges_by_kind`` is
    ``recorded_at DESC``), for identity-core to pick the latest per pair."""
    return [
        [e.record_a_id, e.record_b_id, str((e.negative_evidence or {}).get("resolution", ""))]
        for e in store.edges_by_kind(EdgeKind.MEDIATION_VERDICT.value, dataset=dataset)
    ]


def _classify(
    store: IdentityStore,
    dataset: str | None,
    conflicts: list[EvidenceEdge],
    include_deferred: bool,
) -> dict[str, Any]:
    """identity-core's open-conflict items (indexes into ``conflicts``) and the
    summary counts. One item per canonical pair (the newest edge); ``same`` and
    ``distinct`` close a pair; ``defer`` keeps it open but marked."""
    return manual_op({
        "op": "conflicts",
        "conflicts": [[e.record_a_id, e.record_b_id] for e in conflicts],
        "verdicts": _verdict_rows(store, dataset),
        "include_deferred": include_deferred,
    })


def pair_verdict(
    store: IdentityStore,
    record_a_id: str,
    record_b_id: str,
    *,
    dataset: str | None = None,
) -> ConflictResolution | None:
    """The current verdict on a record pair, or ``None`` if never mediated."""
    decision = manual_op({
        "op": "pair_verdict", "a": record_a_id, "b": record_b_id,
        "verdicts": _verdict_rows(store, dataset),
    })
    res = decision.get("resolution")
    return ConflictResolution(res) if res else None


# ── Queue ───────────────────────────────────────────────────────────────────


def open_conflicts(
    store: IdentityStore,
    *,
    dataset: str | None = None,
    include_deferred: bool = True,
) -> list[ConflictItem]:
    """The conflicts a steward still has to act on.

    Every ``conflicts_with`` edge MINUS pairs with a terminal verdict
    (same / distinct). One item per canonical record pair (the most recent edge
    wins if a pair was flagged in several runs). ``include_deferred=False`` also
    hides pairs already marked ``defer``.
    """
    conflicts = store.find_conflicts(dataset=dataset)  # recorded_at DESC
    decision = _classify(store, dataset, conflicts, include_deferred)
    items: list[ConflictItem] = []
    for item in decision["items"]:
        e = conflicts[item["index"]]
        deferred = bool(item["deferred"])
        ne = e.negative_evidence or {}
        items.append(ConflictItem(
            record_a_id=e.record_a_id,
            record_b_id=e.record_b_id,
            entity_id=store.find_entity_by_record(e.record_a_id),
            score=e.score,
            matchkey_name=e.matchkey_name,
            run_name=e.run_name,
            reason=ne.get("reason"),
            recorded_at=e.recorded_at,
            deferred=deferred,
        ))
    return items


# ── Adjudicate ──────────────────────────────────────────────────────────────


def mediate_conflict(
    store: IdentityStore,
    record_a_id: str,
    record_b_id: str,
    resolution: str | ConflictResolution,
    *,
    steward: str | None = None,
    reason: str | None = None,
    dataset: str | None = None,
    apply: bool = True,
    config: MediationConfig | None = None,
    actor: str | None = None,
    trust: float | None = None,
) -> dict[str, Any]:
    """Record a steward's verdict on a conflict pair and act on it.

    ``same`` keeps the entity intact; ``distinct`` splits ``record_b_id`` out of
    its entity into a new identity (when ``apply``); ``defer`` only logs. The
    verdict is always persisted as a ``mediation_verdict`` edge + a
    ``CONFLICT_MEDIATED`` event, so it is durable and auditable and stops the
    conflict re-surfacing in :func:`open_conflicts`.

    ``config`` (a ``MediationConfig``) supplies the ``apply`` default; an explicit
    ``apply`` keyword always wins.
    """
    if config is not None and apply is True:
        apply = config.auto_apply

    entity_id = (
        store.find_entity_by_record(record_a_id)
        or store.find_entity_by_record(record_b_id)
    )
    # Only split record_b if it's actually in this entity (idempotent).
    rec_b = store.get_record(record_b_id) if entity_id is not None else None
    decision = manual_op({
        "op": "mediate",
        "resolution": str(resolution),
        "apply": bool(apply),
        "entity_known": entity_id is not None,
        "record_b_in_entity": rec_b is not None and rec_b.entity_id == entity_id,
    })
    if decision.get("error") == "invalid_resolution":
        raise ValueError(
            f"Invalid resolution {resolution!r}; must be one of "
            f"{[r.value for r in ConflictResolution]}"
        )
    if "error" in decision:
        raise RuntimeError(f"identity-core refused a mediation: {decision}")
    res = ConflictResolution(decision["resolution"])
    now = datetime.now()
    # Provenance (#1075/#1078): attribute the verdict. Falls back to the steward
    # id when no explicit actor is given.
    actor = actor or (f"steward:{steward}" if steward else None)
    # Unique run_name per call so re-mediating a pair appends a new verdict
    # (the UNIQUE(entity, a, b, kind, run_name) constraint won't no-op it) and
    # the latest wins in _latest_verdicts.
    verdict_run = f"mediation:{now.isoformat()}"

    # 1. Persist the durable verdict edge.
    store.add_edge(EvidenceEdge(
        entity_id=entity_id or "",
        record_a_id=record_a_id,
        record_b_id=record_b_id,
        kind=EdgeKind.MEDIATION_VERDICT.value,
        score=None,
        negative_evidence={
            "resolution": res.value,
            "steward": steward,
            "reason": reason,
        },
        run_name=verdict_run,
        dataset=dataset,
        actor=actor,
        trust=trust,
        recorded_at=now,
    ))

    # 2. Act on it.
    action: dict[str, Any] = {"type": "none"}
    if decision["split"]:
        from goldenmatch.identity.query import manual_split

        assert entity_id is not None
        split = manual_split(
            store, entity_id, [record_b_id],
            reason=reason or "conflict_mediation:distinct",
            run_name=verdict_run,
            actor=actor, trust=trust,
        )
        action = {"type": "split", **split}

    # 3. Audit event on the (origin) entity.
    if entity_id is not None:
        store.emit_event(IdentityEvent(
            entity_id=entity_id,
            kind=EventKind.CONFLICT_MEDIATED.value,
            payload={
                "record_a_id": record_a_id,
                "record_b_id": record_b_id,
                "resolution": res.value,
                "steward": steward,
                "reason": reason,
                "action": action.get("type"),
            },
            run_name=verdict_run,
            dataset=dataset,
            actor=actor,
            trust=trust,
            recorded_at=now,
        ))

    return {
        "record_a_id": record_a_id,
        "record_b_id": record_b_id,
        "resolution": res.value,
        "entity_id": entity_id,
        "applied": apply,
        "action": action,
        "at": now.isoformat(),
    }


# ── Audit / summary ─────────────────────────────────────────────────────────


def mediation_summary(
    store: IdentityStore, *, dataset: str | None = None,
) -> dict[str, int]:
    """Roll-up of the conflict feed: how many are open, deferred, and resolved
    each way. ``open`` excludes terminally-resolved pairs; ``deferred`` is the
    subset of open with a standing ``defer`` verdict."""
    conflicts = store.find_conflicts(dataset=dataset)
    return dict(_classify(store, dataset, conflicts, True)["summary"])
