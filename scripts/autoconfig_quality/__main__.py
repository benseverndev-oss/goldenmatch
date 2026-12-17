"""Auto-config quality harness CLI.

    python -m scripts.autoconfig_quality report   # diff vs baseline (iterate loop)
    python -m scripts.autoconfig_quality gate     # exit nonzero on regression (CI)
    python -m scripts.autoconfig_quality bless     # accept current as the baseline
    python -m scripts.autoconfig_quality compare --base a.json --head b.json

Flags: --fast-only (skip the F1 tier), --datasets a,b (filter), --row-cap N
(F1 tractability), --native {0,1,auto} (run pure-Python / native / default),
--tolerance F (real-dataset F1 floor band, default 0.01), --corpus {gate,design}
(the gate registry, or the frozen design corpus from corpus.py), --out PATH (also
write the scorecard JSON).

``compare`` diffs two saved scorecards (base vs head of one change) and prints the
F1 / precision / recall table per dataset and strategy. It is what the
dispatch-only ``autoconfig-quality-dispatch`` workflow runs (design doc
2026-12-16-autoconfig-decision-ownership-design.md, M0).
"""
from __future__ import annotations

import argparse
import gc
import os
import sys
from pathlib import Path

# Polars CPU probe can hang on Windows; set before anything imports polars.
os.environ.setdefault("POLARS_SKIP_CPU_CHECK", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
# #2532: this scorecard pins auto-config output, so the search must not stop on
# the clock -- otherwise which config gets committed (and therefore the blessed
# number) depends on runner speed and load, and the gate can go red with no code
# change or green while masking a real one. Iteration caps become the only
# stopping rule; the run takes as long as it takes.
os.environ.setdefault("GOLDENMATCH_AUTOCONFIG_DETERMINISTIC", "1")

_BASELINE = Path(__file__).resolve().parent / "baselines" / "scorecard.json"


def select_datasets(corpus: str, dataset_names: set[str] | None) -> list:
    """The datasets one run iterates.

    ``gate``: the quality-gate REGISTRY (anchors + the gate's real datasets).
    ``design``: the frozen design corpus (``corpus.ci_datasets("design")``), each
    resolved through the same loader the link-cut sweep uses; a name that is also in
    REGISTRY keeps its REGISTRY entry (so historical_50k stays ``full_scan``). In
    design mode an unknown ``--datasets`` name raises, so a typo cannot silently
    shrink a dispatch run."""
    from scripts.autoconfig_quality.datasets import REGISTRY, Dataset

    if corpus == "gate":
        return [d for d in REGISTRY if not dataset_names or d.name in dataset_names]
    from scripts.autoconfig_quality.corpus import ci_datasets
    from scripts.autoconfig_quality.rule_sweep import resolve_loader

    names = ci_datasets(corpus)
    if dataset_names:
        unknown = sorted(dataset_names - set(names))
        if unknown:
            raise SystemExit(f"not in the {corpus} corpus: {', '.join(unknown)}")
        names = [n for n in names if n in dataset_names]
    by_name = {d.name: d for d in REGISTRY}
    return [by_name.get(n) or Dataset(n, "real", resolve_loader(n)) for n in names]


def run(
    dataset_names: set[str] | None, fast_only: bool, row_cap: int | None,
    corpus: str = "gate",
):
    """Run the corpus -> (results, skipped). Heavy imports are deferred so
    --native can set GOLDENMATCH_NATIVE before goldenmatch loads."""
    from scripts.autoconfig_quality.datasets import effective_row_cap
    from scripts.autoconfig_quality.f1 import evaluate_f1
    from scripts.autoconfig_quality.signals import extract_signals

    results: dict[str, dict] = {}
    skipped: dict[str, str] = {}
    for d in select_datasets(corpus, dataset_names):
        try:
            loaded = d.loader()
        except Exception as e:  # loader failure -> skip with reason, never crash
            skipped[d.name] = f"loader_error: {e}"
            continue
        if loaded is None:
            skipped[d.name] = "absent"
            continue
        df, gt = loaded
        rec: dict = {"kind": d.kind}
        try:
            rec["signals"] = extract_signals(df)
        except Exception as e:
            rec["signals"] = {"error": str(e)}  # anchor->FAIL, real->neutral (per diff)
        if not fast_only and gt:
            cap = effective_row_cap(d, row_cap)
            try:
                rec["f1"] = evaluate_f1(df, gt, row_cap=cap)
            except Exception as e:
                rec["error"] = str(e)  # real F1 error -> neutral (per diff)
            gc.collect()  # free the default dedupe before the second (FS) dedupe
            try:  # second strategy: forced Fellegi-Sunter (the routing-lever evidence)
                rec["f1_probabilistic"] = evaluate_f1(df, gt, row_cap=cap, strategy="probabilistic")
            except Exception as e:
                rec["error_probabilistic"] = str(e)  # informational; floored only when present
        results[d.name] = rec
        # Release each dataset's frame + dedupe intermediates before the next one.
        # The corpus runs in ONE process; without this, a big dataset's dedupe
        # (e.g. historical_50k at 50k rows) can fail to allocate on a memory-tight
        # runner because earlier datasets' frames are still held.
        del loaded, df, gt
        gc.collect()
    return results, skipped


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="autoconfig_quality")
    p.add_argument("mode", nargs="?", default="report",
                   choices=["report", "gate", "bless", "compare"])
    p.add_argument("--fast-only", action="store_true", help="skip the F1 tier")
    p.add_argument("--datasets", default="", help="comma-separated dataset filter")
    p.add_argument("--row-cap", type=int, default=20_000, help="F1-tier row cap")
    p.add_argument("--native", choices=["0", "1", "auto"], default=None,
                   help="GOLDENMATCH_NATIVE for this run")
    p.add_argument("--tolerance", type=float, default=0.01, help="real-dataset F1 floor band")
    p.add_argument("--corpus", choices=["gate", "design"], default="gate",
                   help="gate registry (default) or the frozen design corpus")
    p.add_argument("--out", default="", help="also write the scorecard JSON here")
    p.add_argument("--base", default="", help="compare: the base scorecard JSON")
    p.add_argument("--head", default="", help="compare: the head scorecard JSON")
    p.add_argument("--markdown", default="", help="compare: write the table here too")
    p.add_argument("--ts-base", default="", help="compare: TS evaluate TSV, base side")
    p.add_argument("--ts-head", default="", help="compare: TS evaluate TSV, head side")
    args = p.parse_args(argv)

    if args.mode == "compare":
        return _compare(args)

    if args.native is not None:
        os.environ["GOLDENMATCH_NATIVE"] = args.native  # before goldenmatch import

    from scripts.autoconfig_quality.diff import diff_scorecards, render_table
    from scripts.autoconfig_quality.scorecard import (
        build_scorecard,
        dumps,
        gather_meta,
        loads,
    )

    names = {s for s in args.datasets.split(",") if s} or None
    results, skipped = run(names, args.fast_only, args.row_cap, args.corpus)
    native_version, git_sha = gather_meta()
    current = build_scorecard(results, native_version=native_version,
                              git_sha=git_sha, skipped=skipped)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(dumps(current), encoding="utf-8")

    if args.mode == "bless":
        _BASELINE.parent.mkdir(parents=True, exist_ok=True)
        _BASELINE.write_text(dumps(current), encoding="utf-8")
        print(f"Blessed baseline -> {_BASELINE} ({len(results)} datasets, "
              f"{len(skipped)} skipped)")
        return 0

    baseline = loads(_BASELINE.read_text(encoding="utf-8")) if _BASELINE.exists() else {"datasets": {}}
    rows, verdict = diff_scorecards(current, baseline, tolerance=args.tolerance)
    print(render_table(rows))
    print(f"\nverdict: {verdict}  ({len(results)} run, {len(skipped)} skipped)")
    if skipped:
        print("skipped: " + ", ".join(f"{k} ({v})" for k, v in skipped.items()))

    if args.mode == "gate":
        return 0 if verdict == "PASS" else 1
    return 0


