"""Randomized matchkeys / profiles / blocking, and the weighted-threshold golden vectors.

Migration M9 (``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``)
moved the weighted-matchkey threshold into ``autoconfig-core``
(``src/weighted_threshold.rs``): the ladder, the null / length nudge, and the
finalize step (the blocking rescale plus the constant-field drop). This module
generates seeded random inputs for each step, biased toward the edges (the 0.15
null and 5-char length boundaries, the 0.50 / 0.95 clamps, the 0.05 / 0.99
rescale clamps, rounding ties at 4 places, lossy vs equality-preserving blocking
transforms, single-pass vs multi-pass intersections, unknown / zero / one
``full_n_distinct``), and:

- ``tests/test_autoconfig_threshold_core_parity.py`` runs every case through the
  pure-Python reference and through the core (via the native wheel) and requires
  the same result;
- this script writes ``autoconfig-core/golden/threshold_vectors.json``: the core's
  JSON input for each case plus what the PURE PYTHON reference decided, which
  ``autoconfig-core/tests/threshold_golden.rs`` (Rust) and the TS parity test
  replay. Besides the random cases it records every call the pure path makes
  while auto-configuring the 8 conformance fixture datasets (``origin``
  ``fixture:<id>``), so the vectors carry real-frame inputs too (design doc §7,
  "inputs that look pure but read the frame").

Usage::

    uv run --no-sync python packages/python/goldenmatch/scripts/emit_threshold_core_vectors.py
    uv run --no-sync python packages/python/goldenmatch/scripts/emit_threshold_core_vectors.py --check
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import random
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[4]
OUT = REPO / "packages/rust/extensions/autoconfig-core/golden/threshold_vectors.json"
FIXTURES = REPO / "packages/typescript/goldenmatch/tests/parity/fixtures/autoconfig-conformance"
SEED = 20261218
N_PER_STEP = 120

NAMES = ["first_name", "last_name", "title", "venue", "year", "zip", "city", "__title_key__",
         "email", "type"]
SCORERS = ["jaro_winkler", "jaro_winkler", "token_sort", "ensemble", "exact", "exact", "qgram",
           "embedding", "name_freq_weighted_jw"]
WEIGHTS = [0.2, 0.3, 0.5, 0.8, 1.0, 1.0, 1.5, 2.0]
# 0.578125 (37/64) over two unit weights, one dropped, rescales to exactly
# 0.15625: a round-half-even tie at 4 places. 1.0 reaches the 0.99 clamp.
THRESHOLDS = [0.5, 0.52, 0.55, 0.578125, 0.7, 0.75, 0.8, 0.85, 0.9, 0.93, 0.95, 0.99, 1.0]
NULL_RATES = [0.0, 0.0, 0.05, 0.1, 0.15, 0.2, 0.3, 0.6]
AVG_LENS = [0.0, 3.0, 4.0, 4.99, 5.0, 5.01, 6.0, 12.0, 51.4]
FULL_N = [None, None, None, 0, 1, 1, 2, 30]
SAFE_T = ["lowercase", "strip", "upper", "trim"]
LOSSY_T = ["soundex", "substring:0:5", "token_sort"]


# ---------------------------------------------------------------------------
# Random inputs
# ---------------------------------------------------------------------------

def _pick_float(rng: random.Random, pool: list[float]) -> float:
    return rng.choice(pool) if rng.random() < 0.8 else round(rng.random(), rng.choice([2, 4, 9]))


def _random_field(rng: random.Random, weighted: bool) -> Any:
    from goldenmatch.config.schemas import MatchkeyField

    if weighted and rng.random() < 0.08:
        return MatchkeyField(scorer="record_embedding", columns=["title"],
                             weight=_pick_float(rng, WEIGHTS))
    name = rng.choice(NAMES)
    if not weighted:
        return MatchkeyField(field=name, transforms=["lowercase"])
    return MatchkeyField(field=name, scorer=rng.choice(SCORERS), weight=_pick_float(rng, WEIGHTS),
                         transforms=["lowercase"])


def random_matchkeys(rng: random.Random) -> list[Any]:
    from goldenmatch.config.schemas import MatchkeyConfig

    mks = []
    for i in range(rng.randint(1, 3)):
        kind = rng.choice(["weighted", "weighted", "weighted", "exact"])
        n = rng.randint(1, 5)
        fields = [_random_field(rng, kind == "weighted") for _ in range(n)]
        thr = _pick_float(rng, THRESHOLDS) if kind == "weighted" else rng.choice([None, 0.5])
        mks.append(MatchkeyConfig(name=f"mk{i}", type=kind, threshold=thr, fields=fields))
    return mks


def random_profiles(rng: random.Random) -> list[Any]:
    from goldenmatch.core.autoconfig import ColumnProfile

    out = []
    for name in rng.sample(NAMES, rng.randint(0, len(NAMES))):
        avg_len: Any = _pick_float(rng, AVG_LENS) * (1 if rng.random() < 0.7 else 10)
        if rng.random() < 0.1:
            avg_len = rng.choice([0, 40, 35])  # the int avg_len the rank floor / domain path writes
        out.append(ColumnProfile(
            name=name, dtype="String", col_type="string", confidence=0.9,
            null_rate=_pick_float(rng, NULL_RATES), cardinality_ratio=0.5, avg_len=avg_len,
            full_n_distinct=rng.choice(FULL_N),
        ))
    return out


def random_blocking(rng: random.Random) -> Any:
    from goldenmatch.config.schemas import BlockingConfig, BlockingKeyConfig

    r = rng.random()
    if r < 0.15:
        return None

    def key() -> Any:
        fields = rng.sample(NAMES, rng.randint(1, 3))
        pool = SAFE_T if rng.random() < 0.8 else SAFE_T + LOSSY_T
        return BlockingKeyConfig(fields=fields, transforms=rng.sample(pool, rng.randint(0, 2)))

    if r < 0.6:
        return BlockingConfig(strategy="static", keys=[key()])
    base = key()
    passes = [base] + [
        BlockingKeyConfig(fields=list(base.fields) + rng.sample(NAMES, rng.randint(0, 1)),
                          transforms=list(base.transforms))
        if rng.random() < 0.5 else key()
        for _ in range(rng.randint(1, 3))
    ]
    return BlockingConfig(strategy="multi_pass", keys=[base], passes=passes)


# ---------------------------------------------------------------------------
# Pure reference -> output JSON (the core's ThresholdOutput shape)
# ---------------------------------------------------------------------------

def expected_ladder(fields: list[Any]) -> dict[str, Any]:
    from goldenmatch.core.autoconfig import _adaptive_threshold_pure

    return {"step": "ladder", "threshold": _adaptive_threshold_pure(fields)}


def expected_nudge(mks: list[Any], profiles: list[Any]) -> dict[str, Any]:
    from goldenmatch.core.autoconfig import _nudge_weighted_thresholds_pure

    work = copy.deepcopy(mks)
    _nudge_weighted_thresholds_pure(work, profiles)
    return {"step": "nudge", "matchkeys": [{"threshold": mk.threshold} for mk in work]}


def expected_finalize(mks: list[Any], blocking: Any, profiles: list[Any]) -> dict[str, Any]:
    """Run the two pure halves separately so the per-half drops are observable."""
    from goldenmatch.core.autoconfig import (
        _drop_constant_scored_fields,
        _drop_uninformative_blocking_fields,
    )

    work = copy.deepcopy(mks)
    originals = [list(mk.fields) for mk in work]
    _drop_uninformative_blocking_fields(work, blocking)
    after_block = [list(mk.fields) for mk in work]
    _drop_constant_scored_fields(work, profiles)
    out = []
    for mk, orig, mid in zip(work, originals, after_block, strict=True):
        ids_mid = {id(f) for f in mid}
        ids_end = {id(f) for f in mk.fields}
        block_dropped = [f for f in orig if id(f) not in ids_mid]
        const_dropped = [f for f in mid if id(f) not in ids_end]
        pct = None
        if block_dropped:
            total = sum(f.fuzzy_weight for f in orig)
            kept = sum(f.fuzzy_weight for f in mid)
            pct = 100.0 * (total - kept) / total if total else 0.0
        out.append({
            "threshold": mk.threshold,
            "keep": [i for i, f in enumerate(orig) if id(f) in ids_end],
            "blocking_dropped": [f.field for f in block_dropped],
            "blocking_share_pct": pct,
            "constant_dropped": [f.field for f in const_dropped],
        })
    return {"step": "finalize", "matchkeys": out}


def random_case(rng: random.Random, step: str) -> dict[str, Any]:
    """One case: the host objects (for the parity test) plus the step."""
    mks = random_matchkeys(rng)
    if step == "ladder":
        return {"step": "ladder", "fields": mks[0].fields if rng.random() < 0.95 else [
            type(mks[0].fields[0])(field="a", weight=1.0)]}
    profiles = random_profiles(rng)
    # Make the profiles name the matchkeys' fields more often than chance.
    if step == "nudge":
        return {"step": "nudge", "matchkeys": mks, "profiles": profiles}
    return {"step": "finalize", "matchkeys": mks, "profiles": profiles,
            "blocking": random_blocking(rng)}


def case_input(case: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.core import autoconfig_threshold_core as atc

    if case["step"] == "ladder":
        return atc.ladder_input(case["fields"])
    if case["step"] == "nudge":
        return atc.nudge_input(case["matchkeys"], case["profiles"])
    return atc.finalize_input(case["matchkeys"], case["blocking"], case["profiles"])


def case_expected(case: dict[str, Any]) -> dict[str, Any]:
    if case["step"] == "ladder":
        return expected_ladder(case["fields"])
    if case["step"] == "nudge":
        return expected_nudge(case["matchkeys"], case["profiles"])
    return expected_finalize(case["matchkeys"], case["blocking"], case["profiles"])


# ---------------------------------------------------------------------------
# Real-frame cases: every call the pure path makes on the fixture datasets
# ---------------------------------------------------------------------------

def fixture_cases() -> list[dict[str, Any]]:
    import polars as pl
    from goldenmatch.core import autoconfig as ac

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import emit_autoconfig_conformance as conf  # noqa: PLC0415
    from goldenmatch.core import autoconfig_controller as acc  # noqa: PLC0415

    saved_env = dict(os.environ)
    saved_budget = acc.ControllerBudget.__dict__["for_dataset"]
    conf._pin_env()
    conf._lift_wall_budget()
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    origin = {"id": ""}

    def record(case: dict[str, Any]) -> None:
        inp = case_input(case)
        key = json.dumps(inp, sort_keys=True)
        if key in seen:
            return
        seen.add(key)
        out.append({"origin": f"fixture:{origin['id']}", "input": inp,
                    "expected": case_expected(case)})

    real = (ac._adaptive_threshold_pure, ac._nudge_weighted_thresholds_pure,
            ac._finalize_weighted_matchkeys_pure)

    def ladder(fields):  # type: ignore[no-untyped-def]
        record({"step": "ladder", "fields": copy.deepcopy(fields)})
        return real[0](fields)

    def nudge(mks, profiles):  # type: ignore[no-untyped-def]
        record({"step": "nudge", "matchkeys": copy.deepcopy(mks), "profiles": copy.deepcopy(profiles)})
        return real[1](mks, profiles)

    def finalize(mks, blocking, profiles):  # type: ignore[no-untyped-def]
        record({"step": "finalize", "matchkeys": copy.deepcopy(mks),
                "blocking": copy.deepcopy(blocking), "profiles": copy.deepcopy(profiles)})
        return real[2](mks, blocking, profiles)

    ac._adaptive_threshold_pure, ac._nudge_weighted_thresholds_pure = ladder, nudge
    ac._finalize_weighted_matchkeys_pure = finalize
    try:
        for path in sorted(FIXTURES.glob("*.json")):
            ds = json.loads(path.read_text())
            origin["id"] = ds["id"]
            df = pl.DataFrame(ds["columns"], schema={c: pl.Utf8 for c in ds["columns"]})
            conf._v0(df)
            conf._committed(df)
    finally:
        ac._adaptive_threshold_pure, ac._nudge_weighted_thresholds_pure = real[0], real[1]
        ac._finalize_weighted_matchkeys_pure = real[2]
        acc.ControllerBudget.for_dataset = saved_budget  # type: ignore[method-assign]
        os.environ.clear()
        os.environ.update(saved_env)
        os.environ["GOLDENMATCH_NATIVE"] = "0"
    return out


def golden_vectors() -> list[dict[str, Any]]:
    rng = random.Random(SEED)
    cases = []
    for step in ("ladder", "nudge", "finalize"):
        for _ in range(N_PER_STEP):
            c = random_case(rng, step)
            cases.append({"origin": "random", "input": case_input(c), "expected": case_expected(c)})
    return cases + fixture_cases()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    os.environ["GOLDENMATCH_NATIVE"] = "0"
    vectors = golden_vectors()
    lines = [json.dumps(v, separators=(",", ":")) for v in vectors]
    text = '{"seed":' + str(SEED) + ',"cases":[\n' + ",\n".join(lines) + "\n]}\n"
    if args.check:
        if not OUT.exists() or OUT.read_text() != text:
            print(f"{OUT} is stale; re-run without --check", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text)
    kinds: dict[str, int] = {}
    for v in vectors:
        k = f"{v['origin'].split(':')[0]}/{v['input']['step']}"
        kinds[k] = kinds.get(k, 0) + 1
    print(f"wrote {len(vectors)} vectors to {OUT}")
    for k, c in sorted(kinds.items()):
        print(f"  {c:4d}  {k}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["case_expected", "case_input", "golden_vectors", "random_case"]
