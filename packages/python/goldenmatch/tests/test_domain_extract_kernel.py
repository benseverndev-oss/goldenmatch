"""Domain feature extraction reaches its Rust owner and matches the Python reference.

score-core's ``domain`` module owns the ``__``-prefixed product / bibliographic
columns (``core/domain.py`` keeps the pure-Python fallback). These tests:

- keep the golden vectors current (``scripts/emit_domain_extract_vectors.py``);
- count native kernel calls on the default path and fail at zero;
- hold the kernel to the vectors, and to the pure path on both frame backends,
  on a seeded differential corpus and through auto-config on the conformance
  product and bibliographic datasets.

The kernel tests skip on a wheel without ``domain_extract_columns``; CI builds
the native extension from this tree.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
EMITTER = Path(__file__).resolve().parents[1] / "scripts" / "emit_domain_extract_vectors.py"
VECTORS = ROOT / "packages/rust/extensions/score-core/tests/golden/domain_extract.json"
CONFORMANCE = ROOT / "packages/typescript/goldenmatch/tests/parity/fixtures/autoconfig-conformance"


def _native():
    from goldenmatch.core._native_loader import native_module

    mod = native_module()
    if mod is None or not hasattr(mod, "domain_extract_columns"):
        pytest.skip("native wheel without domain_extract_columns")
    return mod


@pytest.fixture
def counted(monkeypatch):
    """Native on, both kernel symbols wrapped to count their calls."""
    mod = _native()
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
    calls = {"domain_extract_columns": 0, "domain_detect_product_subdomain": 0}
    for name in calls:
        real = getattr(mod, name)

        def wrap(*a, _real=real, _name=name, **k):
            calls[_name] += 1
            return _real(*a, **k)

        monkeypatch.setattr(mod, name, wrap)
    return calls


def _vectors() -> dict:
    return json.loads(VECTORS.read_text(encoding="utf-8"))


def _extract(texts: list, kind: str, backend: str):
    from goldenmatch.core.domain import DomainProfile, extract_features
    from goldenmatch.core.frame import frame_from_column_data

    name = "bibliographic" if kind == "bibliographic" else "product"
    sub = None if kind == "bibliographic" else kind
    frame = frame_from_column_data(
        {"__row_id__": list(range(len(texts))), "title": list(texts)}, backend=backend
    )
    prof = DomainProfile(name=name, confidence=1.0, text_columns=["title"], subdomain=sub)
    out, low = extract_features(frame.native, prof)
    from goldenmatch.core.frame import to_frame

    f = to_frame(out)
    derived = [c for c in f.columns if c.startswith("__") and c != "__row_id__"]
    return {c: f.column(c).to_list() for c in derived}, low, {c: f.column(c).semantic_dtype() for c in derived}


def test_vectors_are_fresh() -> None:
    env = {**os.environ, "PYTHONHASHSEED": "0"}
    r = subprocess.run([sys.executable, str(EMITTER), "--check"], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("backend", ["polars", "arrow"])
def test_kernel_reproduces_column_vectors(counted, backend) -> None:
    for case in _vectors()["columns"]:
        cols, low, _ = _extract(case["texts"], case["kind"], backend)
        assert cols == case["columns"], case["kind"]
        assert low == case["low_confidence_ids"], case["kind"]
    assert counted["domain_extract_columns"] == 3


def test_kernel_reproduces_subdomain_vectors(counted) -> None:
    import polars as pl
    from goldenmatch.core.domain import DomainProfile, _detect_product_subdomain

    cases = _vectors()["subdomain"]
    for case in cases:
        df = pl.DataFrame({"title": case["sample"]}, schema={"title": pl.Utf8})
        prof = DomainProfile(name="product", confidence=1.0, text_columns=["title"])
        assert _detect_product_subdomain(df, prof) == case["expected"], case["sample"]
    # An empty frame returns before sampling; every other case asks the kernel.
    assert counted["domain_detect_product_subdomain"] == len(cases)


_ALPHABET = (
    list("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
    + list(" -/.\\()\"&_,:\t\n")
    + ["\x1c", "\x1f", "\x85", "\xa0", "\u2003", "\u3000", "\ufeff", "\u0301", "\u00b2", "\u00bd",
       "\u0130", "\u0131", "\u017f", "\u212a", "\u00df", "\u03a3", "\u03c2", "\u203f", "\u2460",
       "\u0663", "\uff11", "\U0001d400", "\u5b66", "\u00e9", "\u0438"]
)
_WORDS = [
    "sony", "Sony", "Under Armour", "black", "rose gold", "space gray", "10.1mp", "12 megapixel",
    "500gb", "2 tb", "8 gb ram", "32\"", "32 in.", "750 watt", "3.2 ghz", "DSC-T77", "KX-TG6700B",
    "GS105NA", "AB12BK", "1234567", "v. 9.4", "v5.0", "cs3", "cc 2024", "2007", "pro", "professional",
    "windows", "win/mac", "win\\mac", "for pc", "osx", "upgrade", "(cd-rom)", "the", "of", "doi",
    "10.1145/123.456", "1999",
]


def _fuzz_text(rng: random.Random) -> str:
    parts = []
    for _ in range(rng.randint(0, 8)):
        if rng.random() < 0.6:
            parts.append(rng.choice(_WORDS))
        else:
            parts.append("".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 6))))
        parts.append(rng.choice([" ", "", "-", "  ", "\xa0", "\x1f"]))
    return "".join(parts)


@pytest.mark.parametrize("kind", ["electronics", "software", "bibliographic"])
def test_kernel_equals_pure_python_on_fuzz(counted, monkeypatch, kind) -> None:
    rng = random.Random(f"domain-fuzz:{kind}")
    texts = [_fuzz_text(rng) for _ in range(4000)] + [None, ""]
    native = _extract(texts, kind, "polars")
    assert counted["domain_extract_columns"] == 1
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    pure = _extract(texts, kind, "polars")
    assert native == pure


def test_non_string_column_matches_pure(counted, monkeypatch) -> None:
    import polars as pl
    from goldenmatch.core.domain import DomainProfile, extract_features

    df = pl.DataFrame({"title": [0, 12345678, None, 2007]}).with_row_index("__row_id__")
    prof = DomainProfile(name="product", confidence=1.0, text_columns=["title"], subdomain="software")
    native, nlow = extract_features(df, prof)
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    pure, plow = extract_features(df, prof)
    assert native.equals(pure) and nlow == plow
    assert counted["domain_extract_columns"] == 1


@pytest.mark.parametrize("ds_id", ["product_small", "biblio_small"])
def test_autoconfig_config_unchanged_with_kernel(counted, monkeypatch, ds_id) -> None:
    import polars as pl
    from goldenmatch.core.autoconfig import _legacy_auto_configure_v0

    monkeypatch.setenv("GOLDENMATCH_AUTOCONFIG_MEMORY", "0")
    cols = json.loads((CONFORMANCE / f"{ds_id}.json").read_text(encoding="utf-8"))["columns"]
    df = pl.DataFrame(cols, schema={c: pl.Utf8 for c in cols})
    native = _legacy_auto_configure_v0(df).model_dump_json()
    assert counted["domain_extract_columns"] >= 1
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    pure = _legacy_auto_configure_v0(df).model_dump_json()
    assert native == pure