def _compare(args) -> int:
    """Base vs head of one change. Exit 1 when a Python F1 dropped beyond the
    tolerance: Python is the reference, so a routing PR moving it is a finding."""
    from scripts.autoconfig_quality.diff import (
        diff_scorecards,
        read_ts_tsv,
        render_quality_markdown,
        render_table,
        render_ts_markdown,
    )
    from scripts.autoconfig_quality.scorecard import loads

    if not args.base or not args.head:
        raise SystemExit("compare needs --base and --head")
    base = loads(Path(args.base).read_text(encoding="utf-8"))
    head = loads(Path(args.head).read_text(encoding="utf-8"))
    rows, verdict = diff_scorecards(head, base, tolerance=args.tolerance)
    table = "### Python (reference)\n\n" + render_quality_markdown(base, head)
    for side, card in (("base", base), ("head", head)):
        skipped = card.get("meta", {}).get("datasets_skipped") or {}
        if skipped:
            table += f"\n\nSkipped on {side}: " + ", ".join(
                f"{k} ({v})" for k, v in sorted(skipped.items()))
    if args.ts_base or args.ts_head:
        table += "\n\n### TypeScript (goldenmatch-js evaluate, zero-config)\n\n" + (
            render_ts_markdown(read_ts_tsv(args.ts_base), read_ts_tsv(args.ts_head)))
    print(table)
    print()
    print(render_table(rows))
    print(f"\nverdict: {verdict}")
    if args.markdown:
        Path(args.markdown).write_text(table + f"\n\nverdict: {verdict}\n", encoding="utf-8")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
