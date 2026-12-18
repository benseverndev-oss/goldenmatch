"""Golden vectors for the auto-config column-exclusion decision (``decide_exclusions``).

Migration M6 (``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``)
moved the six GoldenCheck preflight detectors and their overrides into
``autoconfig-core``. This script writes ``autoconfig-core/golden/exclusions_vectors.json``:
the core's JSON input and what the PURE PYTHON reference (``decide_exclusions_pure``)
decided, for two kinds of case:

- **real frames**: every ``decide_exclusions`` call ``auto_configure_df`` makes on
  the eight cross-engine conformance datasets, measured by the real host (the
  `need` call and the decided one);
- **random columns**: seeded inputs aimed at each detector's edges (name
  patterns, cardinality and length gates, sentinel mixes around the 10% line,
  hex / base64 shapes, Python whitespace and trailing-newline quirks, ties in
  the rounded evidence), with the overrides and some unmeasured columns so the
  ``need`` replies are pinned too.

``autoconfig-core/tests/exclusions_golden.rs`` (Rust) and the TS
``autoconfig-exclusions-core.parity.test.ts`` (wasm and pure TS) replay them.

Usage::

    uv run --no-sync python packages/python/goldenmatch/scripts/emit_exclusions_core_vectors.py
    uv run --no-sync python packages/python/goldenmatch/scripts/emit_exclusions_core_vectors.py --check
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import random
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[4]
OUT = REPO / "packages/rust/extensions/autoconfig-core/golden/exclusions_vectors.json"
DATASETS = REPO / "packages/typescript/goldenmatch/tests/parity/fixtures/autoconfig-conformance"
SEED = 20261218
N_RANDOM = 260
# Real-frame samples are cut to this many values in the committed vectors so
# the file stays reviewable (the host sends up to 1,000); the expected decision
# is recomputed on the cut input, so each case is still exact.
REAL_SAMPLE_CAP = 200
HASH_NAMES = {"record_hash", "digest", "checksum", "signature", "dedup_token", "fingerprint", "md5", "sha256", "hashtag"}

NAMES = [
    # audit
    "created_at", "updated_on", "last_seen_ts", "sync_time", "modified", "Deleted",
    "signup_at", "event_timestamp", "visited_on", "CREATED_AT",
    # foreign ids
    "external_id", "legacy_id", "source_id", "etl_batch", "migration_id", "crm_pk",
    "user_uuid", "guid", "PK", "row_guid",
    # lifecycle
    "is_active", "has_email", "status", "state", "enabled_flag", "archived",
    "published_at", "State", "statement",
    # free text
    "notes", "comment", "description", "customer_remarks", "memo_text", "details",
    "free_text", "narrative", "note_1",
    # hash
    "record_hash", "digest", "checksum", "signature", "dedup_token", "fingerprint",
    "md5", "sha256", "hashtag",
    # plain
    "first_name", "email", "phone", "zip", "city", "name", "title", "price",
    # quirks: Python `$` before a final newline, long s, Kelvin sign
    "created_at\n", "notes\n", "\u017ftatus", "\u212aey_pk", "is_\n",
]
DTYPES = ["String", "String", "String", "Int64", "Float64", "Date", "Datetime(time_unit='us', time_zone=None)", "Boolean", "Utf8", "Time"]
SENTINELS = [
    "unknown", "N/A", " none ", "NULL", "tbd", "?", "-", "--", "test", "Not Provided",
    "0000000000", "(555) 555-5555", "555-555-5555", "1234567", "+1 (000) 000-0000",
    "noreply@acme.io", "Fake@x.org", "jo@test.com", "no-reply@", "00000", "99999-9999",
    "12345", "\u3000unknown\u3000", "\x1cn/a\x1f", "\u00a0tbd",
]
NORMAL = [
    "alice", "Bob Smith", "jo@acme.io", "555-123-4567", "02139", "Springfield",
    "active", "inactive", "true", "false", "A", "B", "2021-03-04", "3.5", "名前",
    "x" * 60, "lorem ipsum dolor sit amet " * 3, "", "  ",
]
HEXES = ["0123456789abcdef", "DEADBEEFdeadbeef0011", "a" * 64, "0123456789abcdef\n", "0123456789abcdeg"]
B64 = ["QUJDREVGR0hJSktMTU5PUA==", "abcdefghijklmnop", "a+b/c+d/e+f/g+h/=", "abc=def=ghijklmnop"]


def _pick(rng: random.Random, *opts: Any) -> Any:
    return rng.choice(opts)


def _sample(rng: random.Random) -> list[str]:
    kind = rng.random()
    n = rng.randint(0, 40)
    if kind < 0.35:  # sentinel mix around the 10% line
        rate = _pick(rng, 0.0, 0.05, 0.1, 0.1, 0.25, 0.6, 1.0)
        n = max(n, 10)
        k = round(rate * n)
        vals = [rng.choice(SENTINELS) for _ in range(k)] + [rng.choice(NORMAL) for _ in range(n - k)]
        rng.shuffle(vals)
        return vals
    if kind < 0.55:
        return [rng.choice(HEXES) for _ in range(n)] + [rng.choice(NORMAL) for _ in range(rng.randint(0, 6))]
    if kind < 0.7:
        return [rng.choice(B64) for _ in range(n)] + [rng.choice(HEXES) for _ in range(rng.randint(0, 6))]
    return [rng.choice(NORMAL + SENTINELS) for _ in range(n)]


def _column(rng: random.Random, name: str) -> dict[str, Any]:
    dtype = rng.choice(DTYPES)
    text = dtype in ("String", "Utf8")
    card = _pick(
        rng, 0.0, 0.0625, 0.09, 0.0999, 0.1, 0.4999, 0.5, 0.94, 0.95, 0.9899, 0.99, 1.0,
        0.12345, 0.98765, 1 / 3, round(rng.random(), 6),
    )
    if name in HASH_NAMES and rng.random() < 0.7:
        card = _pick(rng, 0.9899, 0.99, 0.9995, 1.0)
    return {
        "cardinality_ratio": card,
        "null_rate": _pick(rng, 0.0, 0.2, round(rng.random(), 6)),
        "distinct_count": _pick(rng, 0, 1, 2, 5, 10, 11, 500, rng.randint(0, 2000)),
        "dtype": dtype,
        "mean_string_length": (
            _pick(rng, None, 3.0, 50.0, 50.05, 50.25, 51.0, 120.35, round(rng.random() * 100, 6))
            if text else None
        ),
        "sample": _sample(rng),
    }


def random_input(rng: random.Random) -> dict[str, Any]:
    names = list(dict.fromkeys(rng.choice(NAMES) for _ in range(rng.randint(1, 8))))
    sub = lambda p: [c for c in names if rng.random() < p]  # noqa: E731
    skip = sub(0.08)
    inc = sub(0.1)
    exc = sub(0.12)
    full = rng.random() < 0.8  # most cases decide; the rest pin a `need`
    measured = {
        c: _column(rng, c) for c in names
        if c not in skip and c not in inc and c not in exc and (full or rng.random() < 0.5)
    }
    return {
        "columns": names,
        "skip": skip,
        "force_exclude": exc,
        "force_include": inc,
        "measured": measured,
    }


def real_frame_cases() -> list[dict[str, Any]]:
    """Every ``decide_exclusions`` input ``auto_configure_df``'s exclusion block
    builds on the conformance datasets, through the real host."""
    import polars as pl
    from goldenmatch.core import autoconfig_exclusions_core as aec
    from goldenmatch.core.quality_exclusions import detect_autoconfig_exclusions

    seen: list[dict[str, Any]] = []
    real = aec.decide_exclusions

    def _record(inp: dict[str, Any]) -> dict[str, Any]:
        seen.append(copy.deepcopy(inp))
        return aec.decide_exclusions_pure(inp)

    aec.decide_exclusions = _record  # type: ignore[assignment]
    try:
        for f in sorted(DATASETS.glob("*.json")):
            ds = json.loads(f.read_text(encoding="utf-8"))
            df = pl.DataFrame({k: pl.Series(v, dtype=pl.Utf8) for k, v in ds["columns"].items()})
            detect_autoconfig_exclusions(df, skip_columns={"__row_id__", "__source__"})
    finally:
        aec.decide_exclusions = real  # type: ignore[assignment]
    for i in seen:
        for m in i["measured"].values():
            m["sample"] = m["sample"][:REAL_SAMPLE_CAP]
    return [{"source": "real", "input": i} for i in seen]


def build_vectors() -> dict[str, Any]:
    from goldenmatch.core.autoconfig_exclusions_core import decide_exclusions_pure

    rng = random.Random(SEED)
    cases = real_frame_cases()
    cases += [{"source": "random", "input": random_input(rng)} for _ in range(N_RANDOM)]
    for c in cases:
        c["expected"] = decide_exclusions_pure(copy.deepcopy(c["input"]))
    return {"seed": SEED, "cases": cases}


def render(doc: dict[str, Any]) -> str:
    lines = [json.dumps(c, separators=(",", ":"), ensure_ascii=False) for c in doc["cases"]]
    body = ",\n".join(lines)
    return f'{{"seed":{doc["seed"]},"cases":[\n{body}\n]}}\n'


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="fail if the committed file is stale")
    args = ap.parse_args(argv)
    logging.disable(logging.CRITICAL)
    try:
        text = render(build_vectors())
    finally:
        logging.disable(logging.NOTSET)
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
