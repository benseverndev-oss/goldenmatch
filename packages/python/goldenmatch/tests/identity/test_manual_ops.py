"""The manual-operation decisions: identity-core (native) against the
pure-Python fallback in ``goldenmatch.identity.manual_ops``.

The behavior of merge / split / claim / lifecycle / mediation end to end is
pinned by the identity conformance suite (``test_conformance.py``), which runs
whichever path is live. This file checks the two paths decide identically on
random requests, including the awkward ones (duplicate record ids, empty owners,
unknown resolutions, repeated conflict pairs), and that the fallback reports
the same error codes.
"""
from __future__ import annotations

import random

import pytest
from goldenmatch.identity.manual_ops import manual_op, python_op

STATUSES = [None, "active", "merged", "retired"]
IDS = ["e1", "e2", "e3", ""]
RECS = ["r1", "r2", "r3", "r4"]
RESOLUTIONS = ["same", "distinct", "defer", "", "bogus", "SAME"]


def _native_or_skip() -> None:
    from goldenmatch.core._native_loader import native_module

    mod = native_module()
    if mod is None or not hasattr(mod, "identity_manual_op"):
        pytest.skip("native identity core not built")


def _random_request(rng: random.Random) -> dict:
    op = rng.choice(["merge", "split", "claim", "lifecycle", "mediate", "pair_verdict", "conflicts"])
    if op == "merge":
        return {"op": op, "keep_status": rng.choice(STATUSES), "absorb_status": rng.choice(STATUSES)}
    if op == "split":
        rids = [rng.choice(RECS) for _ in range(rng.randint(0, 6))]
        return {
            "op": op, "entity": rng.choice(IDS[:3]), "entity_exists": rng.random() < 0.8,
            "record_ids": rids, "owners": [rng.choice(IDS + [None]) for _ in rids],
        }
    if op == "claim":
        return {
            "op": op, "target": rng.choice(IDS[:3]), "target_status": rng.choice(STATUSES),
            "record_exists": rng.random() < 0.8, "record_owner": rng.choice(IDS + [None]),
        }
    if op == "lifecycle":
        return {"op": op, "status": rng.choice(STATUSES),
                "previous_claim_found": rng.choice([None, True, False])}
    if op == "mediate":
        return {
            "op": op, "resolution": rng.choice(RESOLUTIONS), "apply": rng.random() < 0.7,
            "entity_known": rng.random() < 0.8, "record_b_in_entity": rng.random() < 0.6,
        }
    verdicts = [[rng.choice(RECS), rng.choice(RECS), rng.choice(RESOLUTIONS)]
                for _ in range(rng.randint(0, 8))]
    if op == "pair_verdict":
        return {"op": op, "a": rng.choice(RECS), "b": rng.choice(RECS), "verdicts": verdicts}
    conflicts = [[rng.choice(RECS), rng.choice(RECS)] for _ in range(rng.randint(0, 10))]
    return {"op": op, "conflicts": conflicts, "verdicts": verdicts,
            "include_deferred": rng.random() < 0.5}


@pytest.mark.parametrize("seed", range(500))
def test_native_core_decides_like_python(seed: int) -> None:
    _native_or_skip()
    request = _random_request(random.Random(seed))
    assert manual_op(request, native=True) == python_op(request), request


def test_unknown_resolution_reads_as_no_verdict_everywhere() -> None:
    # A verdict edge whose resolution is unrecognized (only a write that skipped
    # mediate_conflict's validation can make one) leaves the pair open, in the
    # open list AND in the summary, and pair_verdict reports no verdict.
    req = {"op": "conflicts", "conflicts": [["a", "b"]], "verdicts": [["a", "b", "bogus"]],
           "include_deferred": True}
    out = python_op(req)
    assert out["items"] == [{"index": 0, "deferred": False}]
    assert out["summary"]["open"] == 1
    assert python_op({"op": "pair_verdict", "a": "b", "b": "a",
                      "verdicts": [["a", "b", "bogus"]]}) == {"resolution": None}


def test_split_moves_a_repeated_record_once() -> None:
    out = python_op({"op": "split", "entity": "e1", "entity_exists": True,
                     "record_ids": ["r1", "r1"], "owners": ["e1", "e1"]})
    assert out == {"moves": [True, False]}


def test_bad_request_is_reported_not_raised() -> None:
    assert python_op({"op": "nope"})["error"] == "bad_request"


# ── Host error messages ──────────────────────────────────────────────────────
# identity-core returns an error code; each operation turns it into the message
# it always raised. These pin that mapping on whichever path is live.


@pytest.fixture()
def store(tmp_path):
    from goldenmatch.identity import IdentityStore

    s = IdentityStore(path=str(tmp_path / "ops.db"))
    yield s
    s.close()


def _entity(store, *, status="active", records=("r1",)):
    from goldenmatch.identity import IdentityNode, SourceRecord, new_entity_id

    eid = new_entity_id()
    store.upsert_identity(IdentityNode(entity_id=eid, dataset="d", status=status))
    for rid in records:
        store.upsert_record(SourceRecord(
            record_id=f"{eid}:{rid}", source="s", source_pk=rid, record_hash="",
            entity_id=eid, dataset="d", payload={},
        ))
    return eid


def test_merge_split_claim_error_messages(store) -> None:
    from goldenmatch.identity.query import claim_record, manual_merge, manual_split

    live, retired = _entity(store), _entity(store, status="retired")
    with pytest.raises(ValueError, match="Both entity_ids must exist"):
        manual_merge(store, live, "missing")
    with pytest.raises(ValueError, match="Winner must be active"):
        manual_merge(store, retired, live)
    with pytest.raises(ValueError, match="Entity missing not found"):
        manual_split(store, "missing", ["x"])
    with pytest.raises(ValueError, match="record_ids must be non-empty"):
        manual_split(store, live, [])
    with pytest.raises(ValueError, match="Target entity must be active"):
        claim_record(store, retired, f"{live}:r1")
    with pytest.raises(ValueError, match="Record nope not found"):
        claim_record(store, live, "nope")


def test_split_skips_foreign_and_repeated_records(store) -> None:
    from goldenmatch.identity.query import manual_split

    a, b = _entity(store, records=("r1", "r2")), _entity(store)
    out = manual_split(store, a, [f"{a}:r1", f"{b}:r1", f"{a}:r1"])
    assert out["moved"] == [f"{a}:r1"]


def test_claim_lifecycle_error_messages(store) -> None:
    from goldenmatch.identity.query import promote_claim

    retired = _entity(store, status="retired")
    with pytest.raises(ValueError, match="Target entity must be active"):
        promote_claim(store, retired, to_claim_type="verified")
    with pytest.raises(ValueError, match="previous_claim_id 999 not found"):
        promote_claim(store, _entity(store), to_claim_type="verified", previous_claim_id=999)


def test_unmapped_core_error_is_a_contract_bug(store, monkeypatch) -> None:
    from goldenmatch.identity import query

    monkeypatch.setattr(query, "manual_op", lambda request: {"error": "surprise"})
    live = _entity(store)
    with pytest.raises(RuntimeError, match="identity-core refused"):
        query.manual_merge(store, live, live)


def test_mediation_rejects_an_unknown_resolution(store) -> None:
    from goldenmatch.identity.mediation import mediate_conflict

    with pytest.raises(ValueError, match="Invalid resolution 'maybe'"):
        mediate_conflict(store, "a", "b", "maybe")
