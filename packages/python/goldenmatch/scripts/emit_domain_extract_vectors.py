"""Golden vectors for domain feature extraction (``score-core/src/domain.rs``).

The per-row extraction ``goldenmatch/core/domain.py`` runs (the ``__brand__`` /
``__model__`` / ``__model_norm__`` / ``__color__`` / ``__specs__`` /
``__sw_*__`` / ``__title_key__`` / ``__extract_confidence__`` columns, and the
data-driven product subdomain) is owned by score-core's ``domain`` module. Python
reaches it through the native ``domain_extract_columns`` symbol, TS through
score-wasm; both keep a pure port as the fallback. This script writes what the
PURE PYTHON reference (``GOLDENMATCH_NATIVE=0``) extracts, for:

- **texts**: a curated corpus (product, software and bibliographic titles, plus
  the Unicode edges where Python ``re`` and the Rust / JS engines differ by
  default: combining marks and ``No`` digits around ``\\b``, the ``\\x1c``-``\\x1f``
  separators and BOM in ``\\s`` / ``split()``, ``İ`` / ``ı`` under IGNORECASE,
  astral characters in lengths) and seeded random strings over the same
  pieces. Each text carries every extractor's row result;
- **columns**: ``extract_features`` on frames of those texts, per kind;
- **subdomain**: ``_detect_product_subdomain`` on seeded samples;
- **datasets**: ``product_small`` and ``biblio_small`` from the auto-config
  conformance fixture: the detected plan (domain, text column, subdomain), the
  extracted ``__`` columns and the profile auto-config computes for each
  (``null_rate``, ``cardinality_ratio``; polars ``n_unique`` counts null).

The file is written twice, for the Rust replay (``score-core/tests/domain_golden.rs``)
and the TS replay (``tests/parity/domain-extract.parity.test.ts``).

Usage::

    uv run --no-sync python packages/python/goldenmatch/scripts/emit_domain_extract_vectors.py
    uv run --no-sync python packages/python/goldenmatch/scripts/emit_domain_extract_vectors.py --check
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[4]
OUTS = [
    REPO / "packages/rust/extensions/score-core/tests/golden/domain_extract.json",
    REPO / "packages/typescript/goldenmatch/tests/parity/fixtures/domain-extract/domain_extract.json",
]
CONFORMANCE = REPO / "packages/typescript/goldenmatch/tests/parity/fixtures/autoconfig-conformance"
SEED = 20261218
N_RANDOM = 900
N_SUBDOMAIN = 40

CURATED = [
    "",
    "   ",
    "\x1c\x1f",
    "Sony DSC-T77 10.1MP Digital Camera Black",
    "Samsung UN46C6300 46\" 1080p 120Hz LCD HDTV",
    "Apple MacBook Pro MC371LL/A 15.4-inch Laptop Silver",
    "Bose QuietComfort 15 Acoustic Noise Cancelling Headphones",
    "Canon PowerShot SD1200 IS 10 MP Digital Camera (Dark Gray)",
    "Panasonic KX-TG6700B Expandable Cordless Phone Rose Gold",
    "Linksys WRT54GL Wireless-G Broadband Router 54 Mbps",
    "Logitech Z-5500 505 watt 5.1 speakers space  gray",
    "Under Armour HeatGear shirt navy",
    "under armourx shirt",
    "Western Digital 2TB My Book 1.5 TB 500 GB 8 gb ram 3.2 GHz 750 w",
    "Seagate 1 terabyte drive 12 megapixel 16 gigabyte 4 gb ddr",
    "Toshiba 32 in. TV 32in. 32 inch 32\"x",
    "Nikon 123456789 kit",
    "ABCD12345 widget",
    "XPS-15/ab model",
    "Adobe Photoshop CS3 Pro Upgrade for Windows 12345678",
    "Microsoft Office 2007 Home and Student Edition Win/Mac",
    "Norton AntiVirus v. 9.4 Personal (CD-ROM) for Mac",
    "Intuit QuickBooks Premier 2006 Upgrade win\\mac",
    "Corel WordPerfect Office X3 Standard Edition v5.0 linux",
    "cc 2024 essentials osx android ios",
    "Professional Essential Express Starter Lite Plus Unlimited",
    "The Efficient Query Processing for Entity Resolution",
    "A Survey of Record Linkage 2019 doi 10.1145/2463676.2465291 more",
    "On an of in the and to with for",
    "Graph Databases 1995 and 2024 and 2099",
    "of xy learning",
    # Unicode edges.
    "Sony\u0301 TV",
    "16gb\u00b2 x 8 gb\u0301 x",
    "P\u0130NK case p\u0131nk WH\u0130TE",
    "\u017f\u017fd 512 gb s\u017fd",
    "Ke\u212aboard \u212aelvin black",
    "on\x1flearning",
    "on\ufefflearning \ufeffblack",
    "the\u00a0graph",
    "\u5b66\u7fd2 \U0001d400\U0001d401\U0001d402 query",
    "\U0001d400\U0001d401 ab",
    "\uff21\uff22\uff11\uff12\uff13 model \uff11\uff12\uff13\uff14\uff15\uff16",
    "AB\u0663\u0664\u0665 arabic digits \u0661\u0669\u0669\u0669",
    "Stra\u00dfe 500gb \u00df\u00df-\u00df",
    "AB-12/\u00df model",
    "SONY \u03a3\u03a3 final \u03c3\u03c2 ODY\u03a3\u03a3EY\u03a3",
    "\u2460\u2461 v1.2 \u00bd",
    "X\u203fY black_white red\u2040blue",
    "Version 6.5 v 3.0 v.9.4 v10.1.2",
    "WIN98 windows win/mac mac osx os linux",
    "upgrade upg update UPGRADE",
    "(nested (paren) value) black",
    "word\tblack\nwhite\rgreen\x0bred\x0cblue",
]

PIECES = [
    "Sony", "samsung", "LG", "apple", "HP", "dell", "Under Armour", "Bose", "JBL", "Epson",
    "DSC-T77", "XPS-15", "KX-TG6700B", "WRT54GL", "MC371LL/A", "GS105NA", "CL-51", "AB12BK",
    "12345", "1234567", "AB1234", "ab1234",
    "black", "WHITE", "Silver", "rose gold", "space gray", "spacegray", "Navy", "titanium",
    "10.1MP", "12 megapixel", "500 GB", "2TB", "1.5 terabyte", "15.4-inch", "32\"", "8 gb ram",
    "750 watt", "60w", "3.2 GHz", "4gb ddr",
    "Photoshop", "CS3", "cc 2024", "v. 9.4", "v5.0", "6.5", "2007", "2031",
    "Pro", "professional", "Standard", "Home", "essentials", "Student",
    "Windows", "win", "Mac", "osx", "linux", "for pc", "for  Mac", "win/mac", "win\\mac",
    "upgrade", "UPG", "(CD-ROM)", "(Jewel Case)", "license", "the", "a", "and", "for", "of",
    "efficient", "Query", "processing", "doi:10.1145/2463676.2465291", "1999", "2015",
    "on", "in", "an", "Entity-Resolution", "-", "--", "/", ",", ".", "(", ")", "&",
    "\u0301", "\u00b2", "\u0130", "\u0131", "\u017f", "\u212a", "\x1c", "\x1f", "\ufeff",
    "\u00a0", "\u2003", "\u3000", "\U0001d400", "\uff11\uff12", "\u0663\u0664", "\u00df",
    "\u03a3", "\u203f", "\u2460", "_", "\t", "\n",
]


def _random_text(rng: random.Random) -> str:
    n = rng.randint(1, 9)
    out = []
    for _ in range(n):
        out.append(rng.choice(PIECES))
        out.append(rng.choice([" ", " ", " ", "", "-", "  ", "\u00a0"]))
    return "".join(out)


def _texts() -> list[str]:
    rng = random.Random(f"{SEED}:texts")
    return CURATED + [_random_text(rng) for _ in range(N_RANDOM)]


def _row(text: str) -> dict[str, Any]:
    from goldenmatch.core import domain as d

    p = d.extract_product_features(text)
    s = d.extract_software_features(text)
    b = d.extract_biblio_features(text)
    model = p.model or p.sku
    return {
        "text": text,
        "product": {
            "brand": p.brand,
            "model": p.model,
            "sku": p.sku,
            "color": p.color,
            "specs": [[k, v] for k, v in p.specs.items()],
            "confidence": p.confidence,
        },
        "model_norm": d.normalize_model(model),
        "software": {
            "name_normalized": s.name_normalized,
            "version": s.version,
            "edition": s.edition,
            "platform": s.platform,
            "part_number": s.part_number,
            "is_upgrade": s.is_upgrade,
            "confidence": s.confidence,
        },
        "biblio": {"year": b.get("year"), "doi": b.get("doi"), "title_key": b.get("title_key")},
    }


def _frame_columns(df: Any, names: list[str]) -> dict[str, list[Any]]:
    from goldenmatch.core.frame import to_frame

    f = to_frame(df)
    return {n: f.column(n).to_list() for n in names}


def _columns_case(kind: str, texts: list[str]) -> dict[str, Any]:
    import polars as pl
    from goldenmatch.core.domain import DomainProfile, extract_features

    name = "bibliographic" if kind == "bibliographic" else "product"
    sub = None if kind == "bibliographic" else kind
    df = pl.DataFrame({"title": texts}, schema={"title": pl.Utf8}).with_row_index("__row_id__")
    prof = DomainProfile(name=name, confidence=1.0, text_columns=["title"], subdomain=sub)
    out, low = extract_features(df, prof)
    derived = [c for c in out.columns if c.startswith("__") and c != "__row_id__"]
    return {"kind": kind, "texts": texts, "columns": _frame_columns(out, derived), "low_confidence_ids": low}


def _dataset(ds_id: str) -> dict[str, Any]:
    import polars as pl
    from goldenmatch.core.domain import detect_domain, extract_features

    raw = json.loads((CONFORMANCE / f"{ds_id}.json").read_text(encoding="utf-8"))
    cols = raw["columns"]
    df = pl.DataFrame(cols, schema={c: pl.Utf8 for c in cols})
    user_cols = [c for c in df.columns if not c.startswith("__")]
    prof = detect_domain(user_cols)
    plan = {
        "name": prof.name,
        "confidence": prof.confidence,
        "text_columns": list(prof.text_columns),
        "subdomain": prof.subdomain,
    }
    df = df.with_row_index("__row_id__")
    original = set(df.columns)
    out, low = extract_features(df, prof)
    extracted = [c for c in out.columns if c.startswith("__") and c not in original]
    h = out.height
    profiles = []
    for c in extracted:
        s = out[c]
        profiles.append({
            "name": c,
            "null_count": s.null_count(),
            "n_unique": s.n_unique(),
            # autoconfig.py's measures for the domain matchkey / blocking candidates.
            "null_rate": s.null_count() / h if h > 0 else 0,
            "cardinality_ratio": s.n_unique() / h if h > 0 else 0,
        })
    return {
        "id": ds_id,
        "plan": plan,
        "resolved_subdomain": prof.subdomain,
        "extracted": extracted,
        "columns": _frame_columns(out, extracted),
        "profiles": profiles,
        "low_confidence_ids": low,
    }


def build() -> str:
    for k in [k for k in os.environ if k.startswith("GOLDENMATCH_")]:
        del os.environ[k]
    os.environ["GOLDENMATCH_NATIVE"] = "0"
    import polars as pl
    from goldenmatch.core.domain import DomainProfile, _detect_product_subdomain

    texts = _texts()
    rng = random.Random(f"{SEED}:subdomain")
    sub_cases = []
    for _ in range(N_SUBDOMAIN):
        sample = [rng.choice(texts) for _ in range(rng.randint(0, 12))]
        df = pl.DataFrame({"title": sample}, schema={"title": pl.Utf8})
        prof = DomainProfile(name="product", confidence=1.0, text_columns=["title"])
        sub_cases.append({"sample": sample, "expected": _detect_product_subdomain(df, prof)})
    doc = {
        "_comment": (
            "Generated by packages/python/goldenmatch/scripts/emit_domain_extract_vectors.py "
            "from the pure-Python reference (GOLDENMATCH_NATIVE=0). Do not edit by hand."
        ),
        "texts": [_row(t) for t in texts],
        "columns": [
            _columns_case(kind, texts) for kind in ("electronics", "software", "bibliographic")
        ],
        "subdomain": sub_cases,
        "datasets": [_dataset("product_small"), _dataset("biblio_small")],
    }
    return json.dumps(doc, ensure_ascii=False, indent=None, separators=(",", ":")) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if the committed vectors are stale")
    args = ap.parse_args()
    text = build()
    if args.check:
        stale = [p for p in OUTS if not p.exists() or p.read_text(encoding="utf-8") != text]
        for p in stale:
            print(f"stale: {p} (re-run without --check)", file=sys.stderr)
        return 1 if stale else 0
    for p in OUTS:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        print(f"wrote {p.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
