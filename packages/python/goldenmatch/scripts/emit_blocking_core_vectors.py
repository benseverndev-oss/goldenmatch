"""Golden vectors for the auto-config blocking builder (``decide_blocking``).

Migration M7 (``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``)
moved ``build_blocking`` and the adaptive / learned-blocking promotions into
``autoconfig-core``. This script writes ``autoconfig-core/golden/blocking_vectors.json``.

Each case is one real ``build_blocking`` call on a real frame. The input is what
the host sent the core by the end of the two-phase exchange (profiles, knobs and
every measurement the core asked for); ``rounds`` lists the keys the core asked
for in each ``need``; ``expected`` is what the PURE PYTHON builder
(``autoconfig._build_blocking_pure``, the pre-M7 body) returned on the same
frame, as the ``BlockingConfig`` fields it set, plus its log lines. The script
refuses to write a case where the core and the pure builder disagree.

- **real frames**: every ``build_blocking`` call ``_legacy_auto_configure_v0``
  and ``auto_configure_df`` make on the eight cross-engine conformance datasets;
- **random frames**: seeded frames and hand-set profiles aimed at every branch
  (exact keys and the n_unique sort, the surrogate guard, the #876 typed
  projection and pairs budget, cost-aware demotion, the bibliographic year
  refinement, bounded compounds, text corpora (token / simhash / lsh), the
  strong-ID union, the LLM suggestion, the greedy compound and its #715 gate,
  the name and geo passes, the date pass, the degenerate config, the #410
  composite, canopy and the last-resort keys), across knob settings, source
  partitions and ``n_rows_full`` from the frame size to 10^8.

``promotion`` cases pin ``decide_blocking_promotion`` against
``_maybe_promote_blocking_to_adaptive`` and the >= 50K learned upgrade.

``autoconfig-core/tests/blocking_golden.rs`` (Rust),
``tests/test_autoconfig_blocking_core_parity.py`` (Python) and the TS
``autoconfig-blocking-core.parity.test.ts`` replay them.

Usage::

    uv run --no-sync python packages/python/goldenmatch/scripts/emit_blocking_core_vectors.py
    uv run --no-sync python packages/python/goldenmatch/scripts/emit_blocking_core_vectors.py --check
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import json
import logging
import os
import random
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[4]
OUT = REPO / "packages/rust/extensions/autoconfig-core/golden/blocking_vectors.json"
DATASETS = REPO / "packages/typescript/goldenmatch/tests/parity/fixtures/autoconfig-conformance"
SEED = 20261218
N_RANDOM = 420
N_PROMOTION = 120

KNOB_ENV = (
    "GOLDENMATCH_BLOCKING_MAX_RATIO",
    "GOLDENMATCH_BLOCKING_MIN_RATIO",
    "GOLDENMATCH_BLOCKING_PAIRS_PER_ROW",
    "GOLDENMATCH_BLOCKING_CARDINALITY_SCALER",
    "GOLDENMATCH_BLOCKING_COST_AWARE",
)
# Host-side LLM log lines (the measurer emits them, not the core).
_HOST_LOG = re.compile(r"^(LLM suggestion (accepted|rejected)|All LLM blocking|LLM blocking key suggestion|LLM returned)")
_OVERLAP_LOG = re.compile(r"^Blocking key '(.*)' has 0% overlap between sources ")


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[dict[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if _HOST_LOG.match(msg):
            return
        m = _OVERLAP_LOG.match(msg)
        if m:
            self.lines.append({"level": "source_overlap_zero", "msg": m.group(1)})
            return
        level = "warning" if record.levelno >= logging.WARNING else "info"
        self.lines.append({"level": level, "msg": msg})


@contextlib.contextmanager
def _captured() -> Iterator[_Capture]:
    lg = logging.getLogger("goldenmatch.core.autoconfig")
    h = _Capture()
    old_level, old_prop = lg.level, lg.propagate
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    lg.propagate = False
    try:
        yield h
    finally:
        lg.removeHandler(h)
        lg.setLevel(old_level)
        lg.propagate = old_prop


def _dump(cfg: Any) -> dict[str, Any]:
    return cfg.model_dump(mode="json", exclude_unset=True)


@contextlib.contextmanager
def _env(values: dict[str, str]) -> Iterator[None]:
    saved = {k: os.environ.get(k) for k in KNOB_ENV}
    for k in KNOB_ENV:
        os.environ.pop(k, None)
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextlib.contextmanager
def _host(*, block_scoring: bool | None, embedder: bool, llm: Any) -> Iterator[None]:
    """Fix the host facts both paths read: native block scoring, the embedder
    probe and the LLM suggestion."""
    from goldenmatch.core import _native_loader as nl
    from goldenmatch.core import autoconfig as ac

    real_enabled = nl.native_enabled
    saved = (ac._embedder_available, ac._llm_suggest_blocking_keys)

    def enabled(feature: str, *a: Any, **k: Any) -> bool:
        if feature == "block_scoring" and block_scoring is not None:
            return block_scoring
        return real_enabled(feature, *a, **k)

    nl.native_enabled = enabled  # type: ignore[assignment]
    ac._embedder_available = lambda config=None: embedder  # type: ignore[assignment]
    ac._llm_suggest_blocking_keys = lambda *a, **k: copy.deepcopy(llm)  # type: ignore[assignment]
    try:
        yield
    finally:
        nl.native_enabled = real_enabled  # type: ignore[assignment]
        ac._embedder_available, ac._llm_suggest_blocking_keys = saved


def run_pure(profiles: list[Any], df: Any, llm_provider: str | None, n_rows_full: int | None) -> dict[str, Any]:
    """The pre-M7 builder, with the strong-ID union through its pure-Python mirror."""
    from goldenmatch.core import autoconfig as ac
    from goldenmatch.core import blocking_union_core as buc

    saved = (ac.union_via_core_enabled, buc._native)
    ac.union_via_core_enabled = lambda: True  # type: ignore[assignment]
    buc._native = lambda: None  # type: ignore[assignment]
    try:
        with _captured() as cap:
            cfg = ac._build_blocking_pure(profiles, df, llm_provider, n_rows_full=n_rows_full)
    finally:
        ac.union_via_core_enabled, buc._native = saved
    return {"config": cfg, "logs": cap.lines}


def run_core(profiles: list[Any], df: Any, llm_provider: str | None, n_rows_full: int | None) -> dict[str, Any]:
    from goldenmatch.core import autoconfig_blocking_core as abc

    rounds: list[list[str]] = []
    real = abc.decide_blocking

    def _spy(inp: dict[str, Any]) -> dict[str, Any]:
        out = real(inp)
        if out["kind"] == "need":
            rounds.append([r["key"] for r in out["measure"]])
        return out

    record: list[dict[str, Any]] = []
    abc.decide_blocking = _spy  # type: ignore[assignment]
    try:
        with _captured():
            cfg = abc.resolve_blocking(profiles, df, llm_provider, n_rows_full=n_rows_full, record=record)
    finally:
        abc.decide_blocking = real  # type: ignore[assignment]
    return {"config": cfg, "input": record[0]["input"], "output": record[0]["expected"], "rounds": rounds}


def make_case(source: str, profiles: list[Any], df: Any, llm_provider: str | None,
              n_rows_full: int | None) -> dict[str, Any]:
    pure = run_pure(profiles, df, llm_provider, n_rows_full)
    core = run_core(profiles, df, llm_provider, n_rows_full)
    from_llm = core["output"]["from_llm"]
    expected = {
        "kind": "decided",
        "config": None if from_llm else _dump(pure["config"]),
        "from_llm": from_llm,
        "logs": pure["logs"],
    }
    got = dict(core["output"])
    if got != expected or _dump(core["config"]) != _dump(pure["config"]):
        raise SystemExit(
            f"core and pure builder disagree ({source}):\n"
            f"  pure: {json.dumps(expected)}\n  core: {json.dumps(got)}"
        )
    return {"source": source, "input": core["input"], "rounds": core["rounds"], "expected": expected}


# ── Real frames ─────────────────────────────────────────────────────────────

def real_frame_cases() -> list[dict[str, Any]]:
    import polars as pl
    from goldenmatch.core import autoconfig as ac

    calls: list[tuple[list[Any], Any, str | None, int | None]] = []
    real = ac.build_blocking

    def _record(profiles: Any, df: Any, llm_provider: Any = None, *, n_rows_full: Any = None) -> Any:
        calls.append((copy.deepcopy(profiles), df, llm_provider, n_rows_full))
        return real(profiles, df, llm_provider, n_rows_full=n_rows_full)

    ac.build_blocking = _record  # type: ignore[assignment]
    try:
        for f in sorted(DATASETS.glob("*.json")):
            ds = json.loads(f.read_text(encoding="utf-8"))
            df = pl.DataFrame({k: pl.Series(v, dtype=pl.Utf8) for k, v in ds["columns"].items()})
            ac._legacy_auto_configure_v0(df)
            with contextlib.suppress(Exception):
                ac.auto_configure_df(df, allow_red_config=True)
    finally:
        ac.build_blocking = real  # type: ignore[assignment]
    cases = []
    seen: set[str] = set()
    for profiles, df, llm, n_full in calls:
        with _host(block_scoring=None, embedder=False, llm=None):
            case = make_case("real", profiles, df, llm, n_full)
        key = json.dumps(case["input"], sort_keys=True)
        if key not in seen:
            seen.add(key)
            cases.append(case)
    return cases


# ── Random frames ───────────────────────────────────────────────────────────

NAMES = {
    "email": ["email", "contact"],
    "phone": ["phone", "tel"],
    "zip": ["zip", "postcode"],
    "identifier": ["member_id", "npi", "account_no", "code"],
    "year": ["year", "pub_year"],
    "exact_derived": ["__title_key__", "__brand__"],
    "name": ["first_name", "last_name", "surname", "full_name", "company", "manufacturer"],
    "multi_name": ["authors"],
    "geo": ["city", "state", "country"],
    "date": ["dob", "created", "birth_date"],
    "numeric": ["price", "amount"],
    "string": ["notes_short", "category"],
    "address": ["address", "street"],
    "description": ["description", "title", "body"],
    "month": ["birth_month"],
    "boolean": ["is_active"],
}
BIBLIO = ["title", "authors", "venue", "year"]


def _values(rng: random.Random, n: int, name: str, regime: str, null: float,
            sources: list[str] | None, disjoint: bool) -> list[str | None]:
    k = {"const": 1, "tiny": 3, "low": max(2, n // 50), "mid": max(2, n // 6),
         "high": max(2, n // 2), "unique": max(1, n)}[regime]
    out: list[str | None] = []
    for i in range(n):
        if rng.random() < null:
            out.append(None)
            continue
        if regime == "unique":
            v = i
        elif rng.random() < 0.5:  # skewed: a hot value, then a tail
            v = min(int(1.0 / (1.0 - rng.random() + 1e-9)) - 1, k - 1)
        else:
            v = rng.randrange(k)
        val = f"{name[:3]}{v}"
        if sources is not None and disjoint:
            val = f"{sources[i % len(sources)]}-{val}"
        out.append(val)
    return out


def random_frame(rng: random.Random) -> tuple[list[Any], Any, str | None, int | None, dict[str, Any]]:
    import polars as pl
    from goldenmatch.core.autoconfig import ColumnProfile

    n = rng.choice([0, 1, 2, 3, 8, 20, 60, 150, 400, 900, 2500])
    if rng.random() < 0.03:
        n = rng.choice([45_000, 80_000])
    multi_source = rng.random() < 0.15
    sources = ["a", "b"] if multi_source else None
    types = list(NAMES)
    ncols = rng.randint(1, 7)
    chosen: list[tuple[str, str]] = []
    if rng.random() < 0.12:
        chosen = [(t, nm) for nm, t in zip(BIBLIO, ["description", "multi_name", "geo", "year"])][: rng.randint(2, 4)]
    shape = rng.random()
    if shape < 0.1:  # bounded exact keys only: the #876 bounded compound
        chosen = [("zip", "zip"), ("year", "year"), ("month", "birth_month"), ("boolean", "is_active")]
        chosen = chosen[: rng.randint(2, 4)] + ([("name", "last_name")] if rng.random() < 0.3 else [])
    elif shape < 0.18:  # bibliographic exact key plus publication year (#2633)
        chosen = [("exact_derived", "__title_key__"), ("year", "year"), ("description", "title"),
                  ("multi_name", "authors")][: rng.randint(2, 4)]
    while len(chosen) < ncols:
        t = rng.choice(types)
        nm = rng.choice(NAMES[t])
        if nm in {c[1] for c in chosen}:
            continue
        chosen.append((t, nm))
    data: dict[str, list[str | None]] = {}
    profiles = []
    for t, nm in chosen:
        regime = rng.choice(["const", "tiny", "low", "mid", "high", "unique"])
        null = rng.choice([0.0, 0.0, 0.05, 0.19, 0.21, 0.5, 0.65, 1.0])
        disjoint = multi_source and rng.random() < 0.4
        vals = _values(rng, n, nm, regime, null, sources, disjoint)
        data[nm] = vals
        nn = [v for v in vals if v is not None]
        card = (len(set(nn)) / len(nn)) if nn else 0.0
        card = rng.choice([card, card, card, 1.0, 0.04, 0.3, 0.6, 0.97])
        full = rng.choice([None, None, None, 1.0, 0.5, card])
        avg_len = rng.choice([0.0, 0.0, 12.0, 54.3, 120.0, 120.5, 300.0])
        profiles.append(ColumnProfile(
            name=nm, dtype="Utf8", col_type=t, confidence=0.9,
            null_rate=null, cardinality_ratio=card, full_cardinality_ratio=full,
            avg_len=avg_len,
        ))
    if sources is not None:
        data["__source__"] = [sources[i % 2] for i in range(n)]
    df = pl.DataFrame(data, schema={c: pl.Utf8 for c in data})
    n_full = rng.choice([None, None, n, n * 10, n * 1000, 1_000_000, 100_000_000])
    llm_provider = "stub" if rng.random() < 0.08 else None
    knobs: dict[str, str] = {}
    if rng.random() < 0.2:
        knobs["GOLDENMATCH_BLOCKING_MAX_RATIO"] = rng.choice(["0.3", "0.9", "0.05"])
    if rng.random() < 0.15:
        knobs["GOLDENMATCH_BLOCKING_MIN_RATIO"] = rng.choice(["0.0", "0.05"])
    if rng.random() < 0.2:
        knobs["GOLDENMATCH_BLOCKING_PAIRS_PER_ROW"] = rng.choice(["1", "5", "1000"])
    if rng.random() < 0.12:
        knobs["GOLDENMATCH_BLOCKING_CARDINALITY_SCALER"] = "observed"
    if rng.random() < 0.3:
        knobs["GOLDENMATCH_BLOCKING_COST_AWARE"] = "1"
    host = {
        "block_scoring": rng.random() < 0.5,
        "embedder": rng.random() < 0.5,
        "llm_accepts": rng.random() < 0.5,
        "knobs": knobs,
    }
    return profiles, df, llm_provider, n_full, host


def random_cases(rng: random.Random) -> list[dict[str, Any]]:
    from goldenmatch.config.schemas import BlockingConfig, BlockingKeyConfig

    cases = []
    while len(cases) < N_RANDOM:
        profiles, df, llm_provider, n_full, host = random_frame(rng)
        if not profiles:
            continue
        llm_cfg = None
        if host["llm_accepts"]:
            f = profiles[0].name
            llm_cfg = BlockingConfig(
                keys=[BlockingKeyConfig(fields=[f], transforms=["lowercase", "strip"])],
                strategy="multi_pass",
                passes=[BlockingKeyConfig(fields=[f], transforms=["lowercase", "strip"])],
                max_block_size=1000, skip_oversized=True,
            )
        with _env(host["knobs"]), _host(
            block_scoring=host["block_scoring"], embedder=host["embedder"], llm=llm_cfg,
        ):
            cases.append(make_case("random", profiles, df, llm_provider, n_full))
    return cases


# ── Boundary frames ─────────────────────────────────────────────────────────
#
# Random frames rarely land exactly on a threshold, so a `<=` flipped to `<`
# in the core could pass every random case. These frames are built to sit ON
# the boundaries: null rates of exactly 0.2 / 0.6, blocks of exactly the safe
# size, projected blocks whose pairs-per-row equals the budget, cardinality
# ratios equal to the knob ratios. Candidates come from their own seed;
# BOUNDARY_PICKS keeps the ones that catch a comparison flip in
# `blocking.rs` nothing else catches (found by flipping each comparison and
# replaying the candidates), so the committed set stays small and the file
# stays reproducible.

BOUNDARY_SEED = SEED + 1
BOUNDARY_PICKS: list[int] = [7, 93, 204, 210, 242, 661, 1357, 1942, 2027]


def _blocked(n: int, name: str, block: int, null_count: int,
             sources: list[str] | None, disjoint: bool) -> list[str | None]:
    """Values in runs of exactly `block` (max group size `block` when
    n >= block); the first `null_count` rows are null."""
    out: list[str | None] = []
    for i in range(n):
        if i < null_count:
            out.append(None)
            continue
        val = f"{name[:3]}{(i - null_count) // max(block, 1)}"
        if sources is not None and disjoint:
            val = f"{sources[i % len(sources)]}-{val}"
        out.append(val)
    return out


def boundary_frame(rng: random.Random) -> tuple[list[Any], Any, str | None, int | None, dict[str, Any]]:
    import polars as pl
    from goldenmatch.core.autoconfig import ColumnProfile

    n = rng.choice([0, 2, 3, 5, 10, 20, 40, 50, 100, 200, 400, 1000, 1005, 2000, 5000])
    multi_source = rng.random() < 0.15
    sources = ["a", "b"] if multi_source else None
    types = list(NAMES)
    chosen: list[tuple[str, str]] = []
    if rng.random() < 0.3:
        chosen = [("geo", rng.choice(NAMES["geo"])), ("name", rng.choice(NAMES["name"]))]
    if rng.random() < 0.2:
        chosen.append(("date", rng.choice(NAMES["date"])))
    if rng.random() < 0.15:  # an exact key with two year refinements that can tie
        chosen = [("exact_derived", "__title_key__"), ("year", "year"), ("date", "dob")]
    ncols = rng.randint(max(1, len(chosen)), 6)
    while len(chosen) < ncols:
        t = rng.choice(types)
        nm = rng.choice(NAMES[t])
        if nm in {c[1] for c in chosen}:
            continue
        chosen.append((t, nm))
    data: dict[str, list[str | None]] = {}
    profiles = []
    for t, nm in chosen:
        null_frac = rng.choice([0.0, 0.0, 0.2, 0.2, 0.4, 0.6, 0.6, 0.8])
        null_count = int(round(null_frac * n))
        block = rng.choice([1, 2, 3, 4, 5, 10, 11, 12, 20, 21, 50, 1000, 1001, n or 1])
        disjoint = multi_source and rng.random() < 0.3
        vals = _blocked(n, nm, block, null_count, sources, disjoint)
        data[nm] = vals
        nn = [v for v in vals if v is not None]
        card = (len(set(nn)) / len(nn)) if nn else 0.0
        card = rng.choice([card, card, card, 0.1, 0.5, 0.001, 0.95, 1.0, 0.3, 0.05, 0.33, 0.77])
        full = rng.choice([None, None, card, 1.0])
        avg_len = rng.choice([0.0, 12.0, 120.0, 120.5])
        profiles.append(ColumnProfile(
            name=nm, dtype="Utf8", col_type=t, confidence=0.9,
            null_rate=(null_count / n) if n else 0.0, cardinality_ratio=card,
            full_cardinality_ratio=full, avg_len=avg_len,
        ))
    if sources is not None:
        data["__source__"] = [sources[i % 2] for i in range(n)]
    df = pl.DataFrame(data, schema={c: pl.Utf8 for c in data})
    n_full = rng.choice([None, None, n, n * 2, n * 3, n * 10, 40_000, 40_040, 1_000_000])
    knobs: dict[str, str] = {}
    if rng.random() < 0.5:
        knobs["GOLDENMATCH_BLOCKING_PAIRS_PER_ROW"] = rng.choice(["1", "2", "5", "10"])
    if rng.random() < 0.3:
        knobs["GOLDENMATCH_BLOCKING_MAX_RATIO"] = rng.choice(["0.3", "0.1", "0.05", "0.25", "0.95", "1.0"])
    if rng.random() < 0.3:
        knobs["GOLDENMATCH_BLOCKING_MIN_RATIO"] = rng.choice(["0.05", "0.1", "0.01"])
    if rng.random() < 0.1:
        knobs["GOLDENMATCH_BLOCKING_CARDINALITY_SCALER"] = "observed"
    if rng.random() < 0.3:
        knobs["GOLDENMATCH_BLOCKING_COST_AWARE"] = "1"
    host = {
        "block_scoring": rng.random() < 0.5,
        "embedder": rng.random() < 0.5,
        "llm_accepts": False,
        "knobs": knobs,
    }
    return profiles, df, None, n_full, host


def boundary_handmade() -> list[tuple[Any, ...]]:
    """Ties the random boundary frames do not reach."""
    import polars as pl
    from goldenmatch.core.autoconfig import ColumnProfile

    def prof(name: str, t: str, card: float, *, null: float = 0.0, avg: float = 0.0) -> Any:
        return ColumnProfile(name=name, dtype="Utf8", col_type=t, confidence=0.9,
                             null_rate=null, cardinality_ratio=card, avg_len=avg)

    host = {"block_scoring": False, "embedder": False, "llm_accepts": False, "knobs": {}}
    frames: list[tuple[Any, ...]] = []
    # 1. Bibliographic exact key with two year refinements whose compound
    #    blocks tie: `min(..., key=...)` keeps the FIRST.
    n = 200
    years = [str(1990 + (i % 20)) for i in range(n)]
    data = {
        "__title_key__": [f"t{i // 2}" for i in range(n)],
        "year": years,
        "pub_year": list(years),
        "title": [f"A study of thing {i // 2}" for i in range(n)],
        "authors": [f"Smith J, Doe A {i % 37}" for i in range(n)],
        "venue": [f"Journal {i % 9}" for i in range(n)],
    }
    frames.append((
        [prof("__title_key__", "exact_derived", 0.5), prof("year", "year", 0.1),
         prof("pub_year", "year", 0.1), prof("title", "description", 0.5, avg=22.0),
         prof("authors", "multi_name", 0.185, avg=16.0), prof("venue", "geo", 0.045, avg=9.0)],
        pl.DataFrame(data, schema={c: pl.Utf8 for c in data}), None, None, host,
    ))
    # 2. Two free-text columns tied on rounded cardinality AND average length:
    #    the sketch column is the FIRST maximal.
    n = 300
    data = {
        "description": [f"red widget model {i} with extra words here" for i in range(n)],
        "body": [f"blue gadget series {i} with other words there" for i in range(n)],
    }
    frames.append((
        [prof("description", "description", 1.0, avg=150.0), prof("body", "description", 1.0, avg=150.0)],
        pl.DataFrame(data, schema={c: pl.Utf8 for c in data}), None, None, host,
    ))
    # 3. A two-row frame reaching the composite key (n_rows == 2 is allowed).
    #    Numeric columns, so the greedy compound (which needs nonnull_ratio <
    #    max_ratio on them) does not claim it first.
    data = {"price": ["1", "1"], "amount": ["2", "2"]}
    frames.append((
        [prof("price", "numeric", 0.0001), prof("amount", "numeric", 0.0001)],
        pl.DataFrame(data, schema={c: pl.Utf8 for c in data}), None, 1_000_000, host,
    ))
    return frames


def _run_frames(frames: list[tuple[Any, ...]], source: str) -> list[dict[str, Any]]:
    out = []
    for profiles, df, llm_provider, n_full, host in frames:
        with _env(host["knobs"]), _host(
            block_scoring=host["block_scoring"], embedder=host["embedder"], llm=None,
        ):
            out.append(make_case(source, profiles, df, llm_provider, n_full))
    return out


def boundary_candidates(count: int) -> list[tuple[Any, ...]]:
    rng = random.Random(BOUNDARY_SEED)
    frames = []
    while len(frames) < count:
        f = boundary_frame(rng)
        if f[0]:
            frames.append(f)
    return frames


def boundary_cases() -> list[dict[str, Any]]:
    frames = boundary_candidates(max(BOUNDARY_PICKS) + 1) if BOUNDARY_PICKS else []
    picked = [frames[i] for i in BOUNDARY_PICKS]
    return _run_frames(picked + boundary_handmade(), "boundary")


# ── Promotions ──────────────────────────────────────────────────────────────

def promotion_cases(rng: random.Random) -> list[dict[str, Any]]:
    from goldenmatch.config.schemas import BlockingConfig, BlockingKeyConfig
    from goldenmatch.core import autoconfig as ac
    from goldenmatch.core.autoconfig import ColumnProfile

    cases = []
    for _ in range(N_PROMOTION):
        strategy = rng.choice(["static", "multi_pass", "canopy", "token", "lsh", "adaptive"])
        names = ["member_id", "email", "last_name", "zip"]
        types = {"member_id": "identifier", "email": "email", "last_name": "name", "zip": "zip"}
        has_keys = strategy not in ("token", "lsh") and rng.random() < 0.9
        keys = [BlockingKeyConfig(fields=[rng.choice(names)])] if has_keys else []
        passes = None
        if strategy == "multi_pass":
            passes = [
                BlockingKeyConfig(fields=rng.choice([["member_id"], ["email"], ["last_name", "zip"], ["last_name"]]))
                for _ in range(rng.randint(1, 3))
            ]
        kw: dict[str, Any] = {"keys": keys, "strategy": strategy, "passes": passes}
        if not has_keys:
            kw["auto_suggest"] = True
        if strategy == "canopy":
            from goldenmatch.config.schemas import CanopyConfig
            kw["canopy"] = CanopyConfig(fields=["last_name"], loose_threshold=0.3, tight_threshold=0.7)
        if strategy == "token":
            from goldenmatch.config.schemas import TokenBlockingConfig
            kw["token"] = TokenBlockingConfig(column="last_name")
        if strategy == "lsh":
            from goldenmatch.config.schemas import LSHKeyConfig
            kw["lsh"] = LSHKeyConfig(column="last_name", threshold=0.5)
        kw["max_block_size"] = rng.choice([1000, 5000, 25_000])
        blocking = BlockingConfig(**kw)
        profiles = [ColumnProfile(name=nm, dtype="Utf8", col_type=types[nm], confidence=0.9) for nm in names]
        n_rows = rng.choice([10, 50_000, 999_999, 1_000_000, 3_000_000])
        total = rng.choice([n_rows, 49_999, 50_000, 400_000, 1_000_000, 4_000_000, 300_000_000])
        native_scoring = rng.random() < 0.5
        # The pure path, exactly as `_legacy_auto_configure_v0` runs it.
        b = ac._maybe_promote_blocking_to_adaptive(blocking.model_copy(deep=True), n_rows)
        assert b is not None
        if total >= 50_000:
            if ac._is_strong_identifier_union(b, profiles) or not b.keys:
                pass
            else:
                b.strategy = "learned"
                b.learned_sample_size = ac._learned_sample_size(total)
                b.learned_min_recall = 0.95
                b.skip_oversized = True
                b.max_block_size = ac._learned_block_cap(total, b.max_block_size, native_scoring)
        inp = {
            "strategy": blocking.strategy,
            "has_keys": bool(blocking.keys),
            "passes": [{"fields": list(p.fields)} for p in (blocking.passes or [])],
            "max_block_size": int(blocking.max_block_size),
            "n_rows": n_rows,
            "total_rows": total,
            "native_scoring": native_scoring,
            "col_types": {p.name: p.col_type for p in profiles},
        }
        learned = None
        kept = None
        if total >= 50_000:
            if b.strategy == "learned":
                learned = {
                    "learned_sample_size": b.learned_sample_size,
                    "learned_min_recall": b.learned_min_recall,
                    "max_block_size": b.max_block_size,
                }
            elif ac._is_strong_identifier_union(b, profiles):
                kept = "strong_id_union"
            else:
                kept = "no_keys"
        expected = {
            "adaptive": blocking.strategy == "static" and n_rows >= 1_000_000,
            "learned": learned,
            "kept": kept,
        }
        cases.append({"source": "promotion", "input": inp, "expected": expected})
    return cases


def build_vectors() -> dict[str, Any]:
    from goldenmatch.core.autoconfig_blocking_core import blocking_core_enabled

    if not blocking_core_enabled():
        raise SystemExit("the native kernel with autoconfig_decide_blocking is required (scripts/build_native.py)")
    rng = random.Random(SEED)
    with _env({}):
        cases = real_frame_cases()
    cases += random_cases(rng)
    promotion = promotion_cases(rng)
    with _env({}):
        cases += boundary_cases()
    return {"seed": SEED, "cases": cases, "promotion": promotion}


def render(doc: dict[str, Any]) -> str:
    lines = [json.dumps(c, separators=(",", ":"), ensure_ascii=False) for c in doc["cases"]]
    plines = [json.dumps(c, separators=(",", ":"), ensure_ascii=False) for c in doc["promotion"]]
    return (
        f'{{"seed":{doc["seed"]},"cases":[\n' + ",\n".join(lines)
        + '\n],"promotion":[\n' + ",\n".join(plines) + "\n]}\n"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="fail if the committed file is stale")
    ap.add_argument("--candidates", type=int, default=0,
                    help="write this many boundary candidates to --out (for re-picking BOUNDARY_PICKS)")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    os.environ.setdefault("GOLDENMATCH_AUTOCONFIG_MEMORY", "0")
    if args.candidates:
        with _env({}):
            cands = _run_frames(boundary_candidates(args.candidates) + boundary_handmade(), "boundary")
        args.out.write_text(render({"seed": BOUNDARY_SEED, "cases": cands, "promotion": []}), encoding="utf-8")
        print(f"wrote {len(cands)} candidates to {args.out}")
        return 0
    text = render(build_vectors())
    if args.check:
        if not OUT.exists() or OUT.read_text(encoding="utf-8") != text:
            print(f"{OUT} is stale; re-run without --check", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
