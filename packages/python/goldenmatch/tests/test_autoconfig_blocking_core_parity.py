"""M7: the auto-config blocking builder through ``autoconfig-core`` == the pure-Python builder.

``build_blocking`` and the adaptive / learned-blocking promotions are owned by
the Rust core (``autoconfig-core/src/blocking.rs``) and routed through the
native wheel in two phases (the core names candidate keys, this host measures
them, the core decides); ``autoconfig._build_blocking_pure`` is the fallback
behind ``GOLDENMATCH_NATIVE=0``.

- the committed golden vectors replay through the kernel round by round (the
  same keys asked in each ``need``, the same config and log lines);
- random frames (``scripts/emit_blocking_core_vectors.py``) give the same
  ``BlockingConfig`` and log lines through the core and the pure builder;
- ``_legacy_auto_configure_v0`` and ``auto_configure_df`` on the conformance
  datasets give identical blocking with the core on and off, and a call counter
  on the kernel fails the test if the core were bypassed;
- ``test_blocking_vectors_are_fresh`` keeps the vectors (replayed by
  ``autoconfig-core/tests/blocking_golden.rs`` and the TS parity test) in step.
"""
from __future__ import annotations

import importlib.util
import json
import random
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "emit_blocking_core_vectors.py"
_spec = importlib.util.spec_from_file_location("emit_blocking_core_vectors", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gen = importlib.util.module_from_spec(_spec)
sys.modules["emit_blocking_core_vectors"] = gen
_spec.loader.exec_module(gen)

from goldenmatch.core import autoconfig_blocking_core as abc  # noqa: E402
from goldenmatch.core._native_loader import native_module  # noqa: E402


@pytest.fixture
def counted(monkeypatch):
    """Force the native path and count every core call."""
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
    monkeypatch.setenv("GOLDENMATCH_AUTOCONFIG_MEMORY", "0")
    nm = native_module()
    if nm is None or not hasattr(nm, abc._SYMBOL) or not abc.blocking_core_enabled():
        pytest.skip("native wheel without the M7 decide_blocking kernel")
    calls = {"decide": 0, "promotion": 0}
    real = abc._kernel

    def _counting(symbol):
        fn = real(symbol)
        if fn is None:
            return None
        slot = "decide" if symbol == abc._SYMBOL else "promotion"

        def _wrapped(payload):
            calls[slot] += 1
            return fn(payload)

        return _wrapped

    monkeypatch.setattr(abc, "_kernel", _counting)
    return calls


def _vectors():
    return json.loads(gen.OUT.read_text(encoding="utf-8"))


def test_vectors_replay_through_the_kernel(counted):
    doc = _vectors()
    for i, case in enumerate(doc["cases"]):
        answers = case["input"]["measured"]
        inp = dict(case["input"], measured={})
        for want in case["rounds"]:
            out = abc.decide_blocking(inp)
            assert out["kind"] == "need", f"case {i}: decided early"
            assert [r["key"] for r in out["measure"]] == want, f"case {i}"
            for k in want:
                inp["measured"][k] = answers[k]
        assert abc.decide_blocking(inp) == case["expected"], f"case {i} ({case['source']})"
    assert counted["decide"] == sum(len(c["rounds"]) + 1 for c in doc["cases"])


def test_promotion_vectors_replay_through_the_kernel(counted):
    from goldenmatch.config.schemas import BlockingConfig, BlockingKeyConfig
    from goldenmatch.core.autoconfig import ColumnProfile

    for case in _vectors()["promotion"]:
        inp = case["input"]
        keys = [BlockingKeyConfig(fields=["member_id"])] if inp["has_keys"] else []
        blocking = BlockingConfig(
            keys=keys,
            strategy="static",
            passes=[BlockingKeyConfig(fields=p["fields"]) for p in inp["passes"]] or None,
            auto_suggest=not keys,
            max_block_size=inp["max_block_size"],
        )
        blocking.strategy = inp["strategy"]
        profiles = [
            ColumnProfile(name=n, dtype="Utf8", col_type=t, confidence=0.9)
            for n, t in inp["col_types"].items()
        ]
        out = json.loads(abc._kernel(abc._PROMOTION_SYMBOL)(json.dumps(inp)))
        assert out == case["expected"]
        assert abc.decide_promotion(
            blocking, profiles, n_rows=inp["n_rows"], total_rows=inp["total_rows"],
        )["adaptive"] == case["expected"]["adaptive"]
    assert counted["promotion"] > 0


def test_core_equals_pure_builder_on_random_frames(counted):
    rng = random.Random(7070)
    for _ in range(60):
        profiles, df, llm_provider, n_full, host = gen.random_frame(rng)
        if not profiles:
            continue
        with gen._env(host["knobs"]), gen._host(
            block_scoring=host["block_scoring"], embedder=host["embedder"], llm=None,
        ):
            gen.make_case("random", profiles, df, llm_provider, n_full)  # raises on any difference
    assert counted["decide"] > 0


def _datasets():
    import polars as pl

    for f in sorted(gen.DATASETS.glob("*.json")):
        ds = json.loads(f.read_text(encoding="utf-8"))
        df = pl.DataFrame({k: pl.Series(v, dtype=pl.Utf8) for k, v in ds["columns"].items()})
        yield ds, df


def _blocking(cfg):
    b = cfg.blocking
    return None if b is None else b.model_dump(mode="json")


def _run_all(ac):
    out = {}
    for ds, df in _datasets():
        v0 = _blocking(ac._legacy_auto_configure_v0(df))
        try:
            committed = _blocking(ac.auto_configure_df(df, allow_red_config=True))
        except Exception as exc:  # noqa: BLE001 -- a refusal is compared as such
            committed = repr(exc)
        out[ds["id"]] = (v0, committed)
    return out


def test_v0_and_committed_blocking_same_with_core_on_and_off(counted, monkeypatch):
    from goldenmatch.core import autoconfig as ac

    core = _run_all(ac)
    assert counted["decide"] >= 16, "build_blocking bypassed the core"
    monkeypatch.setattr(abc, "blocking_core_enabled", lambda: False)
    monkeypatch.setattr(abc, "promotion_core_enabled", lambda: False)
    before = dict(counted)
    pure = _run_all(ac)
    assert counted == before, "the pure run reached the core"
    assert len(core) == 8
    for ds_id in core:
        assert core[ds_id] == pure[ds_id], ds_id


def test_pure_path_runs_without_the_kernel(monkeypatch):
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    assert not abc.blocking_core_enabled()
    from goldenmatch.core.autoconfig import _legacy_auto_configure_v0

    ds, df = next(d for d in _datasets() if d[0]["id"] == "person_medium")
    blocking = _legacy_auto_configure_v0(df).blocking
    assert blocking is not None and blocking.keys


def test_blocking_vectors_are_fresh(counted):
    assert gen.main(["--check"]) == 0, "re-run scripts/emit_blocking_core_vectors.py"


def test_host_measurements_match_the_pure_builder_reads(monkeypatch):
    """Each answer the host gives the core is the value the pure builder reads
    (no kernel needed: this is the host half of the boundary)."""
    import logging

    import polars as pl
    from goldenmatch.core import autoconfig as ac
    from goldenmatch.core.autoconfig import ColumnProfile
    from goldenmatch.core.frame import to_frame

    df = pl.DataFrame({
        "last_name": ["smith", "smith", None, "jones", "lee", "lee"],
        "zip": ["02139", "02139", "10001", None, None, "10001"],
        "member_id": ["a1", "a2", "a3", "a4", "a5", "a6"],
        "__source__": ["x", "x", "x", "y", "y", "y"],
    })
    profiles = [
        ColumnProfile(name=c, dtype="Utf8", col_type=t, confidence=0.9)
        for c, t in (("last_name", "name"), ("zip", "zip"), ("member_id", "identifier"))
    ]
    monkeypatch.setattr(ac, "_embedder_available", lambda config=None: True)
    monkeypatch.setattr(ac, "_llm_suggest_blocking_keys", lambda *a, **k: None)
    m = abc._Measurer(profiles, df, "stub", 1000)
    frame = to_frame(df)

    def ask(kind, fields=(), passes=()):
        return m.measure({"kind": kind, "fields": list(fields), "passes": [list(p) for p in passes]})

    assert ask("null_rate", ["zip"]) == 2 / 6
    assert ask("overlap", ["zip"]) == ac._check_source_overlap(df, "zip")
    assert ask("n_unique", ["last_name"]) == frame.column("last_name").n_unique()
    assert ask("group", ["last_name"]) == {"max": 2, "distinct": 4}
    assert ask("group", ["no_such_column"]) is None
    assert ask("valid_group", ["zip"]) == {"rows": 4, "max": 2, "distinct": 2}
    assert ask("nonnull_ratio", ["zip"]) == 0.5
    assert ask("coverage", passes=[["zip"], ["last_name"]]) == ac._union_coverage(df, [["zip"], ["last_name"]])
    assert ask("joint", ["last_name", "zip"]) == 5
    assert ask("joint", ["last_name", "no_such_column"]) is None
    assert ask("bibliographic") is False
    assert ask("embedder") is True
    assert ask("llm") is False and m.llm_config is None
    with pytest.raises(ValueError):
        ask("bogus")

    knobs = abc.blocking_knobs()
    assert knobs["blocking_max_ratio"] == 0.5 and knobs["pairs_per_row_budget"] == 50
    assert [c["name"] for c in abc.column_inputs(profiles)] == ["last_name", "zip", "member_id"]

    records = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    lg = logging.getLogger("goldenmatch.core.autoconfig")
    lg.addHandler(handler)
    old = lg.level
    lg.setLevel(logging.INFO)
    try:
        abc._emit_logs(
            [{"level": "info", "msg": "a"}, {"level": "warning", "msg": "b"},
             {"level": "source_overlap_zero", "msg": "zip"}],
            frame,
        )
    finally:
        lg.removeHandler(handler)
        lg.setLevel(old)
    msgs = [r.getMessage() for r in records]
    assert msgs[:2] == ["a", "b"]
    assert msgs[2].startswith("Blocking key 'zip' has 0% overlap between sources ")


@pytest.mark.parametrize("engine", ["arrow", "polars"])
def test_overlap_log_names_sources_on_both_engines(engine):
    """The source-overlap warning lists the ``__source__`` values whether the
    host hands ``_emit_logs`` an Arrow table or a polars frame."""
    import logging

    import pyarrow as pa

    data = {"zip": ["1", "2", "3"], "__source__": ["a", "b", "a"]}
    df = pa.table(data)
    if engine == "polars":
        import polars as pl

        df = pl.DataFrame(data)
    records = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    lg = logging.getLogger("goldenmatch.core.autoconfig")
    lg.addHandler(handler)
    try:
        abc._emit_logs([{"level": "source_overlap_zero", "msg": "zip"}], df)
    finally:
        lg.removeHandler(handler)
    msg = records[0].getMessage()
    assert msg.startswith("Blocking key 'zip' has 0% overlap between sources ")
    assert sorted(msg.rsplit("sources ", 1)[1].split(" -- ")[0].split(", ")) == ["a", "b"]
