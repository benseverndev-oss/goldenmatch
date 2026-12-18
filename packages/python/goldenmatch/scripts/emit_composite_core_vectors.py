"""Randomized column profiles, and the composite-matchkey golden vectors they emit.

Migration M5 (``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``)
moved the composite identity matchkeys (``exact_identity``, ``phonetic_identity``,
``exact_identity_name``) into ``autoconfig-core``. This module generates seeded
random profile sets biased toward the decision's edges (the 0.3 null-rate gate,
cardinality ties, the 150-distinct / 0.2-ratio phonetic anchor test, person-name
column NAMES on non-name types and the reverse), and:

- ``tests/test_autoconfig_composite_core_parity.py`` runs every case through the
  pure-Python reference and through the core (via the native wheel) and requires
  the same matchkeys;
- this script writes ``autoconfig-core/golden/composite_vectors.json``: the core's
  JSON input for each case plus what the PURE PYTHON reference decided, which
  ``autoconfig-core/tests/composite_golden.rs`` (Rust) and the TS parity test
  replay.

Usage::

    uv run --no-sync python packages/python/goldenmatch/scripts/emit_composite_core_vectors.py
    uv run --no-sync python packages/python/goldenmatch/scripts/emit_composite_core_vectors.py --check
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[4]
OUT = REPO / "packages/rust/extensions/autoconfig-core/golden/composite_vectors.json"
SEED = 20261218
N_GOLDEN = 200

# Column names: person-name patterns, non-person "name" columns, dates, years
# and noise. `_classify_by_name` must see both pattern hits and misses.
NAMES = [
    "first_name", "last_name", "surname", "given_name", "fname", "lname",
    "full_name", "name", "venue", "company_name", "address_1", "address_2",
    "title", "authors", "dob", "date_of_birth", "birth_date", "year",
    "pub_year", "created_at", "email", "phone", "zip", "city", "member_id",
    "col_a", "col_b",
]
COL_TYPES = [
    "name", "name", "name", "date", "date", "year", "address", "string",
    "email", "phone", "multi_name", "identifier", "description", "geo",
]
NULL_RATES = [0.0, 0.0, 0.05, 0.29, 0.3, 0.31, 0.6]
CARDS = [0.05, 0.1, 0.19, 0.2, 0.21, 0.5, 0.5, 0.72, 0.9, 1.0]
N_UNIQUE = [None, None, 40, 149, 150, 151, 1000]


def sample_frame(n_unique: dict[str, int]) -> Any:
    """A real Arrow sample frame whose columns have these distinct counts: the
    one frame read the decision makes (``n_unique`` of a date column). Arrow,
    not a stub, so the vectors also pin that an Arrow frame is measured (it
    once silently took the cardinality-ratio fallback)."""
    import pyarrow as pa

    rows = max(n_unique.values(), default=0)
    return pa.table({
        name: pa.array([f"v{i % n}" for i in range(rows)], pa.string())
        for name, n in n_unique.items()
    })


def random_case(rng: random.Random) -> dict[str, Any]:
    """A profile set plus the sample frame's distinct counts (or no frame)."""
    from goldenmatch.core.autoconfig import ColumnProfile

    n_cols = rng.randint(0, 7)
    names = rng.sample(NAMES, n_cols)
    # Most cases seed a name and a date column so the composites have
    # something to fire on; the null-rate draw still gates them out often.
    seeded = ["name", rng.choice(["date", "year"])] if rng.random() < 0.7 else []
    profiles = []
    n_unique: dict[str, int] = {}
    for i, name in enumerate(names):
        col_type = seeded[i] if i < len(seeded) else rng.choice(COL_TYPES)
        card = rng.choice(CARDS) if rng.random() < 0.85 else round(rng.random(), 6)
        profiles.append(ColumnProfile(
            name=name,
            dtype="String",
            col_type=col_type,
            confidence=0.9,
            null_rate=rng.choice(NULL_RATES),
            cardinality_ratio=card,
        ))
        nu = rng.choice(N_UNIQUE)
        if nu is not None:
            n_unique[name] = nu
    has_frame = rng.random() < 0.75
    return {"profiles": profiles, "frame": sample_frame(n_unique) if has_frame else None}


def matchkeys_json(mks: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "name": mk.name,
            "type": mk.type,
            "fields": [{"field": f.field, "transforms": list(f.transforms)} for f in mk.fields],
        }
        for mk in mks
    ]


def run_pure(case: dict[str, Any]) -> list[dict[str, Any]]:
    from goldenmatch.core.autoconfig import _build_composite_matchkeys_pure

    return matchkeys_json(_build_composite_matchkeys_pure(case["profiles"], case["frame"]))


def core_input(case: dict[str, Any]) -> dict[str, Any]:
    from goldenmatch.core.autoconfig_composite_core import composite_input

    return composite_input(case["profiles"], case["frame"])


def golden_vectors(n: int = N_GOLDEN) -> list[dict[str, Any]]:
    rng = random.Random(SEED)
    return [
        {"input": core_input(c), "expected": run_pure(c)}
        for c in (random_case(rng) for _ in range(n))
    ]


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
        key = "+".join(m["name"] for m in v["expected"]) or "(none)"
        kinds[key] = kinds.get(key, 0) + 1
    print(f"wrote {len(vectors)} vectors to {OUT}")
    for k, c in sorted(kinds.items(), key=lambda kv: -kv[1]):
        print(f"  {c:4d}  {k}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["sample_frame", "core_input", "golden_vectors", "random_case", "run_pure"]
