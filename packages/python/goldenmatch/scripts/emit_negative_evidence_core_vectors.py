"""Randomized configs and frames, and the negative-evidence golden vectors they emit.

Migration M8 (``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``)
moved the negative-evidence gate of ``promote_negative_evidence`` into
``autoconfig-core``. This module generates seeded random cases: a config
(weighted / exact / probabilistic matchkeys, existing negative evidence with
duplicates, set and unset thresholds, blocking keys), a REAL Arrow frame whose
columns hit the decision's edges (cardinality at and around 0.5, unique on
every row, nulls counted as one value, whole numbers, digit strings, floats,
booleans, columns the frame lacks) and column priors around the 0.75 identity
and 0.95 FD-anchor thresholds, with the FD flag on in some cases. Then:

- ``tests/test_autoconfig_negative_evidence_core_parity.py`` runs every case
  through the pure-Python reference and through the core (via the native wheel)
  and requires the same config;
- this script writes ``autoconfig-core/golden/negative_evidence_vectors.json``:
  the core's JSON input for each case, with every frame measurement answered by
  the host functions, plus what the PURE PYTHON reference decided, which
  ``autoconfig-core/tests/negative_evidence_golden.rs`` (Rust) and the TS
  parity test replay.

Usage::

    uv run --no-sync python packages/python/goldenmatch/scripts/emit_negative_evidence_core_vectors.py
    uv run --no-sync python packages/python/goldenmatch/scripts/emit_negative_evidence_core_vectors.py --check
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import random
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[4]
OUT = REPO / "packages/rust/extensions/autoconfig-core/golden/negative_evidence_vectors.json"
SEED = 20261219
N_GOLDEN = 300

# Names hit every _pick_scorer_for_column branch (phone, email, address/addr,
# generic) plus FD-only and missing-from-frame columns.
NAMES = [
    "phone", "cell_phone", "email", "work_email", "home_address", "addr2",
    "id", "row_id", "acct_no", "member_id", "ssn", "first_name", "last_name",
    "zip", "city", "notes", "dob", "score",
]
IDENTITY = [0.0, 0.3, 0.74, 0.749, 0.75, 0.8, 0.9, 1.0]
FD_CONF = [0.0, 0.0, 0.9, 0.949, 0.95, 0.9512, 0.97, 1.0]
# (distinct values, null count) as a share of n_rows; kinds of value
CARD = [0.0, 0.2, 0.45, 0.5, 0.55, 0.9, 1.0, 1.0]
KINDS = ["str", "str", "int", "digits", "digits_ws", "float", "bool", "alnum"]


def _values(rng: random.Random, n: int) -> list[Any]:
    kind = rng.choice(KINDS)
    share = rng.choice(CARD)
    k = max(1, round(n * share))
    nulls = rng.choice([0, 0, 0, 1, 2]) if share < 1.0 else 0
    pool: list[Any]
    if kind == "str":
        pool = [f"v{i}x" for i in range(k)]
    elif kind == "int":
        pool = list(range(1000, 1000 + k))
    elif kind == "digits":
        pool = [str(5000 + i) for i in range(k)]
    elif kind == "digits_ws":
        pool = [f" {700 + i} " for i in range(k)]
    elif kind == "float":
        pool = [i + 0.5 for i in range(k)]
    elif kind == "bool":
        pool = [True, False][: max(1, min(k, 2))]
    else:
        pool = [f"{i}{'ab'[i % 2]}" for i in range(k)]
    vals = [pool[i % len(pool)] for i in range(n)]
    for i in rng.sample(range(n), min(nulls, n)):
        vals[i] = None
    rng.shuffle(vals)
    return vals


def random_case(rng: random.Random) -> dict[str, Any]:
    import pyarrow as pa
    from goldenmatch.config.schemas import (
        BlockingConfig,
        BlockingKeyConfig,
        GoldenMatchConfig,
        MatchkeyConfig,
        MatchkeyField,
        NegativeEvidenceField,
    )
    from goldenmatch.core.complexity_profile import ColumnPrior

    n_rows = rng.choice([6, 20, 20, 20, 40]) if rng.random() < 0.92 else 0
    names = rng.sample(NAMES, rng.randint(1, 8))
    on_frame = [c for c in names if rng.random() < 0.9]
    frame = pa.table({c: _values(rng, n_rows) for c in on_frame}) if on_frame else pa.table(
        {"_": [None] * n_rows}
    )

    priors = {}
    if rng.random() < 0.97:
        for c in names:
            priors[c] = ColumnPrior(identity_score=rng.choice(IDENTITY), corruption_score=0.0)

    def pick(k: int) -> list[str]:
        return rng.sample(names, min(k, len(names)))

    def ne(field: str) -> NegativeEvidenceField:
        return NegativeEvidenceField(field=field, scorer="exact", threshold=0.4, penalty=0.3)

    mks = []
    for i in range(rng.randint(0, 4)):
        kind = rng.choice(["exact", "exact", "weighted", "weighted", "probabilistic"])
        fields = pick(rng.randint(1, 2))
        existing = None
        if kind != "probabilistic" and rng.random() < 0.3:
            f = rng.choice(names)
            existing = [ne(f)] * rng.choice([1, 2]) if rng.random() < 0.85 else []
        if kind == "exact":
            mks.append(MatchkeyConfig(
                name=f"exact_{i}", type="exact",
                fields=[MatchkeyField(field=f) for f in fields],
                threshold=rng.choice([None, None, 0.7]),
                negative_evidence=existing,
            ))
        elif kind == "weighted":
            mks.append(MatchkeyConfig(
                name=f"fuzzy_{i}", type="weighted", threshold=rng.choice([0.8, 0.85]),
                fields=[MatchkeyField(field=f, scorer="jaro_winkler", weight=1.0) for f in fields],
                negative_evidence=existing,
            ))
        else:
            mks.append(MatchkeyConfig(
                name=f"prob_{i}", type="probabilistic",
                fields=[MatchkeyField(field=f, scorer="jaro_winkler") for f in fields],
            ))
    blocking = None
    if rng.random() < 0.6:
        blocking = BlockingConfig(keys=[BlockingKeyConfig(fields=pick(rng.randint(1, 2)))
                                        for _ in range(rng.randint(1, 2))])
    # model_construct: the gate reads only matchkeys and blocking, and a
    # weighted key with no blocking is a shape the gate must still answer.
    config = GoldenMatchConfig.model_construct(matchkeys=mks or None, blocking=blocking)
    fd_on = rng.random() < 0.5
    fd = {c: rng.choice(FD_CONF) for c in names} if fd_on else {}
    return {
        "config": config,
        "frame": frame,
        "priors": priors,
        "fd": fd if fd_on else None,
        "full_frame": rng.random() < 0.8,
    }


@contextlib.contextmanager
def fd_env(case: dict[str, Any]) -> Iterator[None]:
    """Turn the FD flag on for this case and answer ``fd_identity_scores`` with
    the case's map (FD discovery itself is goldencheck's, not this decision's)."""
    from goldenmatch.core import quality

    saved_env = os.environ.get("GOLDENMATCH_FD_NEGATIVE_EVIDENCE")
    saved_fn = quality.fd_identity_scores
    if case["fd"] is not None:
        os.environ["GOLDENMATCH_FD_NEGATIVE_EVIDENCE"] = "1"
        quality.fd_identity_scores = lambda _df: dict(case["fd"]) or None  # type: ignore[assignment]
    else:
        os.environ.pop("GOLDENMATCH_FD_NEGATIVE_EVIDENCE", None)
    try:
        yield
    finally:
        quality.fd_identity_scores = saved_fn  # type: ignore[assignment]
        if saved_env is None:
            os.environ.pop("GOLDENMATCH_FD_NEGATIVE_EVIDENCE", None)
        else:
            os.environ["GOLDENMATCH_FD_NEGATIVE_EVIDENCE"] = saved_env


