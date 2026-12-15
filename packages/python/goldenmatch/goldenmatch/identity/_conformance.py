"""Run identity conformance scenarios and snapshot the result.

The identity conformance suite (design:
``docs/superpowers/specs/2026-12-15-identity-transition-core-design.md``) is a set
of language-neutral JSON scenarios: an ordered list of operations applied to an
empty store, then the expected observable state. Python generates the expected
values today (``scripts/emit_identity_conformance.py``); every implementation and
every store backend proves itself by reproducing them.

This module is the Python executor. ``run_scenario`` applies a scenario's ops to a
store and returns ``{"summaries": [...], "state": {...}}`` in the fixture's
normalized form:

- Entity ids are UUIDv7 (time-based and random), so each entity is relabeled
  ``E1``, ``E2``, ... in order of first appearance in the audit log (commit
  order). An entity with no events is labeled after those, by its smallest
  record id.
- Timestamps and database row ids are dropped. They are wall-clock or
  backend-assigned, not identity semantics.
- Floats are rounded to 6 places.
- An event id (``previous_claim_id``, a seal's ``last_event_id``, a verification's
  mismatch lists) becomes its position in the audit log, ``#0``, ``#1``, ...
- A mediation run name embeds a timestamp (``mediation:<iso>``), so it becomes
  ``mediation#1``, ``mediation#2``, ... in order of first use.

Ops refer to entities by those same labels (``"E1"``), resolved against the store
as it stands when the op runs, and to events by audit-log position.

Private on purpose: it is test infrastructure, not public API.
"""
from __future__ import annotations

from typing import Any

from goldenmatch.identity.model import EdgeKind

# Keys whose values are wall-clock or backend-assigned. Dropped from every
# normalized mapping.
_VOLATILE_KEYS = frozenset({
    "recorded_at", "created_at", "updated_at", "first_seen_at", "last_seen_at",
    "event_id", "edge_id", "seal_id", "entry_hash", "at",
    # Seal hashes fold in each event's recorded_at, so they are wall-clock too.
    "root_hash", "prev_root", "prev_seal_id",
})
# Keys whose values are event ids, normalized to audit-log positions.
_EVENT_ID_KEYS = frozenset({"previous_claim_id", "last_event_id"})
_EVENT_ID_LIST_KEYS = frozenset({"content_mismatches"})
_MEDIATION_PREFIX = "mediation:"

_DEFAULT_SOURCE = "s"


def _rows_table(rows: list[dict[str, Any]], source: str) -> Any:
    import pyarrow as pa

    cols: dict[str, list[Any]] = {}
    for name in dict.fromkeys(k for r in rows for k in r):
        cols[name] = [r.get(name) for r in rows]
    cols["__row_id__"] = list(range(len(rows)))
    cols["__source__"] = [source] * len(rows)
    return pa.table({
        k: (pa.array(v, type=pa.int64()) if k == "__row_id__" else pa.array(v))
        for k, v in cols.items()
    })


