"""The pure identity-transition decisions (``goldenmatch.identity.transitions``).

No store, no clock: each test hands ``decide_cluster`` a cluster and what the store
already knows, and checks the decision. The store-backed behavior is covered by the
identity conformance suite (``test_conformance.py``).
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from goldenmatch.identity.transitions import carried_conflicts, decide_cluster

RIDS = {0: "s:a", 1: "s:b", 2: "s:c", 3: "s:d"}


def _decide(members: list[int], owners: dict[str, str] | None = None, *,
            scores: dict[tuple[int, int], float] | None = None,
            ages: dict[str, int] | None = None, confidence: float | None = 0.9,
            bottleneck: Any = None, emit_singletons: bool = True,
            threshold: float = 0.6, calls: list[str] | None = None):
    def pair_scores() -> dict[tuple[int, int], float]:
        if calls is not None:
            calls.append("pair_scores")
        return scores or {}

    return decide_cluster(
        members=members, record_id_of=RIDS, owner_of=owners or {},
        entity_age=lambda e: (ages or {})[e], pair_scores=pair_scores,
        confidence=confidence, bottleneck=bottleneck,
        emit_singletons=emit_singletons, weak_confidence_threshold=threshold,
    )


def test_skips_empty_and_suppressed_singletons() -> None:
    assert _decide([]) is None
    assert _decide([0], emit_singletons=False) is None
    assert _decide([9]) is None   # no member has a record id


def test_new_cluster_creates_with_every_scored_pair() -> None:
    d = _decide([0, 1, 2], scores={(0, 1): 0.9, (1, 2): 0.8})
    assert d is not None
    assert (d.action, d.entity, d.changed) == ("create", None, ("s:a", "s:b", "s:c"))
    assert d.same_as == (("s:a", "s:b", 0.9), ("s:b", "s:c", 0.8))


def test_absorb_writes_evidence_only_for_new_records() -> None:
    d = _decide([0, 1, 2], {"s:a": "E", "s:b": "E"},
                scores={(0, 1): 0.9, (0, 2): 0.7, (1, 2): 0.8})
    assert d is not None
    assert (d.action, d.entity, d.changed) == ("absorb", "E", ("s:c",))
    assert d.same_as == (("s:a", "s:c", 0.7), ("s:b", "s:c", 0.8))


def test_unchanged_reobservation_writes_nothing_and_skips_the_scores() -> None:
    calls: list[str] = []
    d = _decide([0, 1], {"s:a": "E", "s:b": "E"}, scores={(0, 1): 0.9},
                confidence=0.1, bottleneck=(0, 1), calls=calls)
    assert d is not None
    assert (d.action, d.structural_change, d.same_as, d.conflict) == ("absorb", False, (), None)
    assert calls == []   # #2197: never builds the pair scores


def test_merge_most_records_wins_then_oldest() -> None:
    d = _decide([0, 1, 2], {"s:a": "OLD", "s:b": "NEW", "s:c": "NEW"},
                ages={"OLD": 1, "NEW": 2})
    assert d is not None and (d.action, d.entity, d.losers) == ("merge", "NEW", ("OLD",))
    tie = _decide([0, 1], {"s:a": "NEW", "s:b": "OLD"}, ages={"OLD": 1, "NEW": 2})
    assert tie is not None and (tie.entity, tie.losers) == ("OLD", ("NEW",))


def test_weak_cluster_flags_the_bottleneck_with_its_score() -> None:
    d = _decide([0, 1, 2], scores={(1, 2): 0.4}, confidence=0.5, bottleneck=(2, 1))
    assert d is not None and d.conflict == ("s:c", "s:b", 0.4)
    assert _decide([0, 1, 2], confidence=0.5, bottleneck=(1, 2), threshold=0).conflict is None  # type: ignore[union-attr]
    assert _decide([0, 1, 2], confidence=0.7, bottleneck=(1, 2)).conflict is None  # type: ignore[union-attr]


def test_carried_conflicts_follow_loser_rank_and_skip_other_edges() -> None:
    edge = SimpleNamespace(kind="conflicts_with", record_a_id="s:a", record_b_id="s:b")
    other = SimpleNamespace(kind="same_as", record_a_id="s:a", record_b_id="s:b")
    out = carried_conflicts("W", {"L1": [other, edge], "L2": [edge]})
    # Rank order decides which loser a shared conflict is attributed to: the edge's
    # unique key keeps the first copy. It used to be set order, so it varied by run.
    assert out == [("L1", edge), ("L2", edge)]
    assert carried_conflicts("W", {"W": [edge]}) == []
