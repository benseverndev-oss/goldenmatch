"""Emit the identity conformance scenarios (C3 of the control-plane manifesto).

Each scenario is an ordered list of operations on an empty identity store plus
the observable state Python produces. Every implementation (Python on SQLite and
Postgres, the TypeScript port, a future Rust core) and every store backend must
reproduce ``expect``. Design:
``docs/superpowers/specs/2026-12-15-identity-transition-core-design.md`` §4.

Python is the oracle today, so ``expect`` comes from running the scenario here
against a fresh SQLite store (``goldenmatch.identity._conformance``). A behavior
change shows up as a diff in these files, which the ``ts_parity_freshness`` CI
job catches.

Output: packages/typescript/goldenmatch/tests/parity/fixtures/identity/conformance/
Run:    uv run --no-sync python packages/python/goldenmatch/scripts/emit_identity_conformance.py
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from goldenmatch.identity._conformance import run_scenario
from goldenmatch.identity.store import IdentityStore

OUT = (
    Path(__file__).resolve().parents[3]
    / "typescript" / "goldenmatch" / "tests" / "parity" / "fixtures"
    / "identity" / "conformance"
)

PK = {"source_pk_col": "pk"}


def _rows(*pks: str) -> list[dict[str, str]]:
    names = {
        "a": "Ann Smith", "b": "Ann Smyth", "c": "Ann Smithe",
        "d": "Bob Jones", "e": "Bob Jonas", "f": "Cara Diaz",
    }
    return [{"pk": p, "name": names[p]} for p in pks]


def _cluster(members: list[int], conf: float = 0.95, *, bottleneck: list[int] | None = None,
             scores: dict[tuple[int, int], float] | None = None) -> dict[str, Any]:
    """A cluster over row ordinals, with every within-cluster pair scored."""
    scores = scores or {}
    pairs = [
        [a, b, scores.get((a, b), conf)]
        for i, a in enumerate(members) for b in members[i + 1:]
    ]
    out: dict[str, Any] = {"members": members, "confidence": conf, "pair_scores": pairs}
    if bottleneck is not None:
        out["bottleneck_pair"] = bottleneck
    return out


def _resolve(run: str, rows: list[dict[str, str]], clusters: list[dict[str, Any]],
             **options: Any) -> dict[str, Any]:
    return {"op": "resolve", "run": run, "rows": rows, "clusters": clusters,
            "options": {**PK, **options}}


SCENARIOS: list[dict[str, Any]] = [
    # A.1 Create
    {
        "scenario": "create_with_singletons",
        "semantic": "A.1",
        "rule": "Each new cluster becomes one entity; with emit_singletons, so does each singleton.",
        "ops": [_resolve("r1", _rows("a", "b", "c"), [_cluster([0, 1]), _cluster([2], 1.0)])],
    },
    {
        "scenario": "create_without_singletons",
        "semantic": "A.1",
        "rule": "With emit_singletons off, a singleton cluster creates no entity.",
        "ops": [_resolve("r1", _rows("a", "b", "c"), [_cluster([0, 1]), _cluster([2], 1.0)],
                         emit_singletons=False)],
    },
    # A.2 Absorb
    {
        "scenario": "absorb_new_record",
        "semantic": "A.2",
        "rule": "A cluster overlapping exactly one entity adds only its new records to that entity.",
        "ops": [
            _resolve("r1", _rows("a", "b"), [_cluster([0, 1])]),
            _resolve("r2", _rows("a", "c"), [_cluster([0, 1], 0.9)]),
        ],
    },
    # A.3 Merge winner
    {
        "scenario": "merge_most_members_wins",
        "semantic": "A.3",
        "rule": ("A cluster spanning several entities merges them into the one holding the most of "
                 "the cluster's records, even when another entity is older."),
        "ops": [
            _resolve("r1", _rows("d"), [_cluster([0], 1.0)]),            # older, 1 record
            _resolve("r2", _rows("a", "b"), [_cluster([0, 1])]),         # newer, 2 records
            _resolve("r3", _rows("a", "b", "d"), [_cluster([0, 1, 2], 0.9)]),
        ],
    },
    {
        "scenario": "merge_tie_oldest_wins",
        "semantic": "A.3",
        "rule": "On a tie in the cluster's records, the entity created first wins the merge.",
        "ops": [
            _resolve("r1", _rows("a"), [_cluster([0], 1.0)]),            # older
            _resolve("r2", _rows("b"), [_cluster([0], 1.0)]),            # newer
            _resolve("r3", _rows("a", "b"), [_cluster([0, 1], 0.9)]),
        ],
    },
    # A.4 Re-observation and replay
    {
        "scenario": "reobserve_new_run_writes_nothing",
        "semantic": "A.4",
        "rule": ("Resolving an unchanged cluster under a new run name writes no entity, event or "
                 "edge (#2197): only records a run actually adds get evidence."),
        "ops": [_resolve(r, _rows("a", "b"), [_cluster([0, 1])]) for r in ("r1", "r2", "r3")],
    },
    {
        "scenario": "replay_same_run_is_noop",
        "semantic": "A.4",
        "rule": "Replaying a run under the same run name changes nothing.",
        "ops": [_resolve("r1", _rows("a", "b"), [_cluster([0, 1])]) for _ in range(2)],
    },
    # A.5 Weak-cluster conflict
    {
        "scenario": "weak_cluster_flags_bottleneck",
        "semantic": "A.5",
        "rule": ("A cluster whose confidence is below weak_confidence_threshold flags its "
                 "bottleneck pair as conflicts_with, scored with that pair's score."),
        "ops": [_resolve("r1", _rows("a", "b", "c"),
                         [_cluster([0, 1, 2], 0.5, bottleneck=[1, 2], scores={(1, 2): 0.5})])],
    },
    {
        "scenario": "weak_threshold_zero_disables",
        "semantic": "A.5",
        "rule": "weak_confidence_threshold 0 turns the weak-cluster conflict off.",
        "ops": [_resolve("r1", _rows("a", "b", "c"),
                         [_cluster([0, 1, 2], 0.5, bottleneck=[1, 2], scores={(1, 2): 0.5})],
                         weak_confidence_threshold=0)],
    },
    # A.6 Merge with prior conflict
    {
        "scenario": "merge_carries_prior_conflict",
        "semantic": "A.6",
        "rule": ("When a merge retires an entity that holds a conflicts_with edge, the winner gets "
                 "a copy of that edge, reason carried_forward_from_merge."),
        "ops": [
            _resolve("r1", _rows("a", "b", "c"), [_cluster([0, 1, 2])]),
            _resolve("r2", _rows("d", "e"),
                     [_cluster([0, 1], 0.5, bottleneck=[0, 1], scores={(0, 1): 0.5})]),
            _resolve("r3", _rows("a", "b", "c", "d", "e"), [_cluster([0, 1, 2, 3, 4], 0.9)]),
        ],
    },
    # A.13 Record ids
    {
        "scenario": "record_id_from_source_and_pk",
        "semantic": "A.13",
        "rule": "With a primary-key column, a record's id is '<source>:<pk>'.",
        "ops": [_resolve("r1", _rows("a", "b"), [_cluster([0, 1])], source="crm")],
    },
    {
        "scenario": "record_id_from_content_without_pk",
        "semantic": "A.13",
        "rule": ("Without a primary-key column, a record's id is derived from its content, so the "
                 "same content resolves to the same record on a later run."),
        "ops": [
            _resolve("r1", _rows("a", "b"), [_cluster([0, 1])], source_pk_col=None),
            _resolve("r2", _rows("a", "b"), [_cluster([0, 1])], source_pk_col=None),
        ],
    },
]


def emit() -> list[str]:
    OUT.mkdir(parents=True, exist_ok=True)
    names = []
    for scenario in SCENARIOS:
        with tempfile.TemporaryDirectory() as tmp:
            store = IdentityStore(backend="sqlite", path=str(Path(tmp) / "identity.db"))
            try:
                expect = run_scenario(scenario, store)
            finally:
                store.close()
        name = scenario["scenario"]
        (OUT / f"{name}.json").write_text(
            json.dumps({**scenario, "expect": expect}, indent=2, sort_keys=False) + "\n"
        )
        names.append(name)
    # The index lets each runner check it ran every scenario and no stale file.
    (OUT / "index.json").write_text(json.dumps({"scenarios": names}, indent=2) + "\n")
    return names


if __name__ == "__main__":
    written = emit()
    print(f"Wrote {len(written)} identity conformance scenarios to {OUT}")
