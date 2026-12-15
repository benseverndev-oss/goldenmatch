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

Private on purpose: it is test infrastructure, not public API.
"""
from __future__ import annotations

from typing import Any

from goldenmatch.identity.model import EdgeKind

# Keys whose values are wall-clock or backend-assigned. Dropped from every
# normalized mapping.
_VOLATILE_KEYS = frozenset({
    "recorded_at", "created_at", "updated_at", "first_seen_at", "last_seen_at",
    "event_id", "edge_id", "seal_id", "entry_hash",
})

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
    )
    return summary.as_dict()


_OPS = {"resolve": _op_resolve}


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
    return {"summaries": summaries, "state": snapshot(store)}


def _all_identities(store: Any) -> list[Any]:
    out, offset, page = [], 0, 1000
    while True:
        batch = store.list_identities(limit=page, offset=offset)
        out.extend(batch)
        if len(batch) < page:
            return out
        offset += page


def snapshot(store: Any) -> dict[str, Any]:
    """The store's observable identity state, normalized (see module docstring)."""
    events = store.export_audit_log()
    nodes = {n.entity_id: n for n in _all_identities(store)}
    records = {
        eid: sorted(r.record_id for r in store.get_records_for_entity(eid))
        for eid in nodes
    }

    labels: dict[str, str] = {}
    for ev in events:
        if ev.entity_id not in labels:
            labels[ev.entity_id] = f"E{len(labels) + 1}"
    for eid in sorted(
        (e for e in nodes if e not in labels),
        key=lambda e: (records[e][0] if records[e] else "", e),
    ):
        labels[eid] = f"E{len(labels) + 1}"

    def norm(v: Any) -> Any:
        if isinstance(v, str):
            return labels.get(v, v)
        if isinstance(v, float):
            return round(v, 6)
        if isinstance(v, dict):
            return {
                str(norm(k)): norm(x) for k, x in sorted(v.items(), key=lambda kv: str(kv[0]))
                if k not in _VOLATILE_KEYS
            }
        if isinstance(v, list | tuple):
            return [norm(x) for x in v]
        return v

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
                e.kind, e.run_name, norm(e.score), norm(e.negative_evidence),
            ])
    edges.sort(key=lambda r: [str(x) for x in r])

    return {
        "entities": dict(sorted(entities.items(), key=lambda kv: int(kv[0][1:]))),
        "events": [
            [labels.get(ev.entity_id, ev.entity_id), ev.kind, ev.run_name, ev.actor,
             norm(ev.payload)]
            for ev in events
        ],
        "edges": edges,
    }
