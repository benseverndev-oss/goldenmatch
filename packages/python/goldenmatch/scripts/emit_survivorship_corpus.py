"""Emit the survivorship conformance corpus from Python ``merge_field``.

Step 4 of ``docs/superpowers/specs/2026-12-16-rust-source-of-truth-remaining-work-design.md``.
Survivorship semantics live in five places (``merge_field``, the polars paths,
``golden_fused``, ``survivorship-core``, TS ``golden.ts``). This corpus is the one
yardstick they are all held to: each case is one field of one cluster (member
values, sources, dates, quality weights, pair scores, a strategy) and the answer
``merge_field`` gives for it (value, confidence, winning member index).

The cases are drawn from a seeded generator built to hit the tie-breaks, where the
implementations differ: equal lengths, equal vote counts, equal dates, equal
quality weights, empty strings, non-ASCII lengths, missing priorities.

Usage::

    uv run --no-sync python packages/python/goldenmatch/scripts/emit_survivorship_corpus.py
    uv run --no-sync python packages/python/goldenmatch/scripts/emit_survivorship_corpus.py --check

``--check`` exits non-zero when the committed copies differ from a fresh emit, so a
change to ``merge_field`` cannot leave the yardstick behind.

The reference is the pure-Python strategies: ``merge_field`` itself routes to
survivorship-core when the native kernel is present, so ``main`` pins
``GOLDENMATCH_NATIVE=0``. Otherwise the corpus would be emitted by the code it
is meant to check.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[4]
OUTPUTS = [
    REPO / "packages/rust/extensions/survivorship-core/tests/fixtures/survivorship_corpus.json",
    REPO / "packages/typescript/goldenmatch/tests/parity/fixtures/survivorship/survivorship_corpus.json",
]

STRATEGIES = [
    "most_complete", "majority_vote", "source_priority", "most_recent",
    "first_non_null", "longest_value", "unanimous_or_null", "confidence_majority",
]
# Short vocabulary on purpose: repeats make votes tie, equal lengths make length
# ties ("Ann"/"Bob"/"Ana"), "" is a present-but-empty value, and "Zoë" is 3
# characters but 4 bytes.
VOCAB = ["Ann", "Anna", "Ana", "Bob", "Robert", "", "Zoë", "Anne", "Bobby"]
SOURCES = ["crm", "erp", "web"]
DATES = ["2024-01-01", "2024-06-30", "2025-02-14", "2025-02-14"]
WEIGHTS = [0.5, 0.8, 1.0, 1.0, 1.2]


def _case(rng: random.Random, case_id: int, strategy: str) -> dict[str, Any]:
    n = rng.randint(2, 6)
    pool = rng.sample(VOCAB, rng.randint(1, 4))
    values: list[str | None] = [
        None if rng.random() < 0.2 else rng.choice(pool) for _ in range(n)
    ]
    case: dict[str, Any] = {
        "id": case_id,
        "strategy": strategy,
        "values": values,
        "sources": [rng.choice(SOURCES) for _ in range(n)],
    }
    if strategy == "source_priority":
        case["source_priority"] = rng.sample(SOURCES, rng.randint(1, 3))
    if strategy == "most_recent":
        case["dates"] = [None if rng.random() < 0.2 else rng.choice(DATES) for _ in range(n)]
    if rng.random() < 0.4:
        case["quality_weights"] = [rng.choice(WEIGHTS) for _ in range(n)]
    if strategy == "confidence_majority" and rng.random() < 0.7:
        edges = [(a, b) for a in range(n) for b in range(a + 1, n)]
        case["pair_scores"] = [
            [a, b, rng.choice([0.55, 0.7, 0.91, 0.91])]
            for a, b in rng.sample(edges, rng.randint(1, len(edges)))
        ]
    return case


def expected(case: dict[str, Any]) -> dict[str, Any]:
    """What ``merge_field`` returns for ``case``, as the batch path would call it.

    Sources reach it only for ``source_priority`` and dates only for
    ``most_recent``, mirroring ``build_golden_records_batch``.
    """
    from goldenmatch.config.schemas import GoldenFieldRule
    from goldenmatch.core.golden import merge_field

    strategy = case["strategy"]
    extra: dict[str, Any] = {}
    if "source_priority" in case:
        extra["source_priority"] = list(case["source_priority"])
    if strategy == "most_recent":
        extra["date_column"] = "d"
    rule = GoldenFieldRule(strategy=strategy, **extra)
    dates = None
    if "dates" in case:
        dates = [None if d is None else dt.date.fromisoformat(d) for d in case["dates"]]
    pair_scores = None
    if "pair_scores" in case:
        pair_scores = {(a, b): s for a, b, s in case["pair_scores"]}
    value, confidence, index = merge_field(
        case["values"], rule,
        sources=case["sources"] if strategy == "source_priority" else None,
        dates=dates,
        quality_weights=case.get("quality_weights"),
        pair_scores=pair_scores,
    )
    return {"value": value, "confidence": confidence, "source_index": index}


def build(n_per_strategy: int = 60, seed: int = 20261216) -> dict[str, Any]:
    rng = random.Random(seed)
    cases = []
    for strategy in STRATEGIES:
        for _ in range(n_per_strategy):
            case = _case(rng, len(cases), strategy)
            case["expected"] = expected(case)
            cases.append(case)
    return {
        "_comment": (
            "Generated by packages/python/goldenmatch/scripts/emit_survivorship_corpus.py "
            "from goldenmatch.core.golden.merge_field (the reference). Do not edit by hand."
        ),
        "seed": seed,
        "cases": cases,
    }


def render(corpus: dict[str, Any]) -> str:
    return json.dumps(corpus, indent=1, ensure_ascii=False) + "\n"


def main() -> int:
    os.environ["GOLDENMATCH_NATIVE"] = "0"
    ap = argparse.ArgumentParser(description="Emit the survivorship conformance corpus.")
    ap.add_argument("--check", action="store_true", help="fail if the committed copies are stale")
    args = ap.parse_args()
    text = render(build())
    stale = [p for p in OUTPUTS if not p.exists() or p.read_text(encoding="utf-8") != text]
    if args.check:
        for p in stale:
            print(f"stale: {p.relative_to(REPO)} (re-run without --check)", file=sys.stderr)
        return 1 if stale else 0
    for p in OUTPUTS:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        print(f"wrote {p.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