def _clusters(spec: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for cid, c in enumerate(spec):
        members = list(c["members"])
        bp = c.get("bottleneck_pair")
        out[cid] = {
            "members": members,
            "size": len(members),
            "oversized": False,
            "pair_scores": {(a, b): s for a, b, s in c.get("pair_scores", [])},
            "confidence": c.get("confidence", 1.0),
            "bottleneck_pair": tuple(bp) if bp else None,
        }
    return out


def _field_strategies(spec: dict[str, Any] | None) -> dict[str, Any] | None:
    if spec is None:
        return None
    from goldenmatch.config.schemas import GoldenFieldRule

    return {col: GoldenFieldRule(**rule) for col, rule in spec.items()}


def _op_resolve(store: Any, op: dict[str, Any]) -> dict[str, int]:
    from goldenmatch.identity.resolve import resolve_clusters

    opts = op.get("options", {})
    clusters = _clusters(op["clusters"])
    scored = [
        (a, b, s) for info in clusters.values()
        for (a, b), s in info["pair_scores"].items()
    ]
    summary = resolve_clusters(
        clusters=clusters,
        df=_rows_table(op["rows"], opts.get("source", _DEFAULT_SOURCE)),
        scored_pairs=scored,
        matchkey_name=opts.get("matchkey_name", "identity"),
        store=store,
        run_name=op["run"],
        dataset=opts.get("dataset"),
        source_pk_col=opts.get("source_pk_col"),
        emit_singletons=opts.get("emit_singletons", True),
        weak_confidence_threshold=opts.get("weak_confidence_threshold", 0.6),
        deterministic_merge_keys=opts.get("deterministic_merge_keys"),
        field_strategies=_field_strategies(opts.get("field_strategies")),
    )
    return summary.as_dict()


def _entity(store: Any, label: str) -> str:
    ids = {v: k for k, v in _labels(store).items()}
    if label not in ids:
        raise ValueError(f"no entity labeled {label!r} in the store")
    return ids[label]


def _event_id(store: Any, ref: Any) -> int | None:
    """An op's event reference: ``None`` or a position in the audit log."""
    if ref is None:
        return None
    return store.export_audit_log()[int(ref)].event_id


def _op_manual_merge(store: Any, op: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.identity.query import manual_merge

    return manual_merge(
        store, _entity(store, op["keep"]), _entity(store, op["absorb"]),
        reason=op.get("reason"), actor=op.get("actor"),
    )


def _op_manual_split(store: Any, op: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.identity.query import manual_split

    return manual_split(
        store, _entity(store, op["entity"]), list(op["records"]),
        reason=op.get("reason"), actor=op.get("actor"),
    )


def _op_claim(store: Any, op: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.identity.query import claim_record

    return claim_record(
        store, _entity(store, op["entity"]), op["record"],
        reason=op.get("reason"), actor=op.get("actor"),
    )


def _op_promote_claim(store: Any, op: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.identity.query import promote_claim

    return promote_claim(
        store, _entity(store, op["entity"]), to_claim_type=op["to_claim_type"],
        previous_claim_id=_event_id(store, op.get("previous_event")),
        evidence_ref=op.get("evidence_ref"), reason=op.get("reason"),
        actor=op.get("actor"),
    )


def _op_amend_claim(store: Any, op: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.identity.query import amend_claim

    return amend_claim(
        store, _entity(store, op["entity"]),
        previous_claim_id=_event_id(store, op.get("previous_event")),
        claim_type=op.get("claim_type"), evidence_ref=op.get("evidence_ref"),
        payload=op.get("payload"), reason=op.get("reason"), actor=op.get("actor"),
    )


def _op_revoke_claim(store: Any, op: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.identity.query import revoke_claim

    return revoke_claim(
        store, _entity(store, op["entity"]),
        previous_claim_id=_event_id(store, op.get("previous_event")),
        reason=op.get("reason"), actor=op.get("actor"),
    )


def _op_mediate(store: Any, op: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.identity.mediation import mediate_conflict

    return mediate_conflict(
        store, op["record_a"], op["record_b"], op["resolution"],
        steward=op.get("steward"), reason=op.get("reason"),
        apply=op.get("apply", True),
    )


def _op_seal(store: Any, op: dict[str, Any]) -> dict[str, Any] | None:
    from dataclasses import asdict

    from goldenmatch.identity.audit import seal_audit_log

    seal = seal_audit_log(store, actor=op.get("actor"))
    return asdict(seal) if seal is not None else None


def _op_verify(store: Any, op: dict[str, Any]) -> dict[str, Any]:
    from dataclasses import asdict

    from goldenmatch.identity.audit import verify_audit_chain

    return asdict(verify_audit_chain(store))


def _op_add_edge(store: Any, op: dict[str, Any]) -> dict[str, Any]:
    """Write one evidence edge directly. A store primitive, not a decision: it sets
    up cross-entity evidence that no resolve can produce on its own (stabilization's
    input)."""
    from goldenmatch.identity.model import EvidenceEdge

    store.add_edge(EvidenceEdge(
        entity_id=_entity(store, op["entity"]),
        record_a_id=op["record_a"], record_b_id=op["record_b"],
        kind=op["kind"], score=op.get("score"), run_name=op["run"],
    ))
    return {}


def _op_stabilize(store: Any, op: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.identity.stabilize import stabilize_identities

    report = stabilize_identities(
        store, min_runs=op.get("min_runs", 3),
        winner_strategy=op.get("winner_strategy", "most_records"),
        apply=op.get("apply", False),
    )
    return report.as_dict()


_OPS = {
    "resolve": _op_resolve,
    "manual_merge": _op_manual_merge,
    "manual_split": _op_manual_split,
    "claim": _op_claim,
    "promote_claim": _op_promote_claim,
    "amend_claim": _op_amend_claim,
    "revoke_claim": _op_revoke_claim,
    "mediate": _op_mediate,
    "seal": _op_seal,
    "verify": _op_verify,
    "add_edge": _op_add_edge,
    "stabilize": _op_stabilize,
}


def run_scenario(scenario: dict[str, Any], store: Any) -> dict[str, Any]:
    """Apply ``scenario["ops"]`` to ``store`` (expected empty) and snapshot it."""
    ops = scenario.get("ops") or []
    if not ops:
        # A scenario that runs nothing proves nothing: fail, don't pass.
        raise ValueError(f"scenario {scenario.get('scenario')!r} has no ops")
    summaries = []
    for op in ops:
        handler = _OPS.get(op["op"])
        if handler is None:
            raise ValueError(f"unknown conformance op {op['op']!r}")
        summaries.append(handler(store, op))
    norm = _normalizer(store)
    return {"summaries": [norm(x) for x in summaries], "state": snapshot(store)}


def _all_identities(store: Any) -> list[Any]:
    out, offset, page = [], 0, 1000
    while True:
        batch = store.list_identities(limit=page, offset=offset)
        out.extend(batch)
        if len(batch) < page:
            return out
        offset += page


def _labels(store: Any) -> dict[str, str]:
    """Entity id -> ``E<n>``: audit-log order, then unlogged entities by first record."""
    labels: dict[str, str] = {}
    for ev in store.export_audit_log():
        if ev.entity_id not in labels:
            labels[ev.entity_id] = f"E{len(labels) + 1}"
    nodes = [n.entity_id for n in _all_identities(store)]
    first = {
        eid: min((r.record_id for r in store.get_records_for_entity(eid)), default="")
        for eid in nodes if eid not in labels
    }
    for eid in sorted(first, key=lambda e: (first[e], e)):
        labels[eid] = f"E{len(labels) + 1}"
    return labels


def _normalizer(store: Any) -> Any:
    """The value normalizer for the store's current state (module docstring)."""
    labels = _labels(store)
    events = store.export_audit_log()
    positions = {ev.event_id: f"#{i}" for i, ev in enumerate(events)}
    mediation_runs: dict[str, str] = {}
    run_names = [ev.run_name for ev in events] + [
        e.run_name for kind in EdgeKind for e in store.edges_by_kind(kind.value)
    ]
    for rn in run_names:
        if rn and rn.startswith(_MEDIATION_PREFIX) and rn not in mediation_runs:
            mediation_runs[rn] = f"mediation#{len(mediation_runs) + 1}"

    def norm(v: Any, key: str | None = None) -> Any:
        if key in _EVENT_ID_KEYS and v is not None:
            return positions.get(v, "#?")
        if key in _EVENT_ID_LIST_KEYS and isinstance(v, list):
            return [positions.get(x, "#?") for x in v]
        if isinstance(v, str):
            return labels.get(v) or mediation_runs.get(v) or v
        if isinstance(v, float):
            return round(v, 6)
        if isinstance(v, dict):
            return {
                str(norm(k)): norm(x, str(k))
                for k, x in sorted(v.items(), key=lambda kv: str(kv[0]))
                if k not in _VOLATILE_KEYS
            }
        if isinstance(v, list | tuple):
            return [norm(x) for x in v]
        return v

    return norm


def snapshot(store: Any) -> dict[str, Any]:
    """The store's observable identity state, normalized (see module docstring)."""
    events = store.export_audit_log()
    nodes = {n.entity_id: n for n in _all_identities(store)}
    records = {
        eid: sorted(r.record_id for r in store.get_records_for_entity(eid))
        for eid in nodes
    }
    labels = _labels(store)
    norm = _normalizer(store)

    entities = {
        labels[eid]: {
            "status": n.status,
            "merged_into": norm(n.merged_into),
            "records": records[eid],
            "golden_record": norm(n.golden_record),
        }
        for eid, n in nodes.items()
    }

    edges = []
    for kind in EdgeKind:
        for e in store.edges_by_kind(kind.value):
            edges.append([
                labels.get(e.entity_id, e.entity_id), e.record_a_id, e.record_b_id,
                e.kind, norm(e.run_name), norm(e.score), norm(e.negative_evidence),
                e.actor, norm(e.trust),
            ])
    edges.sort(key=lambda r: [str(x) for x in r])

    def claim(ev: Any) -> dict[str, Any]:
        out = {
            "trust": ev.trust, "claim_type": ev.claim_type,
            "evidence_ref": ev.evidence_ref, "previous_claim_id": ev.previous_claim_id,
        }
        return norm({k: v for k, v in out.items() if v is not None})

    return {
        "entities": dict(sorted(entities.items(), key=lambda kv: int(kv[0][1:]))),
        "events": [
            [labels.get(ev.entity_id, ev.entity_id), ev.kind, norm(ev.run_name),
             ev.actor, norm(ev.payload), claim(ev)]
            for ev in events
        ],
        "edges": edges,
    }
