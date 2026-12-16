"""Emit the cross-engine auto-config conformance fixture from Python.

Step 6, phase 1 of ``docs/superpowers/specs/2026-12-16-rust-source-of-truth-remaining-work-design.md``
("conformance before ownership"). The zero-config decisions that most change match
results (column classification, scorer choice, weights, adaptive threshold, blocking,
negative evidence, the controller's verdict) are hand-written in Python AND in TS, and
nothing compared the two. This fixture is the yardstick phase 3 migrates against: each
dataset is a seeded data sample plus what Python decides for it, at two stages:

- ``v0``: the single-pass heuristic (``_legacy_auto_configure_v0``), which the TS
  ``autoConfigureRows`` ports.
- ``committed``: the public, controller-backed ``auto_configure_df``, which the TS
  ``autoConfigureRowsIterate`` ports, plus the controller's verdict (health, stop
  reason, the rules it fired) and its budget.

Usage::

    uv run --no-sync python packages/python/goldenmatch/scripts/emit_autoconfig_conformance.py
    uv run --no-sync python packages/python/goldenmatch/scripts/emit_autoconfig_conformance.py --check

``--check`` exits non-zero when the committed fixtures differ from a fresh emit.

Determinism clamps (each one removes a source of run-to-run drift, not a decision):

- ``GOLDENMATCH_NATIVE=0``: the pure-Python reference, and what the
  ``ts_parity_freshness`` lane (no native wheel) can reproduce.
- ``GOLDENMATCH_AUTOCONFIG_MEMORY=0``: no cross-run config replay from
  ``~/.goldenmatch``.
- Every other ``GOLDENMATCH_*`` variable is cleared: the reference is the defaults
  (so no LLM refit policy, no planning-effort override, no lever kill-switches).
- The controller's wall-clock budget is lifted (``max_seconds`` = inf), so a slow
  machine cannot turn a ``green`` stop into a ``budget_time`` one. Iteration and
  sample budgets are left as they are: they are decisions and are recorded.
- Every value is a string or null (the shape a CSV load gives both engines).

The controller's sample is seeded from a SHA-256 of the data shape, so the output does
not depend on ``PYTHONHASHSEED``; ``tests/test_autoconfig_conformance_fixture.py``
re-emits under two hash seeds to keep it that way.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[4]
OUT_DIR = REPO / "packages/typescript/goldenmatch/tests/parity/fixtures/autoconfig-conformance"
SEED = 20261216

_PINNED_ENV = {
    "GOLDENMATCH_NATIVE": "0",
    "GOLDENMATCH_AUTOCONFIG_MEMORY": "0",
    "POLARS_SKIP_CPU_CHECK": "1",
}

# ---------------------------------------------------------------------------
# Seeded data generators
# ---------------------------------------------------------------------------

FIRST = [
    "James", "Mary", "John", "Patricia", "Robert", "Jennifer", "Michael", "Linda",
    "William", "Elizabeth", "David", "Barbara", "Richard", "Susan", "Joseph", "Jessica",
    "Thomas", "Sarah", "Charles", "Karen", "Daniel", "Nancy", "Matthew", "Lisa",
    "Anthony", "Betty", "Mark", "Margaret", "Donald", "Sandra", "Steven", "Ashley",
    "Paul", "Kimberly", "Andrew", "Emily", "Joshua", "Donna", "Kenneth", "Michelle",
    "Kevin", "Carol", "Brian", "Amanda", "George", "Melissa", "Timothy", "Deborah",
]
LAST = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller", "Davis",
    "Rodriguez", "Martinez", "Hernandez", "Lopez", "Gonzalez", "Wilson", "Anderson",
    "Thomas", "Taylor", "Moore", "Jackson", "Martin", "Lee", "Perez", "Thompson",
    "White", "Harris", "Sanchez", "Clark", "Ramirez", "Lewis", "Robinson", "Walker",
    "Young", "Allen", "King", "Wright", "Scott", "Torres", "Nguyen", "Hill", "Flores",
    "Green", "Adams", "Nelson", "Baker", "Hall", "Rivera", "Campbell", "Mitchell",
    "Carter", "Roberts", "Okafor", "Kowalski", "Lindqvist", "Haddad", "Tanaka",
]
STREETS = [
    "Main", "Oak", "Pine", "Maple", "Cedar", "Elm", "Washington", "Lake", "Hill",
    "Park", "Walnut", "Sunset", "Ridge", "Church", "Mill", "River", "Forest", "Spring",
]
SUFFIX = ["St", "Ave", "Rd", "Blvd", "Ln", "Dr", "Ct", "Way"]
CITIES = [
    ("Raleigh", "NC", "276"), ("Durham", "NC", "277"), ("Charlotte", "NC", "282"),
    ("Austin", "TX", "787"), ("Dallas", "TX", "752"), ("Houston", "TX", "770"),
    ("Denver", "CO", "802"), ("Boulder", "CO", "803"), ("Portland", "OR", "972"),
    ("Seattle", "WA", "981"), ("Tacoma", "WA", "984"), ("Boston", "MA", "021"),
    ("Albany", "NY", "122"), ("Buffalo", "NY", "142"), ("Phoenix", "AZ", "850"),
]
DOMAINS = ["gmail.com", "yahoo.com", "outlook.com", "example.org", "mail.net"]
CO_WORDS = [
    "Acme", "Global", "Summit", "Pioneer", "Atlas", "Vertex", "Blue", "River",
    "Northern", "Golden", "Liberty", "Eagle", "Harbor", "Prairie", "Quantum", "Crescent",
    "Silver", "Union", "Keystone", "Granite",
]
CO_KIND = [
    "Widgets", "Logistics", "Foods", "Systems", "Consulting", "Health", "Energy",
    "Software", "Partners", "Holdings", "Labs", "Supply", "Media", "Capital",
]
CO_SUFFIX = ["Inc", "Inc.", "LLC", "Corp", "Corporation", "Co", "Ltd", ""]
TITLE_WORDS = [
    "efficient", "scalable", "query", "processing", "entity", "resolution", "learning",
    "graph", "databases", "streams", "index", "approximate", "join", "optimization",
    "distributed", "transactions", "privacy", "record", "linkage", "probabilistic",
    "model", "neural", "adaptive", "sampling", "cleaning", "integration", "schema",
    "matching", "temporal", "spatial", "parallel", "storage", "caching", "workload",
]
VENUES = ["SIGMOD", "VLDB", "ICDE", "KDD", "CIKM", "EDBT", "PODS", "WWW"]
BRANDS = ["Sony", "Samsung", "Apple", "Bose", "Canon", "Nikon", "Dell", "Lenovo", "Logitech", "LG"]
PRODUCT_KINDS = [
    ("Wireless Headphones", "WH"), ("Bluetooth Speaker", "SP"), ("Mirrorless Camera", "MC"),
    ("Laptop 15 inch", "LT"), ("Gaming Mouse", "GM"), ("4K Monitor", "MN"),
    ("Noise Cancelling Earbuds", "EB"), ("Mechanical Keyboard", "KB"),
]
COLORS = ["Black", "White", "Silver", "Blue", "Red", "Graphite"]
PLANS = ["BASIC", "PLUS", "PRO", "FAMILY"]


def _typo(rng: random.Random, s: str) -> str:
    if len(s) < 3:
        return s
    i = rng.randrange(1, len(s) - 1)
    op = rng.randrange(4)
    if op == 0:  # delete
        return s[:i] + s[i + 1 :]
    if op == 1:  # transpose
        return s[: i - 1] + s[i] + s[i - 1] + s[i + 1 :]
    if op == 2:  # substitute
        return s[:i] + rng.choice("aeiourstnl") + s[i + 1 :]
    return s[:i] + s[i] + s[i:]  # double a letter


def _maybe(rng: random.Random, value: str | None, null_rate: float) -> str | None:
    return None if rng.random() < null_rate else value


def _with_dupes(
    rng: random.Random,
    n: int,
    make_entity,
    perturb,
    dup_rate: float = 0.3,
) -> list[dict[str, str | None]]:
    """``n`` rows: base entities plus 1-2 perturbed copies for ``dup_rate`` of them."""
    rows: list[dict[str, str | None]] = []
    while len(rows) < n:
        ent = make_entity()
        rows.append(dict(ent))
        if rng.random() < dup_rate:
            for _ in range(rng.choice([1, 1, 2])):
                if len(rows) < n:
                    rows.append(perturb(dict(ent)))
    rng.shuffle(rows)
    return rows


def _phone(rng: random.Random) -> str:
    return f"{rng.randint(200, 989)}{rng.randint(200, 999)}{rng.randint(0, 9999):04d}"


def _fmt_phone(rng: random.Random, digits: str) -> str:
    style = rng.randrange(3)
    if style == 0:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    if style == 1:
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return digits


def gen_person(rng: random.Random, n: int) -> list[dict[str, str | None]]:
    def make() -> dict[str, str | None]:
        first, last = rng.choice(FIRST), rng.choice(LAST)
        city, state, zip3 = rng.choice(CITIES)
        digits = _phone(rng)
        return {
            "first_name": first,
            "last_name": last,
            "dob": f"{rng.randint(1940, 2004)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}",
            "phone": _fmt_phone(rng, digits),
            "email": f"{first.lower()}.{last.lower()}{rng.randint(1, 999)}@{rng.choice(DOMAINS)}",
            "address": f"{rng.randint(1, 9999)} {rng.choice(STREETS)} {rng.choice(SUFFIX)}",
            "city": city,
            "state": state,
            "zip": f"{zip3}{rng.randint(0, 99):02d}",
        }

    def perturb(r: dict[str, str | None]) -> dict[str, str | None]:
        for col in ("first_name", "last_name", "address"):
            if rng.random() < 0.35 and r[col]:
                r[col] = _typo(rng, r[col])  # type: ignore[arg-type]
        if rng.random() < 0.3 and r["phone"]:
            r["phone"] = _fmt_phone(rng, "".join(ch for ch in r["phone"] if ch.isdigit()))
        if rng.random() < 0.15:
            r["email"] = None
        if rng.random() < 0.1:
            r["dob"] = None
        return r

    rows = _with_dupes(rng, n, make, perturb)
    for r in rows:
        r["phone"] = _maybe(rng, r["phone"], 0.05)
        r["address"] = _maybe(rng, r["address"], 0.04)
    return rows


def gen_company(rng: random.Random, n: int) -> list[dict[str, str | None]]:
    def make() -> dict[str, str | None]:
        city, state, zip3 = rng.choice(CITIES)
        name = f"{rng.choice(CO_WORDS)} {rng.choice(CO_KIND)}"
        suf = rng.choice(CO_SUFFIX)
        return {
            "company_name": f"{name} {suf}".strip(),
            "street": f"{rng.randint(1, 9999)} {rng.choice(STREETS)} {rng.choice(SUFFIX)}",
            "city": city,
            "state": state,
            "postal_code": f"{zip3}{rng.randint(0, 99):02d}",
            "phone": _fmt_phone(rng, _phone(rng)),
            "website": f"www.{name.lower().replace(' ', '')}.com",
        }

    def perturb(r: dict[str, str | None]) -> dict[str, str | None]:
        if rng.random() < 0.5:
            base = (r["company_name"] or "").rsplit(" ", 1)[0]
            r["company_name"] = f"{base} {rng.choice(CO_SUFFIX)}".strip()
        if rng.random() < 0.3 and r["company_name"]:
            r["company_name"] = _typo(rng, r["company_name"])
        if rng.random() < 0.3 and r["street"]:
            r["street"] = _typo(rng, r["street"])
        if rng.random() < 0.2:
            r["website"] = None
        return r

    return _with_dupes(rng, n, make, perturb, dup_rate=0.35)


def gen_biblio(rng: random.Random, n: int) -> list[dict[str, str | None]]:
    def make() -> dict[str, str | None]:
        words = rng.sample(TITLE_WORDS, rng.randint(4, 8))
        authors = [
            f"{rng.choice(FIRST)[0]}. {rng.choice(LAST)}" for _ in range(rng.randint(1, 4))
        ]
        return {
            "title": " ".join(words).capitalize(),
            "authors": ", ".join(authors),
            "venue": rng.choice(VENUES),
            "year": str(rng.randint(1995, 2024)),
        }

    def perturb(r: dict[str, str | None]) -> dict[str, str | None]:
        if rng.random() < 0.4 and r["title"]:
            r["title"] = _typo(rng, r["title"]).lower()
        if rng.random() < 0.4 and r["authors"]:
            parts = (r["authors"] or "").split(", ")
            rng.shuffle(parts)
            r["authors"] = ", ".join(parts)
        if rng.random() < 0.3:
            r["venue"] = None
        return r

    return _with_dupes(rng, n, make, perturb, dup_rate=0.4)


def gen_product(rng: random.Random, n: int) -> list[dict[str, str | None]]:
    def make() -> dict[str, str | None]:
        brand = rng.choice(BRANDS)
        kind, code = rng.choice(PRODUCT_KINDS)
        model = f"{code}-{rng.randint(100, 9999)}{rng.choice(['', 'X', 'M4', 'Pro'])}"
        color = rng.choice(COLORS)
        return {
            "title": f"{brand} {model} {kind} {color}",
            "brand": brand,
            "model_no": model,
            "price": f"{rng.randint(19, 1999)}.{rng.choice(['99', '00', '49'])}",
            "description": (
                f"The {brand} {kind.lower()} in {color.lower()} offers "
                f"{rng.choice(['great', 'premium', 'reliable', 'compact'])} performance with "
                f"{rng.choice(['long battery life', 'fast charging', 'a sleek design', 'pro-grade optics'])} "
                f"and a {rng.randint(1, 3)}-year warranty."
            ),
        }

    def perturb(r: dict[str, str | None]) -> dict[str, str | None]:
        if rng.random() < 0.5 and r["title"]:
            words = (r["title"] or "").split(" ")
            rng.shuffle(words)
            r["title"] = " ".join(words)
        if rng.random() < 0.3 and r["price"]:
            r["price"] = f"{float(r['price']) * rng.choice([0.9, 1.1]):.2f}"
        if rng.random() < 0.3:
            r["description"] = None
        if rng.random() < 0.2:
            r["brand"] = (r["brand"] or "").upper()
        return r

    return _with_dupes(rng, n, make, perturb)


def gen_id_heavy(rng: random.Random, n: int) -> list[dict[str, str | None]]:
    """Several identifier columns: a per-row surrogate, shared ids, and an SSN."""
    counter = iter(range(1, 10**7))

    def make() -> dict[str, str | None]:
        first, last = rng.choice(FIRST), rng.choice(LAST)
        return {
            "customer_id": None,  # per-row surrogate, filled after duplication
            "account_no": f"ACC-{rng.randint(0, 99_999_999):08d}",
            "member_id": f"M{rng.randint(0, 9_999_999):07d}",
            "ssn": f"{rng.randint(100, 899)}-{rng.randint(10, 99)}-{rng.randint(1000, 9999)}",
            "full_name": f"{first} {last}",
            "email": f"{first[0].lower()}{last.lower()}{rng.randint(1, 99)}@{rng.choice(DOMAINS)}",
            "plan_code": rng.choice(PLANS),
        }

    def perturb(r: dict[str, str | None]) -> dict[str, str | None]:
        if rng.random() < 0.4 and r["full_name"]:
            r["full_name"] = _typo(rng, r["full_name"])
        if rng.random() < 0.3:
            r["member_id"] = None
        if rng.random() < 0.2:
            r["ssn"] = None
        if rng.random() < 0.2:
            r["email"] = None
        return r

    rows = _with_dupes(rng, n, make, perturb)
    for r in rows:
        r["customer_id"] = f"C{next(counter):07d}"
    return rows


def gen_sparse_person(rng: random.Random, n: int) -> list[dict[str, str | None]]:
    """Names mostly missing: the shape #860 found TS emptying its weighted matchkey on."""
    rows = gen_person(rng, n)
    out = []
    for r in rows:
        out.append({
            "first_name": _maybe(rng, r["first_name"], 0.75),
            "last_name": _maybe(rng, r["last_name"], 0.75),
            "email": r["email"],
            "phone": r["phone"],
            "state": r["state"],
        })
    return out


