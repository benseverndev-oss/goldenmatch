"""GoldenMatch runs its zero-config dedupe with **polars genuinely uninstalled**.

goldenmatch is arrow-native by design: `polars` is NOT a base dependency (nor an
extra) -- the package ships a lazy `_polars_lazy` proxy and every default path is
meant to run on pyarrow + numpy + rapidfuzz alone. This module imports polars
NOWHERE and proves that contract for the entry point that matters: zero-config
`dedupe_df` on a `pa.Table` (exactly how goldengraph's cross-document entity
resolution calls it).

This is the living guard for the regression that sat red on `main` for ~2 weeks
(fixed in #1956): the bucket fuzzy fallback (`score_buckets._score_block_frame`)
pre-converted an arrow block to polars (`pl.from_arrow`, guarded by an
`isinstance(block_df, pl.DataFrame)` probe that itself forced the polars import),
so every autoconfig iteration crashed with `ModuleNotFoundError: polars` on the
common tiny-N weighted-fuzzy config. Nothing in `ci-required` exercised goldenmatch
with polars absent, so it regressed silently -- this lane closes that gap, the same
way `goldenflow_nopolars` / `goldencheck_nopolars` guard their siblings.

It is `skipif`'d OUT of the normal suite (where polars IS present), so it is inert
there and only executes in the dedicated `goldenmatch_nopolars` CI lane (and any
local run where polars is absent). The native scoring kernel is built for the lane
so the planner takes the `bucket` backend -- the exact path the bug lived on.
"""

from __future__ import annotations

import importlib.util
import os
import sys

import pytest

# Keep the diagnostics prompt out of the captured output; the RED zero-config
# config on toy data is expected and irrelevant to the polars-free assertion.
os.environ.setdefault("GOLDEN_DIAGNOSTICS", "0")

_HAS_POLARS = importlib.util.find_spec("polars") is not None

pytestmark = pytest.mark.skipif(
    _HAS_POLARS,
    reason="polars-absent proof -- only runs where polars is NOT installed (the goldenmatch_nopolars lane)",
)


def _cluster_of(clusters: dict, row_id: int) -> int:
    """Return the cluster id that ``row_id`` belongs to (raises if unassigned)."""
    for cid, info in clusters.items():
        if row_id in {int(x) for x in info["members"]}:
            return cid
    raise AssertionError(f"row {row_id} not found in any cluster")


def test_import_goldenmatch_without_polars() -> None:
    import goldenmatch  # must not raise, must not import polars

    assert "polars" not in sys.modules
    # the public entry points survive a polars-absent import
    for name in ("dedupe_df", "match_df", "record_fingerprint", "DedupeResult"):
        assert hasattr(goldenmatch, name), name


def test_zero_config_dedupe_df_arrow_is_polars_free() -> None:
    """The bug reproducer: zero-config ``dedupe_df`` on a ``pa.Table`` completes
    with polars absent and clusters the exact duplicates correctly."""
    import goldenmatch as gm
    import pyarrow as pa

    df = pa.table({"name": ["Acme Inc", "Acme Inc", "Beta"], "type": ["org", "org", "org"]})
    result = gm.dedupe_df(df)

    # the two identical "Acme Inc" rows collapse; "Beta" stays separate
    assert _cluster_of(result.clusters, 0) == _cluster_of(result.clusters, 1)
    assert _cluster_of(result.clusters, 2) != _cluster_of(result.clusters, 0)
    # the scoring path must never have reached for polars
    assert "polars" not in sys.modules


def test_zero_config_dedupe_df_larger_block_is_polars_free() -> None:
    """A bigger arrow input (multi-row blocks -> the vectorized scoring lane)
    also completes polars-free, so the guard covers more than the tiny-N path."""
    import goldenmatch as gm
    import pyarrow as pa

    names = [
        "Acme Inc", "Acme Inc", "Acme Incorporated", "Beta LLC", "Beta LLC",
        "Gamma Co", "Gamma Company", "Delta", "Delta", "Epsilon",
    ] * 3
    df = pa.table({"name": names, "type": ["org"] * len(names)})
    result = gm.dedupe_df(df)

    # the two byte-identical "Acme Inc" rows (indices 0 and 1) still co-cluster
    assert _cluster_of(result.clusters, 0) == _cluster_of(result.clusters, 1)
    assert "polars" not in sys.modules


