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
from goldencheck.drift.detector import _compute_correlation  # noqa: E402
from goldencheck.engine.reader import read_file  # noqa: E402
from goldencheck.relations.age_validation import (  # noqa: E402
    _age_mismatch,
    _reference_date,
)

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


def _iso(d: dt.date) -> str:
    """Zero-padded ``YYYY-MM-DD`` from the date's fields (``strftime("%Y")`` does
    not zero-pad years below 1000 on every platform)."""
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"


def age_reference_cases(rng: random.Random) -> list[dict]:
    """``_reference_date`` on string columns (what a CSV gives TS) with a pinned
    ``today``. Each case: ``columns`` in order, the DOB column names, today and the
    expected reference, all in days since the epoch."""
    today = dt.date(2026, 6, 15)
    epoch = dt.date(1970, 1, 1)

    def days(d: dt.date) -> int:
        return (d - epoch).days

    future = _iso(today + dt.timedelta(days=30))
    cases: list[tuple[str, dict[str, list], list[str]]] = [
        ("no other date column: today",
         {"age": ["30", "40"], "dob": ["1990-01-01", "1980-01-01"]}, ["dob"]),
        ("latest on or before today",
         {"visit": ["2024-03-01", "2025-11-30", None, "2023-01-01"],
          "dob": ["1990-01-01", "1980-01-01", "1970-01-01", "1960-01-01"]}, ["dob"]),
        ("future dates ignored",
         {"visit": ["2024-03-01", future, "2025-01-02"], "dob": ["1990-01-01"] * 3}, ["dob"]),
        ("all future: next column decides",
         {"plan": [future, future], "visit": ["2020-05-05", "2021-06-06"],
          "dob": ["1990-01-01", "1991-01-01"]}, ["dob"]),
        ("first qualifying column wins, not the latest overall",
         {"visit": ["2001-01-01", "2002-02-02"], "seen": ["2025-12-31", "2026-01-01"],
          "dob": ["1990-01-01", "1991-01-01"]}, ["dob"]),
        ("all-null and non-date columns skipped",
         {"note": [None, None], "name": ["Ann", "Bo"], "visit": ["2019-09-09", None],
          "dob": ["1990-01-01", "1991-01-01"]}, ["dob"]),
        ("dob columns never the reference",
         {"dob": ["2025-01-01", "2024-01-01"], "birth_date": ["2025-02-02", None],
          "visit": ["2010-10-10", "2011-11-11"]}, ["dob", "birth_date"]),
        ("today itself counts; datetime strings do not parse",
         {"stamp": ["2026-06-14T10:00:00", "2026-06-15T00:00:00"],
          "visit": [_iso(today), "2026-06-01"], "dob": ["1990-01-01", None]}, ["dob"]),
        ("unpadded month and day, junk strings null",
         {"visit": ["2025-3-4", "n/a", "2025-03-03", "20250305"],
          "dob": ["1990-01-01"] * 4}, ["dob"]),
        ("ties and a year below 1000",
         {"visit": ["0999-01-01", "2022-02-02", "2022-02-02"],
          "dob": ["1990-01-01"] * 3}, ["dob"]),
    ]
    # Malformed strings are not dates, so the next column decides.
    for bad in ("2024-001-05", "2024--05", "2024-01-", "2024-01-005", "2024/01/05"):
        cases.append((f"malformed {bad!r} skipped",
                      {"a": [bad], "visit": ["2012-12-12"], "dob": ["1990-01-01"]}, ["dob"]))
    # chrono `%Y` parses these, but a date before 0001-01-01 is not a reference.
    for early in ("-2024-01-05", "0000-06-01"):
        cases.append((f"pre-year-1 {early!r} skipped",
                       {"a": [early], "visit": ["2012-12-12"], "dob": ["1990-01-01"]}, ["dob"]))
    cases.append(("year below 100 is not remapped",
                  {"visit": ["0050-03-01"], "dob": ["1990-01-01"]}, ["dob"]))
    base = dt.date(1900, 1, 1)
    big = []
    for _ in range(400):
        r = rng.random()
        if r < 0.1:
            big.append(None)
        elif r < 0.15:
            big.append("unknown")
        else:
            big.append(_iso(base + dt.timedelta(days=rng.randint(0, 60_000))))
    cases.append(("random: some future, some junk",
                  {"visit": big, "dob": ["1990-01-01"] * len(big)}, ["dob"]))

    out = []
    for name, cols, dob_cols in cases:
        # The Polars seam: what `read_file` hands the scanner, and the chrono
        # `%Y-%m-%d` the goldencheck-core `str_to_date` kernel owns. (The Arrow
        # seam's pyarrow strptime is narrower: no sign or leading whitespace.)
        frame = to_frame(pl.DataFrame({k: v for k, v in cols.items()},
                                      schema={k: pl.Utf8 for k in cols}))
        ref = _reference_date(frame, dob_cols, today)
        out.append({
            "name": name,
            "columns": cols,
            "dobCols": dob_cols,
            "todayEpochDays": days(today),
            "expected": days(ref),
        })
    return out