# (id, generator, n, note)
DATASETS: list[tuple[str, Any, int, str]] = [
    ("person_small", gen_person, 600, "person: names, dob, phone, email, address, geo"),
    ("person_medium", gen_person, 5200, "person at sampling scale (>= 5000 rows)"),
    ("company_small", gen_company, 500, "company: name, street, geo, phone, website"),
    ("biblio_small", gen_biblio, 800, "bibliographic: title, authors list, venue, year"),
    ("product_small", gen_product, 450, "product: title, brand, model, price, description"),
    ("id_heavy_small", gen_id_heavy, 600, "id-heavy: surrogate + shared ids + ssn"),
    ("id_heavy_medium", gen_id_heavy, 5200, "id-heavy at sampling scale"),
    ("sparse_person", gen_sparse_person, 400, "75%-null names, email, phone, state"),
]


# ---------------------------------------------------------------------------
# Python decisions
# ---------------------------------------------------------------------------


def _round(x: float | None, nd: int = 6) -> float | None:
    if x is None:
        return None
    x = float(x)
    if math.isinf(x) or math.isnan(x):
        return None
    return round(x, nd)


def _field(f: Any) -> dict[str, Any]:
    return {
        "field": f.field if f.field is not None else f.column,
        "transforms": list(f.transforms or []),
        "scorer": f.scorer,
        "weight": _round(f.weight),
    }


