"""Whole-path timing for domain feature extraction, native kernel vs pure Python.

Each run is a FRESH process (``GOLDENMATCH_NATIVE`` is read at import), timing
``extract_features`` end to end: text-column conversion, the kernel or the
per-row Python loop, and attaching the ``__`` columns to the frame. The texts
are the curated + seeded corpus from ``emit_domain_extract_vectors.py`` tiled to
``--rows``. Reports the median of ``--runs`` and checks that every run produced
the same output digest (native == pure). The kernel compiles its patterns on
first use (~12 ms), where Python ``re`` compiles them at import, outside the
timer; ``--warm`` runs a 1-row call first so both arms time steady state.

    .venv/bin/python packages/python/goldenmatch/scripts/bench_domain_extract.py --rows 100000
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
VECTORS = (
    HERE.parents[4]
    / "packages/typescript/goldenmatch/tests/parity/fixtures/domain-extract/domain_extract.json"
)
KINDS = {"electronics": ("product", "electronics"), "software": ("product", "software"),
         "bibliographic": ("bibliographic", None)}

CHILD = r"""
import hashlib, json, sys, time
import polars as pl
from goldenmatch.core.domain import DomainProfile, extract_features
texts = [r["text"] for r in json.load(open(sys.argv[1]))["texts"]]
n = int(sys.argv[2]); name, sub = sys.argv[3], (sys.argv[4] or None)
warm = sys.argv[5] == "1"
col = (texts * (n // len(texts) + 1))[:n]
df = pl.DataFrame({"__row_id__": list(range(n)), "title": col})
prof = DomainProfile(name=name, confidence=0.9, text_columns=["title"], subdomain=sub)
if warm:
    extract_features(df.head(1), prof)
t0 = time.perf_counter()
out, low = extract_features(df, prof)
wall = time.perf_counter() - t0
extra = [c for c in out.columns if c.startswith("__") and c != "__row_id__"]
h = hashlib.sha256()
for c in extra:
    h.update(c.encode()); h.update(json.dumps(out[c].to_list()).encode())
h.update(json.dumps(sorted(low)).encode())
print(json.dumps({"wall": wall, "digest": h.hexdigest()}))
"""


def run(mode: str, rows: int, kind: str, warm: bool) -> dict:
    name, sub = KINDS[kind]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GOLDENMATCH_")}
    env["GOLDENMATCH_NATIVE"] = "1" if mode == "native" else "0"
    env.setdefault("POLARS_SKIP_CPU_CHECK", "1")
    out = subprocess.run(
        [sys.executable, "-c", CHILD, str(VECTORS), str(rows), name, sub or "", "1" if warm else "0"],
        env=env, capture_output=True, text=True,
    )
    if out.returncode != 0:
        raise SystemExit(out.stderr)
    return json.loads(out.stdout.strip().splitlines()[-1])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=100_000)
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--kinds", default="electronics,software,bibliographic")
    ap.add_argument("--warm", action="store_true")
    a = ap.parse_args()
    for kind in a.kinds.split(","):
        res = {m: [run(m, a.rows, kind, a.warm) for _ in range(a.runs)] for m in ("pure", "native")}
        digests = {r["digest"] for rs in res.values() for r in rs}
        med = {m: statistics.median(r["wall"] for r in rs) for m, rs in res.items()}
        print(f"{kind:14s} {'warm' if a.warm else 'cold'} rows={a.rows:>8d} pure={med['pure']:.3f}s native={med['native']:.3f}s "
              f"speedup={med['pure'] / med['native']:.1f}x identical={len(digests) == 1}")


if __name__ == "__main__":
    main()
