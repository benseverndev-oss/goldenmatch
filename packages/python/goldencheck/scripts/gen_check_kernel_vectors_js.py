#!/usr/bin/env python3
"""Emit the Python-reference vectors for the TS check-kernel parity test.

The TS goldencheck port routes five checks (freshness, sequence detection, age
validation, correlation, denial-constraint evidence) to the goldencheck-core
kernels through `goldencheck-wasm`. This script runs the PYTHON reference for
each (native kernels OFF, so it is the pure-pyarrow / pure-Python path the
Python package falls back to) on deterministic inputs and writes inputs +
expected outputs to
`packages/typescript/goldencheck/tests/parity/fixtures/check_kernel_vectors.json`,
which `tests/parity/check-kernels.parity.test.ts` replays through the wasm
kernel and the pure-TS fallback.

Run from the repo root:
    uv run --no-sync python packages/python/goldencheck/scripts/gen_check_kernel_vectors_js.py
    (add --check to fail instead of writing when the committed file is stale)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import sys
from pathlib import Path

os.environ["GOLDENCHECK_NATIVE"] = "0"  # the reference is the non-native path

import polars as pl  # noqa: E402
import pyarrow as pa  # noqa: E402
from goldencheck.baseline._owned_stats import (  # noqa: E402
    chi2_contingency_stat,
    pearson_r,
)
from goldencheck.baseline.correlation import analyze_correlations  # noqa: E402
from goldencheck.core.frame import to_frame  # noqa: E402
from goldencheck.denial.evidence import (  # noqa: E402
    _evidence_python,
    space_to_kernel_args,
)
from goldencheck.denial.predicates import build_predicate_space  # noqa: E402
from goldencheck.engine.reader import read_file  # noqa: E402
from goldencheck.relations.age_validation import _age_mismatch  # noqa: E402

REPO = Path(__file__).resolve().parents[4]
TS_PKG = REPO / "packages" / "typescript" / "goldencheck"
OUT = TS_PKG / "tests" / "parity" / "fixtures" / "check_kernel_vectors.json"
DENIAL_CSV = TS_PKG / "tests" / "fixtures" / "denial_constraints.csv"

EPOCH = dt.datetime(1970, 1, 1)


def _normal(rng: random.Random, mu: float, sigma: float) -> float:
    """Approximately normal, from uniforms and additions only (Irwin-Hall, n=12).

    ``random.gauss`` goes through libm ``log``/``cos``/``sqrt``, which differ in
    the last bit between macOS and glibc, so the vectors it produced were not
    reproducible across platforms. ``rng.random()`` and float addition are.
    """
    return mu + sigma * (sum(rng.random() for _ in range(12)) - 6.0)


def freshness_cases(rng: random.Random) -> list[dict]:
    now_ms = 1_765_000_000_000  # fixed "now" so the vector is deterministic
    cases = [
        [now_ms - 10, now_ms + 10, None, now_ms, now_ms + 86_400_000],
        [None, None],
        [0, -86_400_000, 5],
        [now_ms + 1, now_ms + 1, now_ms - 1],
    ]
    cases.append(
        [None if rng.random() < 0.1 else now_ms + rng.randint(-10**10, 10**9) for _ in range(500)]
    )
    out = []
    for vals in cases:
        col = to_frame(pa.table({"t": pa.array(vals, type=pa.timestamp("ms"))})).column("t")
        non_null = col.drop_nulls()
        if len(non_null) == 0:
            expected = None
        else:
            now = EPOCH + dt.timedelta(milliseconds=now_ms)
            newest = non_null.max()
            expected = {
                "futureCount": non_null.count_gt(now),
                "maxEpoch": (newest - EPOCH) // dt.timedelta(milliseconds=1),
            }
        out.append({"epochMs": vals, "nowMs": now_ms, "expected": expected})
    return out


def sequence_cases(rng: random.Random) -> list[dict]:
    cases = [
        [1, 2, 3, 4, 5],
        [1, 2, 4, 7, 8],
        [3, 1, 2, 5],
        [1, 1, 3],
        [42],
        [10, 11, 13],
        [-5, -3, -1, 0, 4],
        list(range(1, 400)) + list(range(420, 900)),
        [v for v in range(1000) if rng.random() > 0.05],
        [rng.randint(0, 3000) for _ in range(300)],
    ]
    out = []
    for vals in cases:
        col = to_frame(pa.table({"s": pa.array(vals, type=pa.int64())})).column("s")
        non_null = col.drop_nulls()
        total = len(non_null)
        if total < 2:
            out.append({"values": vals, "expected": None})
            continue
        diffs = non_null.diff().drop_nulls()
        col_min = int(non_null.min())
        col_max = int(non_null.max())
        present = set(non_null.unique().to_list())
        if col_max - col_min + 1 > total:
            gaps = [v for v in range(col_min, col_max + 1) if v not in present]
        else:
            gaps = []
        out.append({
            "values": vals,
            "expected": {
                "nDiffs": len(diffs),
                "unitDiffCount": diffs.count_eq(1),
                "positiveDiffCount": diffs.count_gt(0),
                "isSorted": bool(non_null.is_sorted()),
                "min": col_min,
                "max": col_max,
                "presentSize": len(present),
                "gapCount": len(gaps),
                "gapSample": gaps[:10],
            },
        })
    return out


def age_cases(rng: random.Random) -> list[dict]:
    ref = 20_000  # days since epoch
    out = []
    for n in (6, 300):
        actual, dob = [], []
        for i in range(n):
            if n == 6:
                break
            years = rng.uniform(1, 90)
            dob.append(None if rng.random() < 0.05 else int(ref - years * 365.25))
            off = rng.choice([0, 0, 0, 1.5, 3, -4])
            actual.append(None if rng.random() < 0.05 else round(years + off, 1))
        if n == 6:
            # The last three sit on the > 2.0 boundary (expected age 29.9986):
            # off by 2.2014 and 2.0014 (mismatch), 1.9914 (not).
            actual = [30.0, 40.0, None, 25.0, 61.0, 2.0, 32.2, 32.0, 31.99]
            dob = [ref - 10957, ref - 10957, ref - 3000, None, ref - 22280, ref - 730] + [
                ref - 10957
            ] * 3
        count, idx = _age_mismatch(
            pa.array(actual, type=pa.float64()), pa.array(dob, type=pa.date32()), ref
        )
        out.append({
            "actual": actual,
            "dobDays": dob,
            "refEpochDays": ref,
            "expected": {"mismatchCount": count, "sampleIndices": list(idx)},
        })
    return out


def pearson_cases(rng: random.Random) -> list[dict]:
    xs = [_normal(rng, 0, 1) for _ in range(200)]
    pairs = [
        ([1.0, 2.0, 3.0, 4.0], [2.0, 4.0, 6.0, 8.0]),
        ([1.0, 2.0, 3.0, 4.0], [8.0, 6.0, 4.0, 2.0]),
        (xs, [x * 0.7 + _normal(rng, 0, 0.5) for x in xs]),
        (xs, [_normal(rng, 0, 1) for _ in xs]),
    ]
    return [{"x": x, "y": y, "expected": pearson_r(x, y)} for x, y in pairs]


def chi2_cases() -> list[dict]:
    tables = [
        ([10.0, 20.0, 30.0, 40.0], 2, 2),
        ([12.0, 12.0, 12.0, 13.0], 2, 2),
        ([5.0, 9.0, 1.0, 7.0, 3.0, 8.0], 2, 3),
        ([4.0, 0.0, 6.0, 2.0, 9.0, 1.0, 3.0, 3.0, 5.0], 3, 3),
    ]
    return [
        {"values": v, "nrows": r, "ncols": c, "expected": chi2_contingency_stat(v, r, c)}
        for v, r, c in tables
    ]


def correlation_table(rng: random.Random) -> dict:
    n = 120
    a = [_normal(rng, 50, 10) for _ in range(n)]
    rows = {
        "a": a,
        "b": [x * 2 + _normal(rng, 0, 4) for x in a],
        "c": [_normal(rng, 0, 1) for _ in range(n)],
        "d": [-x + _normal(rng, 0, 15) for x in a],
        "region": [rng.choice(["north", "south", "east"]) for _ in range(n)],
    }
    rows["tier"] = [
        {"north": "gold", "south": "silver", "east": "bronze"}[r] if rng.random() < 0.8
        else rng.choice(["gold", "silver", "bronze"])
        for r in rows["region"]
    ]
    rows["flag"] = [rng.choice(["y", "n"]) for _ in range(n)]
    rows["flag2"] = [f if rng.random() < 0.75 else ("n" if f == "y" else "y") for f in rows["flag"]]
    entries = analyze_correlations(pl.DataFrame(rows))
    return {
        "records": [dict(zip(rows, vals)) for vals in zip(*rows.values())],
        "expected": sorted(
            (
                {
                    "col1": e.columns[0],
                    "col2": e.columns[1],
                    "method": e.measure,
                    "value": e.value,
                    "strength": e.strength,
                }
                for e in entries
            ),
            key=lambda d: (d["method"], d["col1"], d["col2"]),
        ),
    }


def denial_case() -> dict:
    space = build_predicate_space(read_file(DENIAL_CSV))
    cols, nulls, pred_spec, _ = space_to_kernel_args(space)
    n = len(cols[0]) if cols else 0
    sample = list(range(min(n, 120)))
    row = _evidence_python(cols, nulls, pred_spec, 1, n, [])
    pair = _evidence_python(cols, nulls, pred_spec, 2, 0, sample)

    def hist(h: dict[int, int]) -> list[list]:
        return [[str(m), c] for m, c in sorted(h.items())]

    return {
        "cols": [list(c) for c in cols],
        "nulls": [[bool(x) for x in c] for c in nulls],
        "predSpec": [list(p) for p in pred_spec],
        "n": n,
        "sampleIdx": sample,
        "rowExpected": hist(row),
        "pairExpected": hist(pair),
    }


def build() -> dict:
    rng = random.Random(20261216)
    return {
        "_comment": "Generated by packages/python/goldencheck/scripts/"
        "gen_check_kernel_vectors_js.py (Python reference, native off). Do not edit.",
        "freshness": freshness_cases(rng),
        "sequence": sequence_cases(rng),
        "age": age_cases(rng),
        "pearson": pearson_cases(rng),
        "chi2": chi2_cases(),
        "correlation": correlation_table(rng),
        "denial": denial_case(),
    }


def main() -> int:
    text = json.dumps(build(), indent=1) + "\n"
    if "--check" in sys.argv:
        if not OUT.exists() or OUT.read_text() != text:
            print(f"{OUT} is stale: rerun without --check", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text)
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
