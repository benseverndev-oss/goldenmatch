"""Whole-path cost of survivorship-core's ``decide`` on the two Python routes
that call it, so a kernel change can be priced before and after.

- ``merge_field``: the per-cluster path (``core.golden.merge_field`` ->
  ``survivorship_decide``), 20k clusters of 2 to 6 members x four field rules
  (most_complete, majority_vote, first_non_null, quality-weighted
  majority_vote). The workload behind #3451's "+6.5%".
- ``fused``: the golden stage through ``golden_fused`` (``_multi_df_from_frames``
  + ``pipeline._try_fused_golden``, the join included) on
  ``bench_golden_default_route``'s generator, with field rules that reach the
  vote tallies (majority_vote, first_non_null, longest_value) besides the
  default most_complete.

Arms are native builds: ``--arm label=/path/to/_native.abi3.so`` loads that
file as ``goldenmatch._native`` in the child (``--arm label=py`` runs the
pure-Python strategies, ``GOLDENMATCH_NATIVE=0``), so two builds of the same
kernel interleave in one run. Each (workload, size, arm, repeat) is a FRESH
process; arms rotate order each repeat; the parent prints medians and checks
every arm produced the same digest.

  uv run --no-sync python packages/python/goldenmatch/scripts/bench_survivorship_decide.py \\
      --arm before=/tmp/before.so --arm after=packages/python/goldenmatch/goldenmatch/_native.abi3.so \\
      --fused-rows 100000,300000 --runs 7
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

os.environ.setdefault("POLARS_SKIP_CPU_CHECK", "1")
HERE = Path(__file__).resolve().parent


def _load_native(spec: str) -> None:
    if spec == "py":
        os.environ["GOLDENMATCH_NATIVE"] = "0"
        return
    loader_spec = importlib.util.spec_from_file_location("goldenmatch._native", spec)
    mod = importlib.util.module_from_spec(loader_spec)
    loader_spec.loader.exec_module(mod)
    sys.modules["goldenmatch._native"] = mod
    os.environ["GOLDENMATCH_NATIVE"] = "1"


def _merge_field_child(seed: int) -> dict:
    import random

    from goldenmatch.config.schemas import GoldenFieldRule
    from goldenmatch.core.golden import merge_field

    rng = random.Random(seed)
    first = ["ann", "bob", "carla", "dmitri", "eve", "fatima", "gus", "hiro"]
    city = ["springfield", "shelbyville", "ogdenville", "north haverbrook"]
    rules = [
        GoldenFieldRule(strategy="most_complete"),
        GoldenFieldRule(strategy="majority_vote"),
        GoldenFieldRule(strategy="first_non_null"),
        GoldenFieldRule(strategy="majority_vote"),
    ]
    clusters = []
    for c in range(20_000):
        size = rng.randint(2, 6)
        name = rng.choice(first)

        def gap(v):
            return None if rng.random() < 0.15 else v

        cols = [
            [gap(name + rng.choice(["", "", "s", " jr"])) for _ in range(size)],
            [gap(rng.choice(city) if rng.random() < 0.3 else city[c % 4]) for _ in range(size)],
            [gap(f"{name}{rng.choice(['', '', '1'])}@ex.com") for _ in range(size)],
            [gap(str(10000 + c % 50 + (rng.random() < 0.3))) for _ in range(size)],
        ]
        weights = [0.5 + rng.random() / 2 for _ in range(size)]
        clusters.append((cols, weights))

    def run():
        out = []
        for cols, weights in clusters:
            for k, (vals, rule) in enumerate(zip(cols, rules)):
                out.append(merge_field(vals, rule, quality_weights=weights if k == 3 else None))
        return out

    run()  # warm-up
    t0 = time.perf_counter()
    out = run()
    wall = time.perf_counter() - t0
    digest = hashlib.sha256(repr([(v, round(c, 12), i) for v, c, i in out]).encode()).hexdigest()[:16]
    return {"wall_s": wall, "digest": digest}


def _fused_child(n: int, seed: int) -> dict:
    sys.path.insert(0, str(HERE))
    from bench_golden_default_route import _gen
    from goldenmatch.config.schemas import GoldenFieldRule, GoldenRulesConfig
    from goldenmatch.core import golden as golden_mod
    from goldenmatch.core import pipeline as pipeline_mod
    from goldenmatch.core.cluster import ClusterFrames
    from goldenmatch.core.golden_fused import _native_golden_symbol

    if _native_golden_symbol() is None:
        raise SystemExit("golden_fused kernel absent")
    source, assignments, metadata = _gen(n, seed)
    frames = ClusterFrames(assignments=assignments, metadata=metadata)
    rules = GoldenRulesConfig(
        default_strategy="most_complete",
        field_rules={
            "suburb": GoldenFieldRule(strategy="majority_vote"),
            "state": GoldenFieldRule(strategy="majority_vote"),
            "email": GoldenFieldRule(strategy="first_non_null"),
            "street": GoldenFieldRule(strategy="longest_value"),
        },
    )
    import gc

    gc.collect()
    t0 = time.perf_counter()
    multi = golden_mod._multi_df_from_frames(source, frames)
    out = pipeline_mod._try_fused_golden(
        multi, rules, quality_scores=None, cluster_pair_scores=None,
        provenance=False, wants_full_provenance=False,
    )
    wall = time.perf_counter() - t0
    if out is None:
        raise SystemExit("fused declined the config")
    tbl = out[0] if isinstance(out, tuple) else out
    digest = hashlib.sha256(repr(tbl.to_dict(as_series=False) if hasattr(tbl, "to_dict") else tbl).encode()).hexdigest()[:16]
    return {"wall_s": wall, "digest": digest}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--arm", action="append", default=[])
    ap.add_argument("--runs", type=int, default=7)
    ap.add_argument("--fused-rows", default="100000,300000")
    ap.add_argument("--workloads", default="merge_field,fused")
    ap.add_argument("--seed", type=int, default=17)
    ap.add_argument("--child", nargs=3, metavar=("NATIVE", "WORKLOAD", "ROWS"))
    args = ap.parse_args()

    if args.child:
        native, workload, rows = args.child
        _load_native(native)
        res = _merge_field_child(args.seed) if workload == "merge_field" else _fused_child(int(rows), args.seed)
        print(json.dumps(res))
        return

    arms = [a.split("=", 1) for a in args.arm] or [["py", "py"]]
    plan = []
    for w in args.workloads.split(","):
        if w == "merge_field":
            plan.append((w, 0))
        else:
            plan += [(w, int(n)) for n in args.fused_rows.split(",") if n]
    for workload, rows in plan:
        walls = {label: [] for label, _ in arms}
        digests = set()
        for r in range(args.runs):
            order = arms[r % len(arms):] + arms[: r % len(arms)]
            for label, spec in order:
                cmd = [sys.executable, __file__, "--seed", str(args.seed),
                       "--child", str(Path(spec).resolve()) if spec != "py" else "py", workload, str(rows)]
                res = subprocess.run(cmd, capture_output=True, text=True, check=False)
                if res.returncode != 0:
                    sys.stderr.write(res.stdout + res.stderr)
                    raise SystemExit(f"child {label} {workload} failed")
                out = json.loads(res.stdout.strip().splitlines()[-1])
                walls[label].append(out["wall_s"])
                digests.add(out["digest"])
        what = "merge_field 20k clusters x 4 rules" if workload == "merge_field" else f"golden_fused {rows} rows"
        print(f"{what}, {args.runs} fresh processes per arm, digests {sorted(digests)}")
        for label, _ in arms:
            print(f"  {label:8} median {statistics.median(walls[label]) * 1000:.1f} ms")


if __name__ == "__main__":
    main()