def drift_cramers_cases(rng: random.Random) -> list[dict]:
    """The drift detector's Cramer's V (``_compute_correlation(..., "cramers_v")``,
    the raw ``_cramers_v_value`` rounded to 6 places): weak values included (a
    strong-to-weak drop is a break), None only when undefined."""
    tables: list[tuple[str, list[str], list[str]]] = []
    n = 200
    a = [rng.choice(["y", "n"]) for _ in range(n)]
    tables.append(("2x2 strong (Yates)", a, [x if rng.random() < 0.9 else ("n" if x == "y" else "y") for x in a]))
    tables.append(("2x2 weak (a value, not None)", a, [rng.choice(["y", "n"]) for _ in range(n)]))
    r = [rng.choice(["north", "south", "east"]) for _ in range(n)]
    m = {"north": "gold", "south": "silver", "east": "bronze"}
    tables.append(("3x3 strong", r, [m[x] if rng.random() < 0.85 else rng.choice(list(m.values())) for x in r]))
    tables.append(("3x3 moderate", r, [m[x] if rng.random() < 0.55 else rng.choice(list(m.values())) for x in r]))
    s = [rng.choice(["a", "b", "c", "d"]) for _ in range(60)]
    tables.append(
        ("4x2 small n", s, ["u" if v in ("a", "b") and rng.random() < 0.9 else "w" for v in s])
    )
    tables.append(("fewer than 30 rows: None", a[:25], a[:25]))
    tables.append(("one column level: None", a, ["k"] * n))
    p = [rng.choice(["p", "q"]) for _ in range(40)]
    tables.append(("2x2 exact (identity)", p, list(p)))
    # A y level equal to the x column's name: the old pivot-built contingency
    # table dropped it (a real V came back None). No rng draws, so the cases
    # above stay byte-identical.
    tables.append(("y level named like column x", p, ["x" if v == "p" else "z" for v in p]))
    out = []
    for name, x, y in tables:
        x = [None if i % 17 == 3 else v for i, v in enumerate(x)]
        df = pl.DataFrame({"x": x, "y": y}, schema={"x": pl.Utf8, "y": pl.Utf8})
        out.append({"name": name, "x": x, "y": y,
                    "expected": _compute_correlation(df, "x", "y", "cramers_v")})
    return out


# Hand-listed (no rng): the two-digit / ``00xx`` year cases the TS DOB parser
# used to remap to 19xx, plus chrono's whitespace / sign / range / validity edges.
_DOB_STRINGS = [
    "1990-01-02", "1990-1-2", "0050-03-04", "50-03-04", "5-03-04", "05-03-04",
    "0099-12-31", "99-12-31", "0000-01-01", "00-01-01", "0-01-01", "0001-01-01",
    "950-03-04", "+1990-01-02", "+0050-03-04", "-050-01-01", "-0001-03-01",
    "+19900-01-02", "19900-01-02", "  1990-01-02", "\t1990-01-02", "\u00a01990-01-02",
    "\u20031990-01-02", "\ufeff1990-01-02", "\u00851990-01-02", "1990- 1- 2",
    "1990 -01-02", "1990-01-02 ", "1990-01-02\n", "1990-01-02T00:00:00",
    "1990-02-30", "1900-02-29", "2000-02-29", "0000-02-29", "-4-02-29",
    "-100-02-29", "-400-02-29", "1990-00-10", "1990-12-00", "1990-001-02",
    "1990-01-002", "1990--01-02", "- 50-01-01", "+ 1990-01-02", "01/01/50",
    "03/04/1950", "", "-", "+262142-12-31", "+262143-01-01", "-262143-01-01",
    "-262144-01-01", "1990-01-0\uff12",
]


def dob_parse_cases() -> list[dict]:
    """Python's DOB/reference-date parse (``age_validation._parse_date32``:
    ``str.to_date("%Y-%m-%d", strict=False)`` on the Polars seam, chrono ``%Y``):
    epoch days, or None when not a date."""
    import pyarrow.compute as pc
    from goldencheck.relations.age_validation import _parse_date32

    frame = to_frame(pl.DataFrame({"dob": _DOB_STRINGS}, schema={"dob": pl.Utf8}))
    days = pc.cast(_parse_date32(frame.column("dob")), pa.int32()).to_pylist()
    return [{"s": s, "expected": d} for s, d in zip(_DOB_STRINGS, days)]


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
        # Appended with their own seeds so the sections above stay byte-identical.
        "ageReference": age_reference_cases(random.Random(3457_1)),
        "driftCramers": drift_cramers_cases(random.Random(3457_2)),
        "dobParse": dob_parse_cases(),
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
