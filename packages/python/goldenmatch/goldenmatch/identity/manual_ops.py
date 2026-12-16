"""Decisions for the manual identity operations, owned by ``identity-core``.

Merge, split, claim, the claim lifecycle (promote / amend / revoke) and conflict
mediation each read the store, ask :func:`manual_op` what to do, and then make
their own writes (``query.py``, ``mediation.py``). The decision is the Rust
crate ``packages/rust/extensions/identity-core`` (``ops`` module), reached
through the native module's one JSON entry point ``identity_manual_op``. The
functions below are the pure-Python fallback for installs without the wheel; they
must decide the same way, and ``tests/identity/test_manual_ops.py`` checks them
against the native core on random requests.

A request is a dict with ``"op"`` and that operation's inputs; the result is the
operation's answer or ``{"error": <code>}``. Callers turn an error code into
their own message (they know the ids involved), so the core never formats text.
"""
from __future__ import annotations

import json
from typing import Any

ACTIVE = "active"
_RESOLUTIONS = ("same", "distinct", "defer")
_TERMINAL = frozenset({"same", "distinct"})


def manual_op(request: dict[str, Any], *, native: bool | None = None) -> dict[str, Any]:
    """Decide one manual operation. ``native`` forces a path (tests); by default
    the native core is used when the loaded wheel has it."""
    if native is None:
        from goldenmatch.core._native_loader import native_enabled

        native = native_enabled("identity", "identity_manual_op")
    if native:
        from goldenmatch.core._native_loader import native_module

        return json.loads(native_module().identity_manual_op(json.dumps(request)))
    return python_op(request)


def _err(code: str) -> dict[str, Any]:
    return {"error": code}


