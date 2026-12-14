"""The pure-pyarrow pair dedup (the no-native fallback of
``dedup_pairs_max_score_arrow_table``) matches the list-path reference."""

from __future__ import annotations

import random

import pyarrow as pa
import pytest
from goldenmatch.core.pairs import (
    _dedup_pairs_max_score_pyarrow,
    dedup_pairs_max_score,
    dedup_pairs_max_score_arrow_table,
)


def _table(pairs):
    return pa.table({
        "id_a": pa.array([p[0] for p in pairs], pa.int64()),
        "id_b": pa.array([p[1] for p in pairs], pa.int64()),
        "score": pa.array([p[2] for p in pairs], pa.float64()),
    })


def _rows(t):
    d = t.to_pydict()
    return list(zip(d["id_a"], d["id_b"], d["score"]))


@pytest.mark.parametrize("seed", range(5))
def test_matches_list_reference(seed):
    rng = random.Random(seed)
    pairs = [(rng.randrange(40), rng.randrange(40), rng.choice([0.5, 0.75, 0.9, rng.random()]))
             for _ in range(500)]
    pairs = [p for p in pairs if p[0] != p[1]]
    got = _rows(_dedup_pairs_max_score_pyarrow(_table(pairs)))
    assert got == sorted(dedup_pairs_max_score(pairs))
    assert got == sorted(got)  # ascending (id_a, id_b), like the polars columnar path


def test_keeps_schema_and_canonicalizes():
    out = _dedup_pairs_max_score_pyarrow(_table([(5, 2, 0.4), (2, 5, 0.9), (1, 3, 0.7)]))
    assert out.schema == _table([]).schema
    assert _rows(out) == [(1, 3, 0.7), (2, 5, 0.9)]


def test_arrow_table_entry_uses_it_without_native(monkeypatch):
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    out = dedup_pairs_max_score_arrow_table(_table([(3, 1, 0.2), (1, 3, 0.8)]))
    assert _rows(out) == [(1, 3, 0.8)]