def test_profile_for_agent_arrow_is_polars_free() -> None:
    """The agent profiler runs on a ``pa.Table`` with polars absent (it was made
    arrow-native via the ``to_frame`` abstraction). Locks the 'agent path is
    polars-free' contract the way the dedupe cases lock the scoring path."""
    import pyarrow as pa
    from goldenmatch.core.agent import profile_for_agent, select_strategy

    df = pa.table({
        "ssn": ["111-22-3333", "444-55-6666", "777-88-9999"],
        "full_name": ["Alice Smith", "Alice Smith", "Bob Jones"],
    })
    profile = profile_for_agent(df)
    assert profile.row_count == 3
    assert profile.has_sensitive  # ssn is a sensitive column name
    # sensitive fields no longer force pprl at the default (allow_pprl=False)
    decision = select_strategy(profile)
    assert decision.pprl_available and decision.strategy != "pprl"
    assert "polars" not in sys.modules


def test_agent_session_analyze_arrow_is_polars_free(tmp_path) -> None:
    """``AgentSession.analyze`` (CSV read via ``read_table_arrow`` + profiling)
    completes polars-free -- the file-loading half of the agent path."""
    from goldenmatch.core.agent import AgentSession

    csv = tmp_path / "people.csv"
    csv.write_text(
        "ssn,full_name\n111-22-3333,Alice Smith\n444-55-6666,Bob Jones\n",
        encoding="utf-8",
    )
    reasoning = AgentSession().analyze(str(csv))
    assert reasoning["profile"]["row_count"] == 2
    assert reasoning["profile"]["has_sensitive"]
    assert "polars" not in sys.modules


def test_blocking_risk_arrow_is_polars_free() -> None:
    """``core.quality.blocking_risk`` (the quality-aware-blocking recall lever's
    GoldenCheck bridge) runs on a ``pa.Table`` polars-free. It routes through the
    arrow-native ``goldencheck.cell_quality``; before the arrow port it crashed on
    ``df.height`` / ``pl.Utf8`` the moment the recall lever was enabled."""
    import pyarrow as pa
    from goldenmatch.core.quality import blocking_risk

    # 60 rows (clears the fuzzy 50-row guard); "Californa" is a near-duplicate
    # variant of the canonical (more frequent) "California" -> 15/60 = 0.25 risk.
    state = ["California"] * 40 + ["Californa"] * 15 + ["Texas"] * 5
    tbl = pa.table({"__row_id__": list(range(len(state))), "state": state})

    risk = blocking_risk(tbl)
    assert risk is not None and "state" in risk
    assert abs(risk["state"] - 0.25) < 1e-9
    assert "polars" not in sys.modules


def test_prepared_record_store_arrow_is_polars_free(tmp_path) -> None:
    """The distributed prepared-record store (``distributed/record_store.py``)
    round-trips a ``pa.Table`` with polars absent: ``materialize_prepared_records``
    -> ``load_prepared_records`` returns a ``pa.Table``, and
    ``materialize_bucketed_blocks`` -> ``iter_buckets``/``load_bucket`` stays arrow
    end-to-end. record_store imports no polars (the distributed machinery is
    arrow-native), and the bucket assignment co-locates same-block_key rows via
    the shared ``core.frame`` ``with_bucket_column`` seam."""
    pytest.importorskip("duckdb")
    import pyarrow as pa
    from goldenmatch.distributed.record_store import (
        PreparedRecordStore,
        iter_buckets,
        load_bucket,
        load_prepared_records,
        materialize_bucketed_blocks,
        materialize_prepared_records,
    )

    tbl = pa.table({"__row_id__": [0, 1, 2, 3], "name": ["a", "b", "c", "d"]})
    with PreparedRecordStore(base_dir=str(tmp_path)) as store:
        materialize_prepared_records(store, tbl, signature="sig")
        loaded = load_prepared_records(store, signature="sig")
        assert isinstance(loaded, pa.Table)
        assert loaded.num_rows == 4

        assignments = pa.table({
            "__row_id__": [0, 1, 2, 3],
            "__block_key__": ["k0", "k0", "k1", "k1"],
        })
        bucket_dir = materialize_bucketed_blocks(
            store, tbl, block_assignments=assignments, n_buckets=4, signature="sig",
        )
        by_key: dict[str, set[int]] = {}
        total = 0
        for _bid, path in iter_buckets(bucket_dir):
            bt = load_bucket(path)
            assert isinstance(bt, pa.Table)
            total += bt.num_rows
            for rid, bk in zip(
                bt.column("__row_id__").to_pylist(),
                bt.column("__block_key__").to_pylist(),
            ):
                by_key.setdefault(bk, set()).add(rid)
        assert total == 4
        # co-location invariant: same block_key -> same bucket file.
        assert by_key["k0"] == {0, 1}
        assert by_key["k1"] == {2, 3}

    assert "polars" not in sys.modules


