"""Tests for AutoConfigMemory (Tier 4 cross-run memory)."""
import polars as pl
from goldenmatch.config.schemas import (
    BlockingConfig,
    BlockingKeyConfig,
    GoldenMatchConfig,
    MatchkeyConfig,
    MatchkeyField,
)
from goldenmatch.core.autoconfig_memory import (
    AutoConfigMemory,
    profile_signature,
)


def _config():
    return GoldenMatchConfig(
        matchkeys=[MatchkeyConfig(
            name="m",
            type="weighted",
            threshold=0.7,
            fields=[MatchkeyField(
                field="name",
                scorer="jaro_winkler",
                weight=1.0,
                transforms=["lowercase"],
            )],
        )],
        blocking=BlockingConfig(
            strategy="static",
            keys=[BlockingKeyConfig(fields=["city"], transforms=["lowercase"])],
            max_block_size=5000,
            skip_oversized=False,
        ),
    )


# ── profile_signature tests ────────────────────────────────────────────────


def test_signature_deterministic_for_same_columns():
    """Same column names + dtypes → same signature regardless of values."""
    df1 = pl.DataFrame({"name": ["a"], "city": ["x"]})
    df2 = pl.DataFrame({"name": ["b"], "city": ["y"]})
    assert profile_signature(df1) == profile_signature(df2)


def test_signature_differs_by_column_names():
    """Two frames with the same shape but different column names must
    produce different signatures (otherwise a cached config would
    reference column names absent from the new frame, crashing the
    pipeline). Regression for the cache-poisoning bug found in CI."""
    df1 = pl.DataFrame({"name": ["a"], "city": ["x"]})
    df2 = pl.DataFrame({"col_0": ["a"], "col_1": ["x"]})
    assert profile_signature(df1) != profile_signature(df2)


def test_signature_independent_of_column_order():
    """Reordering columns preserves the signature — the signature is over
    the SET of (name, dtype) pairs, not the sequence."""
    df1 = pl.DataFrame({"name": ["a"], "city": ["x"]})
    df2 = pl.DataFrame({"city": ["x"], "name": ["a"]})
    assert profile_signature(df1) == profile_signature(df2)


def test_signature_differs_by_column_count():
    df1 = pl.DataFrame({"name": ["a"]})
    df2 = pl.DataFrame({"name": ["a"], "city": ["x"]})
    assert profile_signature(df1) != profile_signature(df2)


def test_signature_differs_by_mode():
    df = pl.DataFrame({"name": ["a"], "city": ["x"]})
    assert profile_signature(df, mode="dedupe") != profile_signature(df, mode="match")


def test_signature_skips_internal_columns():
    df1 = pl.DataFrame({"name": ["a"], "city": ["x"]})
    df2 = pl.DataFrame({"name": ["a"], "city": ["x"], "__row_id__": [0]})
    assert profile_signature(df1) == profile_signature(df2)


def test_signature_is_16_hex_chars():
    df = pl.DataFrame({"name": ["a"]})
    sig = profile_signature(df)
    assert len(sig) == 16
    assert all(c in "0123456789abcdef" for c in sig)


def test_signature_stable_across_calls():
    df = pl.DataFrame({"name": ["a"], "age": [1]})
    assert profile_signature(df) == profile_signature(df)


# ── AutoConfigMemory tests ─────────────────────────────────────────────────


def test_remember_then_lookup_succeeded():
    mem = AutoConfigMemory(db_path=":memory:")
    mem.remember("sig1", _config(), succeeded=True, n_iterations=2, f1_proxy=0.85)
    out = mem.lookup_best("sig1")
    assert out is not None
    assert out == _config()


def test_lookup_returns_none_for_unknown_signature():
    mem = AutoConfigMemory(db_path=":memory:")
    assert mem.lookup_best("never-seen") is None


def test_lookup_only_returns_succeeded_runs():
    mem = AutoConfigMemory(db_path=":memory:")
    mem.remember("sig1", _config(), succeeded=False, n_iterations=3)
    assert mem.lookup_best("sig1") is None


