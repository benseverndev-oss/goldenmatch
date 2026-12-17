"""Write corpus datasets as CSV for the TS ``goldenmatch-js evaluate`` pass.

The dispatch-only ``autoconfig-quality-dispatch`` workflow (design doc
2026-12-16-autoconfig-decision-ownership-design.md, M0) measures TS zero-config
F1 on the datasets that fit a Node process. Each dataset becomes
``<out>/<name>/data.csv`` plus ``<out>/<name>/truth.csv`` (``id_a,id_b`` in
row-index space, the id space ``goldenmatch-js evaluate`` scores clusters in), so
both engines are scored against the same truth from the same loader.

    python -m scripts.autoconfig_quality.export_ts --datasets febrl3,person --out ts-data
"""

from __future__ import annotations

import argparse
import csv
import os
from pathlib import Path

os.environ.setdefault("POLARS_SKIP_CPU_CHECK", "1")


def export(name: str, out: Path, row_cap: int | None) -> int:
    """Export one dataset; returns its row count. Raises when the loader has no data,
    so a missing dataset fails the step instead of shrinking the table."""
    from scripts.autoconfig_quality.rule_sweep import resolve_loader

    loaded = resolve_loader(name)()
    if loaded is None:
        raise SystemExit(f"{name}: dataset absent")
    df, gt = loaded
    if row_cap is not None and df.height > row_cap:
        df = df.head(row_cap)
        gt = {(a, b) for a, b in gt if a < row_cap and b < row_cap}
    dest = out / name
    dest.mkdir(parents=True, exist_ok=True)
    df.write_csv(dest / "data.csv")
    with (dest / "truth.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id_a", "id_b"])
        w.writerows(sorted((min(a, b), max(a, b)) for a, b in gt))
    return df.height


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--datasets", required=True, help="comma-separated corpus names")
    ap.add_argument("--out", required=True)
    ap.add_argument("--row-cap", type=int, default=20_000)
    args = ap.parse_args(argv)
    for name in [n for n in args.datasets.split(",") if n]:
        rows = export(name, Path(args.out), args.row_cap)
        print(f"{name}: {rows} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