def test_guarded_matchkey_arrow_is_polars_free() -> None:
    """A guarded matchkey runs on a ``pa.Table`` polars-free. The pipeline's
    raw-value capture (for the guard's ``a_``/``b_`` predicate) reads through the
    arrow-native ``to_frame`` + Column seam, NOT polars ``collect_schema`` /
    ``.select`` / ``[c]`` indexing -- so a guard evaluates correctly with polars
    absent. Guarded configs are never exercised by the zero-config cases above,
    so this is the only lane that covers the guard capture path polars-free."""
    import goldenmatch as gm
    import pyarrow as pa
    from goldenmatch.config.schemas import (
        BlockingConfig,
        BlockingKeyConfig,
        GoldenMatchConfig,
        MatchkeyConfig,
        MatchkeyField,
    )

    # rows 0,1 share the placeholder ssn (guard must suppress); 2,3 share a real
    # ssn (guard holds -> merge).
    df = pa.table({
        "ssn": ["000-00-0000", "000-00-0000", "111-22-3333", "111-22-3333"],
        "name": ["A", "B", "C", "D"],
    })
    cfg = GoldenMatchConfig(
        matchkeys=[MatchkeyConfig(
            name="ssn", type="exact", fields=[MatchkeyField(field="ssn")],
            guard="a_ssn != '000-00-0000' and b_ssn != '000-00-0000'",
        )],
        blocking=BlockingConfig(strategy="static", keys=[BlockingKeyConfig(fields=["ssn"])]),
    )
    result = gm.dedupe_df(df, config=cfg)
    # placeholder pair NOT merged; real-ssn pair merged
    assert _cluster_of(result.clusters, 0) != _cluster_of(result.clusters, 1)
    assert _cluster_of(result.clusters, 2) == _cluster_of(result.clusters, 3)
    assert "polars" not in sys.modules


def _products(n: int) -> list[dict]:
    """Product rows (title/brand/price/model): the domain detector fires on
    these, so dedupe runs the domain-extraction step."""
    import random

    rng = random.Random(0)
    rows = []
    for _ in range(n):
        brand = rng.choice(["acme", "globex", "initech", "umbrella", "hooli"])
        model = f"X{rng.randint(100, 999)}"
        kind = rng.choice(["laptop", "phone", "tablet", "monitor"])
        rows.append({
            "title": f"{brand} {kind} {model} {rng.choice(['black', 'silver', '16gb', 'pro'])}",
            "brand": brand,
            "price": str(round(rng.uniform(50, 2000), 2)),
            "model": model,
        })
    return rows


def test_zero_config_dedupe_product_shape_is_polars_free(monkeypatch, caplog) -> None:
    """Product-shaped data runs domain extraction, whose optional LLM validation
    coerced the frame to polars BEFORE finding there was no API key -- so every
    base install crashed with ``ModuleNotFoundError: polars`` on product data,
    native kernel or not (#3379). With no key it must now skip that step."""
    import logging

    import goldenmatch as gm
    import pyarrow as pa

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with caplog.at_level(logging.WARNING, logger="goldenmatch.core.pipeline"):
        result = gm.dedupe_df(pa.Table.from_pylist(_products(3000)))

    assert result.clusters is not None
    # the domain-extraction LLM step was reached (so this test exercises it) ...
    assert any("not LLM-validated" in r.getMessage() for r in caplog.records)
    # ... and skipped without touching polars
    assert "polars" not in sys.modules


def test_zero_config_dedupe_pure_python_fallback_is_polars_free(monkeypatch) -> None:
    """``GOLDENMATCH_NATIVE=0`` is the path a user without the native wheel takes
    (an unsupported platform, ``--no-deps``). This lane builds the kernel, so it
    never exercised that path, and its pair dedup fell back through polars:
    every such install crashed with ``ModuleNotFoundError: polars`` (#3379)."""
    import goldenmatch as gm
    import pyarrow as pa

    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    first = ["john", "jane", "michael", "sarah", "david", "emily"]
    last = ["smith", "johnson", "williams", "brown", "jones", "garcia"]
    rows = []
    for i in range(600):
        f, ln = first[i % 6], last[(i // 6) % 6]
        rows.append({"first_name": f, "last_name": ln, "city": f"city{i % 50}"})
        rows.append({"first_name": f[:-1] + "y", "last_name": ln, "city": f"city{i % 50}"})
    result = gm.dedupe_df(pa.Table.from_pylist(rows))

    assert result.native is not None and not result.native.ran_native, result.native
    assert result.clusters
    assert "polars" not in sys.modules