def test_lookup_returns_most_recent_succeeded():
    """Multiple successful runs → most recent wins."""
    import time
    mem = AutoConfigMemory(db_path=":memory:")
    cfg_old = _config()
    cfg_new = _config().model_copy(update={
        "matchkeys": [_config().matchkeys[0].model_copy(update={"threshold": 0.5})],
    })
    mem.remember("sig1", cfg_old, succeeded=True, n_iterations=1, f1_proxy=0.8)
    time.sleep(0.01)  # ensure created_at timestamps differ
    mem.remember("sig1", cfg_new, succeeded=True, n_iterations=2, f1_proxy=0.9)
    out = mem.lookup_best("sig1")
    assert out is not None
    assert out.matchkeys[0].threshold == 0.5  # the newer one


def test_clear_removes_all():
    mem = AutoConfigMemory(db_path=":memory:")
    mem.remember("sig1", _config(), succeeded=True, n_iterations=1)
    mem.clear()
    assert mem.lookup_best("sig1") is None


def test_remember_failed_run_does_not_appear_in_lookup():
    mem = AutoConfigMemory(db_path=":memory:")
    mem.remember("sig1", _config(), succeeded=False, n_iterations=3)
    mem.remember("sig2", _config(), succeeded=True, n_iterations=2)
    assert mem.lookup_best("sig1") is None
    assert mem.lookup_best("sig2") is not None


def test_all_for_returns_all_rows():
    mem = AutoConfigMemory(db_path=":memory:")
    mem.remember("sig1", _config(), succeeded=True, n_iterations=1)
    mem.remember("sig1", _config(), succeeded=False, n_iterations=2)
    rows = mem.all_for("sig1")
    assert len(rows) == 2
    assert all(r["profile_signature"] == "sig1" for r in rows)


def test_all_for_empty_for_unknown_signature():
    mem = AutoConfigMemory(db_path=":memory:")
    assert mem.all_for("unknown-sig") == []


def test_f1_proxy_stored_and_retrievable():
    mem = AutoConfigMemory(db_path=":memory:")
    mem.remember("sig1", _config(), succeeded=True, n_iterations=1, f1_proxy=0.92)
    rows = mem.all_for("sig1")
    assert len(rows) == 1
    assert abs(rows[0]["f1_proxy"] - 0.92) < 1e-6


def test_f1_proxy_none_stored_as_null():
    mem = AutoConfigMemory(db_path=":memory:")
    mem.remember("sig1", _config(), succeeded=True, n_iterations=1, f1_proxy=None)
    rows = mem.all_for("sig1")
    assert rows[0]["f1_proxy"] is None


def test_pydantic_round_trip():
    """model_dump_json / model_validate_json must preserve config exactly."""
    cfg = _config()
    json_str = cfg.model_dump_json()
    cfg2 = GoldenMatchConfig.model_validate_json(json_str)
    assert cfg == cfg2


def test_close_is_idempotent():
    mem = AutoConfigMemory(db_path=":memory:")
    mem.close()
    mem.close()  # should not raise


def test_safe_across_threads():
    """The module-level memory in core/autoconfig.py is shared by FastAPI
    worker threads. Verify a single AutoConfigMemory instance can be used
    from a thread other than the one that created it (regression for the
    sqlite3 ProgrammingError surfaced by web router tests in CI)."""
    import threading
    mem = AutoConfigMemory(db_path=":memory:")
    cfg = _config()
    mem.remember("sig-main", cfg, succeeded=True, n_iterations=1)

    errors: list[BaseException] = []

    def worker():
        try:
            mem.remember("sig-worker", cfg, succeeded=True, n_iterations=1)
            assert mem.lookup_best("sig-main") == cfg
            assert mem.lookup_best("sig-worker") == cfg
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=5)
    assert not errors, f"cross-thread access raised: {errors}"


# ── #3025: a remembered config only replays under the same runtime ──────────