def _ne(n: Any) -> dict[str, Any]:
    return {
        "field": n.field,
        "transforms": list(n.transforms or []),
        "scorer": n.scorer,
        "threshold": _round(n.threshold),
        "penalty": _round(n.penalty),
    }


def _matchkey(mk: Any) -> dict[str, Any]:
    return {
        "name": mk.name,
        "type": mk.type,
        "threshold": _round(mk.threshold),
        "fields": [_field(f) for f in (mk.fields or [])],
        "negative_evidence": [_ne(n) for n in (getattr(mk, "negative_evidence", None) or [])],
    }


def _blocking_key(k: Any) -> dict[str, Any]:
    return {"fields": list(k.fields), "transforms": list(k.transforms or [])}


def _blocking(b: Any) -> dict[str, Any] | None:
    if b is None:
        return None
    return {
        "strategy": b.strategy,
        "keys": [_blocking_key(k) for k in (b.keys or [])],
        "passes": [_blocking_key(k) for k in (getattr(b, "passes", None) or [])],
        "max_block_size": b.max_block_size,
        "skip_oversized": b.skip_oversized,
    }


def _config(cfg: Any) -> dict[str, Any]:
    return {
        "matchkeys": [_matchkey(mk) for mk in (cfg.get_matchkeys() or [])],
        "blocking": _blocking(cfg.blocking),
        "threshold": _round(getattr(cfg, "threshold", None)),
    }


