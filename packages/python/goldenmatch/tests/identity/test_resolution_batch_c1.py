"""Wave C / C1: the versioned ResolutionBatch seam contract.

Pins two things: (1) the contract object is versioned + immutable, and (2)
introducing it is BYTE-IDENTICAL -- resolve_clusters driven by an explicit batch
dispatches exactly the same store writes as the loose-kwargs path (every current
caller passes no batch, so this is the no-behavior-change guarantee).
"""
from __future__ import annotations

import dataclasses

import pytest
from goldenmatch.identity.resolution_batch import ResolutionBatch
from goldenmatch.identity.resolve import apply_batch, resolve_clusters

from .test_resolve_bulk_writes_1886 import (
    _singleton_clusters,
    _singleton_df,
    _TxnRecordingStore,
)


def test_batch_is_versioned():
    # v2 added the field_strategies survivorship-config term.
    # v3 added the config-lineage terms (config_id / config_schema_version / config_json).
    assert ResolutionBatch.CONTRACT_VERSION == 3
    b = ResolutionBatch.from_args(run_id="r1")
    assert b.contract_version == 3


# The fields of each contract version: (name, annotation, default). The module
# docstring makes a CONTRACT_VERSION bump mandatory for any field change, and the
# test above only pinned the number, so a field could change under v3 and pass.
# Changing a field now fails here until CONTRACT_VERSION is bumped AND the new
# version's snapshot is added.
_CONTRACT_FIELDS = {
    3: [
        ("run_id", "str", "''"),
        ("dataset", "str | None", "None"),
        ("matchkey_name", "str | None", "None"),
        ("source_pk_col", "str | None", "None"),
        ("controller_snapshot", "dict[str, Any] | None", "None"),
        ("actor", "str", "'pipeline'"),
        ("emit_singletons", "bool", "True"),
        ("weak_confidence_threshold", "float", "0.6"),
        ("field_strategies", "dict[str, Any] | None", "None"),
        ("relationships", "list | None", "None"),
        ("deterministic_merge_keys", "list | None", "None"),
        ("config_id", "str | None", "None"),
        ("config_schema_version", "int | None", "None"),
        ("config_json", "str | None", "None"),
        ("flush_rows", "int", "250000"),
        ("contract_version", "int", "3"),
        ("clusters", "Any", "None"),
        ("cluster_frames", "Any", "None"),
        ("df", "Any", "None"),
        ("scored_pairs", "Any", "None"),
        ("pair_score_view", "Any", "None"),
    ],
}


def test_field_change_requires_contract_version_bump():
    version = ResolutionBatch.CONTRACT_VERSION
    assert version in _CONTRACT_FIELDS, (
        f"CONTRACT_VERSION is {version} but this test has no field snapshot for it: "
        f"add _CONTRACT_FIELDS[{version}] describing the new contract"
    )
    actual = [
        (
            f.name,
            str(f.type),
            "<factory>" if f.default_factory is not dataclasses.MISSING else repr(f.default),
        )
        for f in dataclasses.fields(ResolutionBatch)
    ]
    assert actual == _CONTRACT_FIELDS[version], (
        f"ResolutionBatch fields changed under CONTRACT_VERSION {version}. The seam "
        f"contract requires a version bump for any field change: bump CONTRACT_VERSION "
        f"and add the new snapshot to _CONTRACT_FIELDS (keep the old one)."
    )


def test_batch_is_immutable():
    b = ResolutionBatch.from_args(run_id="r1")
    with pytest.raises(dataclasses.FrozenInstanceError):
        b.run_id = "r2"  # type: ignore[misc]


def test_flush_rows_defaults_to_env(monkeypatch):
    monkeypatch.delenv("GOLDENMATCH_IDENTITY_BULK_FLUSH_ROWS", raising=False)
    assert ResolutionBatch.from_args(run_id="r1").flush_rows == 250_000
    monkeypatch.setenv("GOLDENMATCH_IDENTITY_BULK_FLUSH_ROWS", "1000")
    assert ResolutionBatch.from_args(run_id="r1").flush_rows == 1000
    # An explicit value always wins over the env.
    assert ResolutionBatch.from_args(run_id="r1", flush_rows=7).flush_rows == 7