def _canon(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def _latest(verdicts: list[list[str]]) -> dict[tuple[str, str], str | None]:
    """Latest verdict per canonical pair (``verdicts`` newest first). An empty or
    unknown resolution on the latest edge reads as no verdict."""
    out: dict[tuple[str, str], str | None] = {}
    for a, b, res in verdicts:
        out.setdefault(_canon(a, b), res if res in _RESOLUTIONS else None)
    return out


def python_op(r: dict[str, Any]) -> dict[str, Any]:
    """The pure-Python fallback for :func:`manual_op`."""
    op = r.get("op")
    if op == "merge":
        keep, absorb = r.get("keep_status"), r.get("absorb_status")
        if keep is None or absorb is None:
            return _err("both_must_exist")
        if keep != ACTIVE:
            return _err("winner_not_active")
        return {"ok": True}
    if op == "split":
        if len(r["owners"]) != len(r["record_ids"]):
            return {"error": "bad_request", "detail": "owners must match record_ids"}
        if not r.get("entity_exists"):
            return _err("entity_not_found")
        if not r["record_ids"]:
            return _err("empty_records")
        seen: set[str] = set()
        moves = []
        for rid, owner in zip(r["record_ids"], r["owners"]):
            move = owner == r["entity"] and rid not in seen
            if move:
                seen.add(rid)
            moves.append(move)
        return {"moves": moves}
    if op == "claim":
        status = r.get("target_status")
        if status is None:
            return _err("entity_not_found")
        if status != ACTIVE:
            return _err("target_not_active")
        if not r.get("record_exists"):
            return _err("record_not_found")
        owner = r.get("record_owner")
        if owner == r["target"]:
            return {"moved": False, "notify_previous": False}
        return {"moved": True, "notify_previous": bool(owner)}
    if op == "lifecycle":
        status = r.get("status")
        if status is None:
            return _err("entity_not_found")
        if status != ACTIVE:
            return _err("target_not_active")
        if r.get("previous_claim_found") is False:
            return _err("prior_claim_not_found")
        return {"ok": True}
    if op == "mediate":
        res = r.get("resolution")
        if res not in _RESOLUTIONS:
            return _err("invalid_resolution")
        split = (
            res == "distinct" and bool(r.get("apply"))
            and bool(r.get("entity_known")) and bool(r.get("record_b_in_entity"))
        )
        return {"resolution": res, "split": split}
    if op == "pair_verdict":
        return {"resolution": _latest(r["verdicts"]).get(_canon(r["a"], r["b"]))}
    if op == "conflicts":
        latest = _latest(r["verdicts"])
        include = r.get("include_deferred", True)
        seen_pairs: set[tuple[str, str]] = set()
        items: list[dict[str, Any]] = []
        summary = dict.fromkeys(
            ("total", "open", "deferred", "resolved_same", "resolved_distinct"), 0,
        )
        for index, (a, b) in enumerate(r["conflicts"]):
            pair = _canon(a, b)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            summary["total"] += 1
            verdict = latest.get(pair)
            if verdict == "same":
                summary["resolved_same"] += 1
            elif verdict == "distinct":
                summary["resolved_distinct"] += 1
            else:
                summary["open"] += 1
                if verdict == "defer":
                    summary["deferred"] += 1
            if verdict in _TERMINAL:
                continue
            deferred = verdict == "defer"
            if deferred and not include:
                continue
            items.append({"index": index, "deferred": deferred})
        return {"items": items, "summary": summary}
    if op == "merge_components":
        return _merge_components(r)
    return {"error": "bad_request", "detail": "unknown op"}


def _merge_components(r: dict[str, Any]) -> dict[str, Any]:
    """Mirror of identity-core ``merge_components``: union the entities that share
    a value, and keep the oldest (then smallest record id, then smallest id) as each
    component's survivor."""
    rows = r.get("entities")
    groups = r.get("groups")
    if not isinstance(rows, list) or not all(
        isinstance(row, list) and len(row) == 3 and all(isinstance(x, str) for x in row)
        for row in rows
    ):
        return {"error": "bad_request",
                "detail": "needs entities as [id, created_at, first_record] rows"}
    index: dict[str, int] = {}
    for i, row in enumerate(rows):
        if row[0] in index:
            return {"error": "bad_request", "detail": "duplicate entity id"}
        index[row[0]] = i
    if not isinstance(groups, list) or not all(isinstance(g, list) for g in groups):
        return {"error": "bad_request", "detail": "needs groups as lists of entity ids"}
    key = [(row[1], row[2], row[0]) for row in rows]
    parent = list(range(len(rows)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for g in groups:
        members = []
        for eid in g:
            if not isinstance(eid, str) or eid not in index:
                return {"error": "bad_request",
                        "detail": "group names an entity not in entities"}
            members.append(index[eid])
        for a, b in zip(members, members[1:]):
            ra, rb = find(a), find(b)
            if ra != rb:
                keep, drop = (ra, rb) if key[ra] <= key[rb] else (rb, ra)
                parent[drop] = keep
    remap = []
    roots: set[int] = set()
    for i in range(len(rows)):
        root = find(i)
        if root != i:
            remap.append([rows[i][0], rows[root][0]])
            roots.add(root)
    return {"remap": remap, "groups": len(roots)}


def merge_plan(
    by_val: dict[str, list[str]], ranks: dict[str, tuple[str, str]],
) -> tuple[list[tuple[str, str]], int]:
    """Plan a deterministic merge: ``by_val`` maps each shared value to the entities
    holding it, ``ranks`` maps each entity to ``(created_at, smallest record id)``.
    Returns ``([(absorbed, survivor), ...], components_merged)``. identity-core
    decides (``merge_components``); every backend calls this, so they agree."""
    ents = sorted({e for es in by_val.values() for e in es})
    request = {
        "op": "merge_components",
        "entities": [[e, *ranks.get(e, ("", ""))] for e in ents],
        "groups": list(by_val.values()),
    }
    out = manual_op(request)
    if "error" in out:
        raise RuntimeError(f"identity-core refused a deterministic merge: {out}")
    return ([(a, b) for a, b in out["remap"]], out["groups"])


__all__ = ["ACTIVE", "manual_op", "merge_plan", "python_op"]