def _classify(df: Any) -> dict[str, str]:
    from goldenmatch.core.autoconfig import profile_columns

    return {p.name: p.col_type for p in profile_columns(df)}


def _budget(n: int) -> dict[str, Any]:
    from goldenmatch.core.autoconfig_controller import ControllerBudget

    b = ControllerBudget.for_dataset(n, "normal")
    return {
        "max_iterations": b.max_iterations,
        "sample_size_default": b.sample_size_default,
        "sample_skip_below": b.sample_skip_below,
    }


def _committed(df: Any) -> dict[str, Any]:
    from goldenmatch.core import autoconfig as ac

    ac._LAST_CONTROLLER_RUN.set(None)
    try:
        cfg = ac.auto_configure_df(df)
    except Exception as exc:  # noqa: BLE001 - a refusal is a decision; record it
        return {"refused": type(exc).__name__, "config": None, "controller": None}
    run = ac._LAST_CONTROLLER_RUN.get()
    controller = None
    if run is not None:
        profile, history = run
        sr = getattr(history, "stop_reason", None)
        controller = {
            "health": profile.health().value if profile is not None else None,
            "stop_reason": sr.value if sr is not None else None,
            "decisions": [d.rule_name for d in history.decisions],
            "n_errors": len(history.errors),
        }
    exclusions = [e.column for e in (ac._LAST_AUTOCONFIG_EXCLUSIONS.get() or [])]
    return {
        "refused": None,
        "config": _config(cfg),
        "controller": controller,
        "exclusions": sorted(exclusions),
    }


