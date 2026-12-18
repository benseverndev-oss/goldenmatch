"""Golden vectors for the matchkey field decision (``decide_fields``).

Migration M4 (``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``)
moved ``build_matchkeys``' per-column field decision into ``autoconfig-core``.
This script writes ``autoconfig-core/golden/fields_vectors.json``: the core's
JSON input and what the PURE PYTHON reference (``decide_fields_py``) decided,
for two kinds of case:

- **real frames**: every ``decide_fields`` call ``build_matchkeys`` makes on the
  eight cross-engine conformance datasets (single- and multi-source), with the
  refdata packs, demotion and veto verdicts measured from the frame by the real
  host (the design doc's "inputs that look pure but read the frame" risk: the
  vectors come from Python runs on real data, not only hand-built profiles);
- **random profiles**: seeded inputs biased to each branch's edges (short codes,
  cardinality floors, surrogates, multi-source demotions, truncation, the
  confidence cap, packs on and off, knobs flipped), with some host facts left
  unanswered so the ``need`` replies are pinned too.

``autoconfig-core/tests/fields_golden.rs`` (Rust) and the TS
``autoconfig-fields-core.parity.test.ts`` (wasm and pure TS) replay them.

Usage::

    uv run --no-sync python packages/python/goldenmatch/scripts/emit_fields_core_vectors.py
    uv run --no-sync python packages/python/goldenmatch/scripts/emit_fields_core_vectors.py --check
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
OUT = REPO / "packages/rust/extensions/autoconfig-core/golden/fields_vectors.json"
DATASETS = REPO / "packages/typescript/goldenmatch/tests/parity/fixtures/autoconfig-conformance"
SEED = 20261218
N_RANDOM = 160

PACKS = ["surnames", "given_names", "business", "addresses", "industries"]
COL_TYPES = [
    "email", "phone", "zip", "name", "address", "identifier", "geo", "string",
    "description", "multi_name", "numeric", "date", "year", "exact_derived",
]
NAMES = [
    "last_name", "first_name", "surname", "given_name", "company", "company_name",
    "business_type", "employer", "street", "address_line1", "mailing_addr", "naics",
    "industry_code", "sku", "part_no", "email", "phone", "job_title", "customer_name",
    "zip", "city", "title", "notes", "member_id", "org", "full_name", "brand",
]
SAMPLES = ["AB12", "x9", "SKU-9921", "hello", "Smith", "12345", "Q7Z", "", "A²", "名前1", "abc def"]


def _pick(rng: random.Random, *opts: Any) -> Any:
    return rng.choice(opts)


def random_input(rng: random.Random) -> dict[str, Any]:
    n = rng.randint(1, 9)
    cols = []
    for j in range(n):
        name = rng.choice(NAMES) + ("" if rng.random() < 0.6 else f"_{j}")
        cols.append({
            "name": name,
            "col_type": rng.choice(COL_TYPES),
            "confidence": _pick(rng, 0.3, 0.49, 0.5, 0.7, 0.9),
            "null_rate": _pick(rng, 0.0, 0.1, 0.35, 0.5, round(rng.random(), 6)),
            "cardinality_ratio": _pick(
                rng, 0.0, 0.05, 0.29, 0.3, 0.3001, 0.4999, 0.5, 0.7, 0.99, 1.0,
                round(rng.random(), 6),
            ),
            "full_cardinality_ratio": _pick(rng, None, None, None, 1.0, 0.95),
            "avg_len": _pick(rng, 2.0, 3.0, 8.0, 12.0, 12.5, 25.0, round(rng.random() * 30, 6)),
            "sample_values": [rng.choice(SAMPLES) for _ in range(rng.randint(0, 5))],
        })
    names = [c["name"] for c in cols]

    def _answers(keys: list[str], p_known: float) -> dict[str, bool]:
        return {k: rng.random() < 0.3 for k in keys if rng.random() < p_known}

    full = rng.random() < 0.75  # most cases settle; the rest pin a `need`
    return {
        "columns": cols,
        "multi_source": rng.random() < 0.3,
        "knobs": {
            "noise_aware_scorers": rng.random() < 0.8,
            "noise_aware_target": _pick(rng, "jaro_winkler", "jaro_winkler", "ensemble"),
            "tf_name_weighting": rng.random() < 0.8,
        },
        "packs": {p: rng.random() < 0.6 for p in PACKS} if full else _answers(PACKS, 0.5),
        "demote": {k: rng.random() < 0.15 for k in names} if full else _answers(names, 0.5),
        "veto": {k: rng.random() < 0.15 for k in names} if full else _answers(names, 0.5),
    }


def real_frame_cases() -> list[dict[str, Any]]:
    """Every ``decide_fields`` input ``build_matchkeys`` builds on the
    conformance datasets, through the real host (packs and verdicts measured)."""
    import polars as pl
    from goldenmatch.core import autoconfig as ac
    from goldenmatch.core import autoconfig_fields_core as afc

    seen: list[dict[str, Any]] = []
    real = afc.decide_fields

    def _record(inp: dict[str, Any]) -> dict[str, Any]:
        seen.append(copy.deepcopy(inp))
        return afc.decide_fields_py(inp)

    afc.decide_fields = _record  # type: ignore[assignment]
    try:
        for f in sorted(DATASETS.glob("*.json")):
            ds = json.loads(f.read_text(encoding="utf-8"))
            df = pl.DataFrame({k: pl.Series(v, dtype=pl.Utf8) for k, v in ds["columns"].items()})
            profiles = ac.profile_columns(df)
            for ms in (False, True):
                ac.build_matchkeys(profiles, df=df, multi_source=ms)
    finally:
        afc.decide_fields = real  # type: ignore[assignment]
    return [{"source": "real", "input": i} for i in seen]


def build_vectors() -> dict[str, Any]:
    from goldenmatch.core.autoconfig_fields_core import decide_fields_py

    rng = random.Random(SEED)
    cases = real_frame_cases()
    cases += [{"source": "random", "input": random_input(rng)} for _ in range(N_RANDOM)]
    for c in cases:
        c["expected"] = decide_fields_py(copy.deepcopy(c["input"]))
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
