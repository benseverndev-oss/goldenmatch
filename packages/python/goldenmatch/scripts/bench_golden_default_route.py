"""Golden-record stage bench for plan step 4 decision D3: the polars fast path vs
``golden_fused`` on the config zero-config produces (``most_complete``, no field
rules, no quality scores, no provenance).

What the default pipeline ran for that config before D3 (frames-out golden
stage, ``pipeline._run_dedupe_pipeline``): ``_polars_native_eligible`` is True, so
the fused kernel was never tried and ``build_golden_records_from_frames`` built
the golden frame through the polars columnar path (``build_golden_records_df``)
when polars is installed, or through the per-cluster ``build_golden_records_batch``
when it is not (a plain ``pip install goldenmatch`` has no polars). With
goldencheck installed and any penalized cell, quality scores take the config off
that gate and golden_fused already ran. The arms reproduce those calls on
identical inputs:

- ``polars``: ``build_golden_records_from_frames(source, frames, rules)`` with
  polars present (the route on ``goldenmatch[polars]`` / ``[all]``).
- ``fused``: ``_multi_df_from_frames`` + ``pipeline._try_fused_golden`` (the
  join is part of the stage, as in the pipeline's non-fast branch). After D3
  this is the polars-free default.
- ``polars_approx``: the ``polars`` arm with the unique-longest confidence check
  replaced by a constant False, which is the pre-D3 approximation (a unique
  longest value scored 0.7). It prices the exactness fix on the same runner.
- ``nopolars``: the same ``build_golden_records_from_frames`` call with
  ``_polars_importable`` forced False, plus the ``_golden_records_to_df``
  rebuild (the polars-free route before D3; after it, the no-kernel fallback).

Each (n, arm, repeat) runs in a FRESH child process. The child generates the
data, collects garbage, resets the kernel's peak-RSS counter (Linux
``/proc/self/clear_refs`` = 5 resets ``VmHWM``), runs the stage once, and
reports wall plus stage peak RSS (``VmHWM`` after the stage) and the RSS it
started from. Off Linux it falls back to a 1 ms psutil sampler. Arms are
interleaved, rotating the order each repeat; the parent prints medians.

Each child also writes a digest of the chosen VALUES (confidence excluded) and
the confidence column, so the parent can confirm the arms agree on values and
count the clusters whose confidence differs (the known 0.7-vs-1.0 divergence).

Usage:
  python bench_golden_default_route.py --rows 1000000,5000000 --runs 3 \\
      --arms polars,fused --output golden_default_route.json
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("POLARS_SKIP_CPU_CHECK", "1")

USER_COLS = [
    "given_name", "surname", "street", "suburb",
    "postcode", "state", "email", "phone",
]


def _gen(n: int, seed: int):
    """``n`` source rows. About 60% of rows sit in multi-member clusters of size
    2 to 6, the rest are singletons (as after a real clustering). Members of one
    cluster are variants of one base record: some values gain a suffix (so
    most_complete has a longest value to find), some are nulled, some are
    identical (so the all-agree confidence path runs too)."""
    import numpy as np
    import pyarrow as pa

    rng = np.random.default_rng(seed)
    pools = {
        "given_name": ["john", "jane", "mary", "mike", "sara", "dave", "lisa",
                       "paul", "anna", "mark", "emma", "luke", "olivia", "noah"],
        "surname": ["smith", "brown", "taylor", "wilson", "clark", "young",
                    "harris", "nguyen", "obrien", "zimmerman", "underwood",
                    "fitzgerald", "vasquez", "delacroix", "kowalski", "petrov"],
        "street": ["main st", "oak ave", "elm rd", "pine ln", "cedar blvd",
                   "maple ct", "birch way", "aspen dr"],
        "suburb": ["riverside", "hilltop", "lakeview", "brookfield", "fairview",
                   "meadowbrook", "glenwood"],
        "state": ["nsw", "vic", "qld", "wa", "sa", "tas"],
    }
    suffixes = np.array(["", "", "", "s", "e", " jr", "x"])

    # Cluster sizes: fill 60% of rows with clusters of 2..6, rest singletons.
    sizes = []
    covered = 0
    target = int(n * 0.6)
    while covered < target:
        s = int(rng.integers(2, 7))
        sizes.append(s)
        covered += s
    n_single = max(n - covered, 0)
    sizes = np.array(sizes + [1] * n_single, dtype=np.int64)
    total = int(sizes.sum())
    n_clusters = len(sizes)
    cluster_of_row = np.repeat(np.arange(n_clusters, dtype=np.int64), sizes)
    # Shuffle which row ids land in which cluster (real clusters are not
    # contiguous in row-id space).
    row_ids = rng.permutation(total).astype(np.int64)

    cols = {}
    for col in USER_COLS:
        if col in pools:
            base = np.array(pools[col])[rng.integers(0, len(pools[col]), n_clusters)]
        elif col == "postcode":
            base = rng.integers(2000, 3000, n_clusters).astype(str)
        elif col == "email":
            base = np.char.add(
                np.char.add("user", rng.integers(0, 10_000_000, n_clusters).astype(str)),
                "@example.com",
            )
        else:  # phone
            base = rng.integers(2_000_000_000, 9_999_999_999, n_clusters).astype(str)
        vals = base[cluster_of_row]
        suf = suffixes[rng.integers(0, len(suffixes), total)]
        vals = np.char.add(vals.astype(str), suf)
        out = vals.astype(object)
        out[rng.random(total) < 0.1] = None
        cols[col] = pa.array(out.tolist(), type=pa.large_string())

    # Source rows in row-id order (the pipeline's collected frame order).
    order = np.argsort(row_ids)
    source = pa.table(
        {"__row_id__": pa.array(row_ids[order])}
        | {c: cols[c].take(pa.array(order)) for c in USER_COLS}
    )
    assignments = pa.table({
        "cluster_id": pa.array(cluster_of_row),
        "member_id": pa.array(row_ids),
    })
    metadata = pa.table({
        "cluster_id": pa.array(np.arange(n_clusters, dtype=np.int64)),
        "size": pa.array(sizes),
        "oversized": pa.array(np.zeros(n_clusters, dtype=bool)),
    })
    return source, assignments, metadata


class _Sampler:
    """Fallback peak sampler (non-Linux)."""

    def __init__(self) -> None:
        import psutil

        self._p = psutil.Process()
        self.peak = self._p.memory_info().rss
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.peak = max(self.peak, self._p.memory_info().rss)
            time.sleep(0.001)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join()
        self.peak = max(self.peak, self._p.memory_info().rss)


def _reset_hwm() -> bool:
    try:
        with open("/proc/self/clear_refs", "w") as fh:
            fh.write("5")
        return True
    except OSError:
        return False


def _status_kb(field: str) -> int | None:
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith(field + ":"):
                    return int(line.split()[1])
    except OSError:
        return None
    return None


def _digest(tbl) -> tuple[str, list[float]]:
    """(sha of values sorted by cluster, confidences sorted by cluster)."""
    import pyarrow as pa
    import pyarrow.compute as pc

    if not isinstance(tbl, pa.Table):
        tbl = tbl.to_arrow()
    tbl = tbl.sort_by("__cluster_id__")
    h = hashlib.sha256()
    for c in USER_COLS:
        vals = pc.cast(tbl.column(c), pa.large_string()).to_pylist()
        h.update(json.dumps(vals).encode())
    conf = tbl.column("__golden_confidence__").to_pylist()
    return h.hexdigest(), conf


def _child(arm: str, n: int, seed: int, conf_path: str | None) -> dict:
    from goldenmatch.config.schemas import GoldenRulesConfig
    from goldenmatch.core import golden as golden_mod
    from goldenmatch.core.cluster import ClusterFrames

    source, assignments, metadata = _gen(n, seed)
    frames = ClusterFrames(assignments=assignments, metadata=metadata)
    rules = GoldenRulesConfig(default_strategy="most_complete")
    assert golden_mod._polars_native_eligible(rules, None)

    if arm == "nopolars":
        golden_mod._polars_importable = lambda: False  # type: ignore[assignment]
    if arm == "polars_approx":
        import polars as pl

        golden_mod._unique_longest_expr = lambda _len_alias: pl.lit(False)  # type: ignore[assignment]
    if arm == "fused":
        from goldenmatch.core.golden_fused import _native_golden_symbol

        if _native_golden_symbol() is None:
            raise SystemExit("golden_fused kernel absent: build the native wheel")
    # Import everything the stage touches before measuring.
    from goldenmatch.core import pipeline as pipeline_mod  # noqa: F401

    gc.collect()
    linux = _reset_hwm()
    rss_before_kb = _status_kb("VmRSS")
    if rss_before_kb is None:
        import psutil

        rss_before_kb = psutil.Process().memory_info().rss // 1024
    sampler = None if linux else _Sampler()
    if sampler:
        sampler.__enter__()
    t0 = time.perf_counter()
    if arm == "fused":
        multi = golden_mod._multi_df_from_frames(source, frames)
        out = pipeline_mod._try_fused_golden(
            multi, rules, quality_scores=None, cluster_pair_scores=None,
            provenance=False, wants_full_provenance=False,
        )
        if out is None:
            raise SystemExit("fused declined the default config")
    else:
        golden_df, records = golden_mod.build_golden_records_from_frames(
            source, frames, rules,
        )
        if arm in ("polars", "polars_approx"):
            assert records == [] and golden_df is not None, "polars path did not run"
            out = golden_df
        else:
            assert golden_df is None and records, "batch path did not run"
            out = pipeline_mod._golden_records_to_df(records)
    wall = time.perf_counter() - t0
    if sampler:
        sampler.__exit__(None, None, None)
        peak_mb = sampler.peak / 1024 / 1024
    else:
        peak_mb = (_status_kb("VmHWM") or 0) / 1024
    before_mb = rss_before_kb / 1024

    digest, conf = _digest(out)
    if conf_path:
        Path(conf_path).write_text(json.dumps(conf))
    return {
        "arm": arm, "n": n, "golden_rows": len(conf),
        "wall_s": round(wall, 3),
        "peak_rss_mb": round(peak_mb, 1),
        "rss_before_mb": round(before_mb, 1),
        "stage_rss_delta_mb": round(peak_mb - before_mb, 1),
        "values_digest": digest,
        "peak_method": "VmHWM" if linux else "psutil-1ms",
    }


def _run_child(arm: str, n: int, seed: int, conf_path: str | None) -> dict:
    cmd = [sys.executable, __file__, "--child", arm, "--rows", str(n), "--seed", str(seed)]
    if conf_path:
        cmd += ["--conf-out", conf_path]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        sys.stderr.write(res.stdout + res.stderr)
        raise SystemExit(f"child {arm} n={n} failed ({res.returncode})")
    return json.loads(res.stdout.strip().splitlines()[-1])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", default="1000000,5000000")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--arms", default="polars,fused")
    ap.add_argument("--seed", type=int, default=17)
    ap.add_argument("--output", default="golden_default_route.json")
    ap.add_argument("--child", default=None)
    ap.add_argument("--conf-out", default=None)
    args = ap.parse_args()

    if args.child:
        print(json.dumps(_child(args.child, int(args.rows), args.seed, args.conf_out)))
        return

    arms = args.arms.split(",")
    sizes = [int(x) for x in args.rows.split(",")]
    tmp = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "golden_d3_conf"
    tmp.mkdir(parents=True, exist_ok=True)
    runs: list[dict] = []
    for n in sizes:
        for rep in range(args.runs):
            rot = arms[rep % len(arms):] + arms[: rep % len(arms)]
            for arm in rot:
                conf_path = str(tmp / f"{arm}_{n}.json") if rep == 0 else None
                r = _run_child(arm, n, args.seed, conf_path)
                r["rep"] = rep
                runs.append(r)
                print(json.dumps(r), flush=True)

    summary = []
    for n in sizes:
        row = {"n": n}
        digests: dict[str, set[str]] = {}
        for arm in arms:
            rs = [r for r in runs if r["n"] == n and r["arm"] == arm]
            row[arm] = {
                "wall_s_median": round(statistics.median(r["wall_s"] for r in rs), 3),
                "wall_s_all": [r["wall_s"] for r in rs],
                "peak_rss_mb_median": round(statistics.median(r["peak_rss_mb"] for r in rs), 1),
                "stage_rss_delta_mb_median": round(
                    statistics.median(r["stage_rss_delta_mb"] for r in rs), 1
                ),
                "golden_rows": rs[0]["golden_rows"],
            }
            digests[arm] = {r["values_digest"] for r in rs}
        row["values_deterministic_per_arm"] = all(len(d) == 1 for d in digests.values())
        row["values_identical_vs_" + arms[0]] = {
            a: digests[a] == digests[arms[0]] for a in arms[1:]
        }
        confs = {a: json.loads((tmp / f"{a}_{n}.json").read_text()) for a in arms}
        base = confs[arms[0]]
        row["confidence_rows_differing_vs_" + arms[0]] = {
            a: sum(1 for x, y in zip(base, confs[a]) if abs(x - y) > 1e-9)
            for a in arms[1:]
        }
        summary.append(row)

    out = {"arms": arms, "runs_per_arm": args.runs, "summary": summary, "runs": runs}
    Path(args.output).write_text(json.dumps(out, indent=2))

    lines = ["| rows | arm | wall s (median) | stage peak RSS MB | stage RSS delta MB |",
             "|---|---|---|---|---|"]
    for row in summary:
        for arm in arms:
            a = row[arm]
            lines.append(
                f"| {row['n']:,} | {arm} | {a['wall_s_median']} | "
                f"{a['peak_rss_mb_median']} | {a['stage_rss_delta_mb_median']} |"
            )
    lines.append("")
    for row in summary:
        lines.append(
            f"- {row['n']:,}: values identical vs {arms[0]}: "
            f"{row['values_identical_vs_' + arms[0]]}; confidence rows differing: "
            f"{row['confidence_rows_differing_vs_' + arms[0]]}"
        )
    md = "\n".join(lines)
    print(md)
    Path(args.output).with_suffix(".md").write_text(md + "\n")


if __name__ == "__main__":
    main()
