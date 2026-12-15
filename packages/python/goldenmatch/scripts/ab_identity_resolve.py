"""A/B two versions of ``identity/resolve.py`` on random multi-run histories.

Plays the same random resolve histories (2 to 5 runs over a few records, random
clusters, confidences, bottlenecks, singletons on or off) through the installed
``goldenmatch.identity.resolve`` and through another copy of ``resolve.py`` given
by path, each on a fresh SQLite store, and compares the summaries and the
normalized store state (``goldenmatch.identity._conformance.snapshot``).

Used to prove a refactor of ``apply_batch`` changes no output (B0 of
``docs/superpowers/specs/2026-12-15-identity-transition-core-design.md``). Pass the
same path twice as ``--self`` to check one version against itself, which is how a
difference is shown to be the old code's own nondeterminism.

    git show origin/main:packages/python/goldenmatch/goldenmatch/identity/resolve.py > /tmp/old.py
    uv run --no-sync python packages/python/goldenmatch/scripts/ab_identity_resolve.py /tmp/old.py
    GOLDENMATCH_IDENTITY_BULK=0 uv run --no-sync python ... /tmp/old.py   # per-row path
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import random
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any

from goldenmatch.identity import resolve as installed_resolve
from goldenmatch.identity._conformance import _clusters, _rows_table, snapshot
from goldenmatch.identity.store import IdentityStore


def _load(path: str) -> ModuleType:
    name = "goldenmatch.identity._resolve_ab"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses look their module up here
    spec.loader.exec_module(mod)
    return mod


def _history(seed: int) -> list[tuple[str, list[dict[str, Any]], list[dict[str, Any]], bool]]:
    rng = random.Random(seed)
    pks = [f"p{i}" for i in range(rng.randint(4, 14))]
    runs = []
    for r in range(rng.randint(2, 5)):
        subset = rng.sample(pks, rng.randint(1, len(pks)))
        rng.shuffle(subset)
        clusters, i = [], 0
        while i < len(subset):
            members = list(range(i, min(i + rng.randint(1, 4), len(subset))))
            pairs = [[a, b, round(rng.uniform(0.3, 1.0), 3)]
                     for x, a in enumerate(members) for b in members[x + 1:]]
            c: dict[str, Any] = {"members": members, "pair_scores": pairs,
                                 "confidence": round(rng.uniform(0.3, 1.0), 3)}
            if len(members) >= 2 and rng.random() < 0.7:
                c["bottleneck_pair"] = rng.sample(members, 2)
            clusters.append(c)
            i = members[-1] + 1
        rows = [{"pk": pk, "name": f"N{pk}", "city": rng.choice([None, "A", "B"])}
                for pk in subset]
        runs.append((f"r{r}", rows, clusters, rng.choice([True, False])))
    return runs


def _play(mod: ModuleType, runs: list) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        store = IdentityStore(backend="sqlite", path=str(Path(tmp) / "id.db"))
        try:
            sums = []
            for run, rows, spec, singles in runs:
                cl = _clusters(spec)
                scored = [(a, b, s) for info in cl.values()
                          for (a, b), s in info["pair_scores"].items()]
                sums.append(mod.resolve_clusters(
                    clusters=cl, df=_rows_table(rows, "s"), scored_pairs=scored,
                    matchkey_name="mk", store=store, run_name=run, source_pk_col="pk",
                    emit_singletons=singles, weak_confidence_threshold=0.6,
                ).as_dict())
            return {"summaries": sums, "state": snapshot(store)}
        finally:
            store.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("other", help="path to the resolve.py to compare against")
    ap.add_argument("--n", type=int, default=300, help="number of random histories")
    ap.add_argument("--self", action="store_true",
                    help="compare the given version with itself instead")
    args = ap.parse_args()
    other = _load(args.other)
    left, right = (other, other) if args.self else (other, installed_resolve)
    diffs = [seed for seed in range(args.n)
             if _play(left, _history(seed)) != _play(right, _history(seed))]
    bulk = os.environ.get("GOLDENMATCH_IDENTITY_BULK", "default")
    print(json.dumps({"bulk": bulk, "histories": args.n, "identical": args.n - len(diffs),
                      "differing_seeds": diffs}))
    return 1 if diffs else 0


if __name__ == "__main__":
    raise SystemExit(main())