def test_lookup_misses_after_a_version_change(monkeypatch):
    """An upgrade re-derives the config instead of replaying the old one."""
    from goldenmatch.core import autoconfig_memory as am

    mem = AutoConfigMemory(db_path=":memory:")
    monkeypatch.setattr(am, "_goldenmatch_version", lambda: "1.0.0")
    mem.remember("sig1", _config(), succeeded=True, n_iterations=1)
    assert mem.lookup_best("sig1") is not None
    monkeypatch.setattr(am, "_goldenmatch_version", lambda: "1.0.1")
    assert mem.lookup_best("sig1") is None


def test_lookup_misses_when_a_goldenmatch_setting_changes(monkeypatch):
    """An env kill-switch set after the run is honoured, not replayed over."""
    monkeypatch.delenv("GOLDENMATCH_TF_NAME_WEIGHTING", raising=False)
    mem = AutoConfigMemory(db_path=":memory:")
    mem.remember("sig1", _config(), succeeded=True, n_iterations=1)
    monkeypatch.setenv("GOLDENMATCH_TF_NAME_WEIGHTING", "0")
    assert mem.lookup_best("sig1") is None
    monkeypatch.delenv("GOLDENMATCH_TF_NAME_WEIGHTING")
    assert mem.lookup_best("sig1") is not None


def test_runtime_key_ignores_credentials_paths_and_the_memory_switch():
    from goldenmatch.core.autoconfig_memory import runtime_key

    base = {"GOLDENMATCH_NATIVE": "auto"}
    noise = {
        **base,
        "GOLDENMATCH_MCP_TOKEN": "t",
        "GOLDENMATCH_GPU_API_KEY": "k",
        "GOLDENMATCH_DATABASE_URL": "postgres://x",
        "GOLDENMATCH_VECTOR_INDEX_DIR": "/tmp/x",
        "GOLDENMATCH_AUTOCONFIG_MEMORY": "1",
        "UNRELATED": "y",
    }
    assert runtime_key(noise) == runtime_key(base)
    assert runtime_key({"GOLDENMATCH_NATIVE": "0"}) != runtime_key(base)


def test_pre_3025_rows_are_not_replayed(tmp_path):
    """A store from before the runtime_key column is migrated, and its rows miss."""
    import sqlite3

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE autoconfig_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_signature TEXT NOT NULL,
            committed_config_json TEXT NOT NULL,
            succeeded INTEGER NOT NULL,
            n_iterations INTEGER NOT NULL,
            f1_proxy REAL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO autoconfig_runs (profile_signature, committed_config_json, "
        "succeeded, n_iterations, created_at) VALUES (?, ?, 1, 1, ?)",
        ("sig1", _config().model_dump_json(), "2026-09-25T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()

    mem = AutoConfigMemory(db_path=db)
    assert mem.lookup_best("sig1") is None
    mem.remember("sig1", _config(), succeeded=True, n_iterations=1)
    assert mem.lookup_best("sig1") is not None
    mem.close()


def test_rows_per_signature_are_capped():
    from goldenmatch.core.autoconfig_memory import _MAX_ROWS_PER_SIGNATURE

    mem = AutoConfigMemory(db_path=":memory:")
    for _ in range(_MAX_ROWS_PER_SIGNATURE + 3):
        mem.remember("sig1", _config(), succeeded=True, n_iterations=1)
    mem.remember("sig2", _config(), succeeded=True, n_iterations=1)
    assert len(mem.all_for("sig1")) == _MAX_ROWS_PER_SIGNATURE
    assert len(mem.all_for("sig2")) == 1


def test_lookup_with_date_returns_when_the_config_was_stored():
    mem = AutoConfigMemory(db_path=":memory:")
    mem.remember("sig1", _config(), succeeded=True, n_iterations=1)
    hit = mem.lookup_best_with_date("sig1")
    assert hit is not None
    cfg, stored_at = hit
    assert cfg == _config()
    assert stored_at[:4].isdigit() and stored_at[4] == "-"