def config_json(config: Any) -> Any:
    return config.model_dump(mode="json")


def run_promote(case: dict[str, Any], fn: Any) -> Any:
    with fd_env(case):
        return fn(case["config"], case["frame"], case["priors"], full_frame=case["full_frame"])


class _RowKeys(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.seen: list[tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        if "not promoting negative_evidence" in record.msg:
            col, mk = record.args  # type: ignore[misc]
            self.seen.append((mk, col))


def expected(case: dict[str, Any]) -> dict[str, Any]:
    """The core's ``decided`` output, read off the pure-Python reference."""
    from goldenmatch.core import autoconfig_negative_evidence as ane

    h = _RowKeys()
    log = logging.getLogger(ane.__name__)
    level = log.level
    log.addHandler(h)
    log.setLevel(logging.INFO)
    try:
        out = run_promote(case, ane._promote_negative_evidence_pure)
    finally:
        log.removeHandler(h)
        log.setLevel(level)
    if out is case["config"]:
        return {"kind": "decided", "unchanged": True, "matchkeys": []}
    mks = []
    for before, after in zip(case["config"].matchkeys or [], out.matchkeys or []):
        walked = before.type in ("weighted", "exact")
        n_before = len(before.negative_evidence or [])
        add = [
            {"field": n.field, "transforms": list(n.transforms), "scorer": n.scorer,
             "threshold": n.threshold, "penalty": n.penalty}
            for n in (after.negative_evidence or [])[n_before:]
        ]
        mks.append({
            "name": before.name,
            "walked": walked,
            "add": add,
            "threshold": after.threshold,
            "row_keys": [c for m, c in h.seen if m == before.name],
        })
    return {"kind": "decided", "unchanged": False, "matchkeys": mks}


def core_input(case: dict[str, Any]) -> dict[str, Any]:
    """``NeInput`` with every frame measurement answered up front."""
    from goldenmatch.core.autoconfig_negative_evidence import _looks_like_numeric_id
    from goldenmatch.core.autoconfig_negative_evidence_core import _cardinality, ne_input
    from goldenmatch.core.frame import to_frame

    frame = to_frame(case["frame"])
    payload = ne_input(
        case["config"], frame.height, case["priors"], case["fd"] or {},
        full_frame=case["full_frame"],
    )
    for col in case["priors"]:
        payload["cardinality"][col] = _cardinality(frame, frame.height, col)
        payload["numeric_id"][col] = _looks_like_numeric_id(frame, col)
    return payload


def golden_vectors(n: int = N_GOLDEN) -> list[dict[str, Any]]:
    rng = random.Random(SEED)
    return [
        {"input": core_input(c), "expected": expected(c)}
        for c in (random_case(rng) for _ in range(n))
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    os.environ["GOLDENMATCH_NATIVE"] = "0"
    vectors = golden_vectors()
    lines = [json.dumps(v, separators=(",", ":"), allow_nan=False) for v in vectors]
    text = '{"seed":' + str(SEED) + ',"cases":[\n' + ",\n".join(lines) + "\n]}\n"
    if args.check:
        if not OUT.exists() or OUT.read_text() != text:
            print(f"{OUT} is stale; re-run without --check", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text)
    tally: dict[str, int] = {}
    for v in vectors:
        e = v["expected"]
        if e["unchanged"]:
            tally["unchanged"] = tally.get("unchanged", 0) + 1
        for m in e["matchkeys"]:
            for f in m["add"]:
                k = f"add:{f['scorer']}" + (":fd" if f["penalty"] != 0.3 else "")
                tally[k] = tally.get(k, 0) + 1
            if m["row_keys"]:
                tally["row_key"] = tally.get("row_key", 0) + 1
            if m["walked"] and m["add"] == [] and m["threshold"] == 0.5:
                tally["threshold_without_add"] = tally.get("threshold_without_add", 0) + 1
    print(f"wrote {len(vectors)} vectors to {OUT}")
    for k, c in sorted(tally.items(), key=lambda kv: -kv[1]):
        print(f"  {c:4d}  {k}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["config_json", "core_input", "expected", "golden_vectors", "random_case", "run_promote"]
