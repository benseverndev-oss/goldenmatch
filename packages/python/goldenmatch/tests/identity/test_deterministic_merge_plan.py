"""The deterministic-merge plan: which entities join and which survives.

identity-core decides (``merge_components``) and every backend asks the same
rule through ``manual_ops.merge_plan``: SQLite and Postgres in ``store.py``,
Snowflake in ``snowflake_backend.py``. Until 2026-12-16 Snowflake kept its own
union-find with the old smallest-entity-id survivor. These tests run the rule
with the native core and with the pure-Python fallback.
"""
from __future__ import annotations

import random

import pytest
from goldenmatch.identity import manual_ops
from goldenmatch.identity.manual_ops import merge_plan

_NATIVE = [False]
try:
    from goldenmatch.core._native_loader import native_enabled

    if native_enabled("identity", "identity_manual_op"):
        _NATIVE.append(True)
except Exception:  # pragma: no cover - loader absent
    pass


@pytest.fixture(params=_NATIVE, ids=lambda n: "native" if n else "python")
def plan(request, monkeypatch):
    native = request.param
    real = manual_ops.manual_op
    monkeypatch.setattr(manual_ops, "manual_op", lambda r: real(r, native=native))
    return merge_plan


def test_single_group_keeps_the_oldest(plan):
    ranks = {"e1": ("2026-01-02", "r1"), "e2": ("2026-01-01", "r9")}
    assert plan({"123": ["e2", "e1"]}, ranks) == ([("e1", "e2")], 1)


def test_clock_tie_goes_to_the_smallest_record_then_the_id(plan):
    ranks = {"e1": ("t", "r5"), "e2": ("t", "r1"), "e3": ("t", "r1")}
    remap, groups = plan({"v": ["e1", "e2", "e3"]}, ranks)
    assert groups == 1
    assert dict(remap) == {"e1": "e2", "e3": "e2"}


def test_no_shared_values_is_a_noop(plan):
    assert plan({}, {}) == ([], 0)


def test_chains_across_two_shared_values_into_one_component(plan):
    """e2 bridges v1 and v2, so all three join and the oldest (e3) survives."""
    ranks = {"e1": ("2026-01-03", ""), "e2": ("2026-01-02", ""), "e3": ("2026-01-01", "")}
    remap, groups = plan({"v1": ["e2", "e1"], "v2": ["e2", "e3"]}, ranks)
    assert groups == 1
    assert dict(remap) == {"e1": "e3", "e2": "e3"}


def test_disjoint_groups_stay_separate(plan):
    ranks = {e: ("t", e) for e in "abcd"}
    remap, groups = plan({"v1": ["b", "a"], "v2": ["d", "c"]}, ranks)
    assert groups == 2
    assert dict(remap) == {"b": "a", "d": "c"}


def test_native_and_python_agree_on_random_merges():
    if True not in _NATIVE:
        pytest.skip("native identity core not built")
    rng = random.Random(7)
    for _ in range(300):
        ents = [f"e{i}" for i in range(rng.randint(1, 12))]
        ranks = {e: (rng.choice(["", "t1", "t2", "t3"]), rng.choice(["", "r1", "r2"]))
                 for e in ents}
        by_val = {f"v{j}": rng.sample(ents, rng.randint(1, len(ents)))
                  for j in range(rng.randint(0, 5))}
        request = {
            "op": "merge_components",
            "entities": [[e, *ranks[e]] for e in sorted(ents)],
            "groups": list(by_val.values()),
        }
        assert manual_ops.manual_op(request, native=True) == manual_ops.python_op(request)


def test_a_refused_request_raises(monkeypatch):
    # merge_plan always builds a valid request, so force the refusal.
    monkeypatch.setattr(manual_ops, "manual_op", lambda r: {"error": "bad_request"})
    with pytest.raises(RuntimeError, match="refused a deterministic merge"):
        merge_plan({"v": ["a", "b"]}, {})


def test_python_op_rejects_bad_requests():
    op = manual_ops.python_op
    assert op({"op": "merge_components", "entities": [["a", "", ""]],
               "groups": [["a", "z"]]})["error"] == "bad_request"
    assert op({"op": "merge_components", "entities": [["a", "", ""], ["a", "", ""]],
               "groups": []})["error"] == "bad_request"
    assert op({"op": "merge_components", "entities": "x", "groups": []})["error"] == "bad_request"
    assert op({"op": "merge_components", "entities": [], "groups": "x"})["error"] == "bad_request"