def _v0(df: Any) -> dict[str, Any]:
    from goldenmatch.core.autoconfig import _legacy_auto_configure_v0

    try:
        cfg = _legacy_auto_configure_v0(df)
    except Exception as exc:  # noqa: BLE001
        return {"refused": type(exc).__name__, "config": None}
    return {"refused": None, "config": _config(cfg)}


def _lift_wall_budget() -> None:
    """Determinism clamp: the controller's wall-clock stop is not a decision."""
    from goldenmatch.core import autoconfig_controller as acc

    original = acc.ControllerBudget.for_dataset.__func__  # type: ignore[attr-defined]
    if getattr(acc.ControllerBudget.for_dataset, "_wall_lifted", False):
        return

    def for_dataset(cls, n_rows: int, effort: str = "normal"):  # type: ignore[no-untyped-def]
        b = original(cls, n_rows, effort)
        b.max_seconds = math.inf
        return b

    for_dataset._wall_lifted = True  # type: ignore[attr-defined]
    acc.ControllerBudget.for_dataset = classmethod(for_dataset)  # type: ignore[method-assign]


def _columns(rows: list[dict[str, str | None]]) -> dict[str, list[str | None]]:
    cols = list(rows[0].keys())
    return {c: [r[c] for r in rows] for c in cols}