def test_bulk_fast_path_enabled_mirrors_resolves_own_read(monkeypatch):
    """``resolution_batch.bulk_fast_path_enabled`` is a kill-switch mirror of
    ``resolve._bulk_fast_path_enabled`` -- resolution_batch's docstring: "the
    resolve body still owns the runtime read to stay byte-identical". Both
    read the SAME ``GOLDENMATCH_IDENTITY_BULK`` env var and must agree for
    every value."""
    from goldenmatch.identity.resolution_batch import bulk_fast_path_enabled
    from goldenmatch.identity.resolve import _bulk_fast_path_enabled

    for raw in ("0", "1", "", "yes", "0 ", " 0"):
        monkeypatch.setenv("GOLDENMATCH_IDENTITY_BULK", raw)
        assert bulk_fast_path_enabled() == _bulk_fast_path_enabled(), raw
    monkeypatch.delenv("GOLDENMATCH_IDENTITY_BULK", raising=False)
    assert bulk_fast_path_enabled() == _bulk_fast_path_enabled() is True


def test_batch_path_is_byte_identical_to_kwargs_path():
    """resolve_clusters(batch=...) must dispatch the same store writes, in the same
    order, as the equivalent loose-kwargs call."""
    n = 5
    kw_store = _TxnRecordingStore()
    resolve_clusters(
        clusters=_singleton_clusters(n), df=_singleton_df(n), scored_pairs=[],
        store=kw_store, run_name="run1", dataset="crm", source_pk_col="raw_id",
    )

    batch_store = _TxnRecordingStore()
    resolve_clusters(
        clusters=_singleton_clusters(n), df=_singleton_df(n), scored_pairs=[],
        store=batch_store,
        batch=ResolutionBatch.from_args(
            run_id="run1", dataset="crm", source_pk_col="raw_id",
        ),
    )

    assert batch_store.events == kw_store.events
    assert any(e in {"bulk_upsert_records", "bulk_add_edges"} for e in batch_store.events)


def test_explicit_batch_overrides_loose_kwargs():
    """When both a batch and loose kwargs are given, the batch is authoritative
    (the rebind at the top of resolve_clusters). Proven via the per-record ABSORB
    path so run_name flows into the writes recorded by the fake."""
    n = 3
    preexisting = {f"crm:r{i}": f"ent-{i}" for i in range(n)}
    store = _TxnRecordingStore(preexisting=preexisting)
    # Loose run_name says "ignored"; the batch says "authoritative".
    resolve_clusters(
        clusters=_singleton_clusters(n), df=_singleton_df(n), scored_pairs=[],
        store=store, run_name="ignored", dataset="ignored", source_pk_col="raw_id",
        batch=ResolutionBatch.from_args(
            run_id="authoritative", dataset="crm", source_pk_col="raw_id",
        ),
    )
    # The run executed the per-record path inside one transaction (no crash from
    # the override), i.e. the batch drove resolution.
    assert "ENTER" in store.events and "EXIT" in store.events


def test_with_data_carries_bulk_parts():
    """C1 follow-on: ``with_data`` folds the bulk parts onto a metadata batch as a
    frozen copy (metadata unchanged, original untouched)."""
    b = ResolutionBatch.from_args(run_id="r1", dataset="crm")
    assert b.clusters is None and b.df is None and b.scored_pairs is None
    clusters, df = _singleton_clusters(2), _singleton_df(2)
    b2 = b.with_data(clusters=clusters, df=df, scored_pairs=[])
    assert b2.clusters is clusters and b2.df is df and b2.scored_pairs == []
    assert b2.run_id == "r1" and b2.dataset == "crm"  # metadata carried through
    assert b.clusters is None  # original batch untouched (frozen copy)


def test_apply_batch_matches_resolve_clusters_adapter():
    """``apply_batch(store, batch-with-data)`` is the real write entry; the
    ``resolve_clusters`` adapter that builds that batch dispatches the same writes."""
    n = 5
    adapter_store = _TxnRecordingStore()
    resolve_clusters(
        clusters=_singleton_clusters(n), df=_singleton_df(n), scored_pairs=[],
        store=adapter_store, run_name="run1", dataset="crm", source_pk_col="raw_id",
    )

    direct_store = _TxnRecordingStore()
    batch = ResolutionBatch.from_args(
        run_id="run1", dataset="crm", source_pk_col="raw_id",
    ).with_data(
        clusters=_singleton_clusters(n), df=_singleton_df(n), scored_pairs=[],
    )
    apply_batch(direct_store, batch)

    assert direct_store.events == adapter_store.events
    assert any(e in {"bulk_upsert_records", "bulk_add_edges"} for e in direct_store.events)