def build_dataset(ds_id: str, gen: Any, n: int, note: str) -> dict[str, Any]:
    import polars as pl

    rng = random.Random(f"{SEED}:{ds_id}")
    rows = gen(rng, n)
    columns = _columns(rows)
    df = pl.DataFrame(columns, schema={c: pl.Utf8 for c in columns})
    return {
        "_comment": (
            "Generated by packages/python/goldenmatch/scripts/emit_autoconfig_conformance.py "
            "(Python is the reference). Do not edit by hand."
        ),
        "id": ds_id,
        "note": note,
        "n_rows": len(rows),
        "columns": columns,
        "expected": {
            "classify": _classify(df),
            "budget": _budget(len(rows)),
            "v0": _v0(df),
            "committed": _committed(df),
        },
    }


def _pin_env() -> None:
    # Every GOLDENMATCH_* knob is a decision lever (noise-aware scorers, FS
    # levers, planning effort, LLM refit, ...): the reference is the defaults.
    for k in [k for k in os.environ if k.startswith("GOLDENMATCH_")]:
        del os.environ[k]
    os.environ.update(_PINNED_ENV)


def render(ds: dict[str, Any]) -> str:
    # Rows go one column per line so a regenerated diff stays readable.
    cols = ds["columns"]
    head = {k: v for k, v in ds.items() if k not in ("columns", "expected")}
    lines = ["{"]
    for k, v in head.items():
        lines.append(f" {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)},")
    lines.append(f' "expected": {json.dumps(ds["expected"], indent=1, ensure_ascii=False)},')
    lines.append(' "columns": {')
    items = list(cols.items())
    for i, (c, vals) in enumerate(items):
        sep = "," if i < len(items) - 1 else ""
        lines.append(f"  {json.dumps(c)}: {json.dumps(vals, ensure_ascii=False)}{sep}")
    lines.append(" }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def build_all(only: list[str] | None = None) -> dict[str, str]:
    _pin_env()
    _lift_wall_budget()
    out: dict[str, str] = {}
    for ds_id, gen, n, note in DATASETS:
        if only and ds_id not in only:
            continue
        out[f"{ds_id}.json"] = render(build_dataset(ds_id, gen, n, note))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Emit the auto-config conformance fixture.")
    ap.add_argument("--check", action="store_true", help="fail if the committed fixtures are stale")
    ap.add_argument("--only", nargs="*", help="emit only these dataset ids")
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = ap.parse_args()
    files = build_all(args.only)
    if args.check:
        stale = [
            name for name, text in files.items()
            if not (args.out_dir / name).exists()
            or (args.out_dir / name).read_text(encoding="utf-8") != text
        ]
        for name in stale:
            print(f"stale: {(args.out_dir / name)} (re-run without --check)", file=sys.stderr)
        return 1 if stale else 0
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (args.out_dir / name).write_text(text, encoding="utf-8")
        print(f"wrote {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
