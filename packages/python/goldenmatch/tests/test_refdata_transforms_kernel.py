"""``legal_form_strip`` / ``address_normalize``: one owner in transforms-core (AC-4).

The golden vectors (``transforms-core/tests/fixtures/refdata_transforms_golden.json``)
are what the PURE PYTHON fallback returns; Rust replays them in
``transforms-core/tests/refdata_golden.rs`` and TS through score-wasm and its own
fallback. Here: the fallback still produces them, the kernel (when the wheel
carries it) produces them through both entry points, the routed public functions
really call the kernel (counted), and the column path is one kernel call per
transform with output identical to per-value ``apply_transforms``.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[4]
_GOLDEN = _ROOT / "packages/rust/extensions/transforms-core/tests/fixtures/refdata_transforms_golden.json"
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "emit_refdata_transforms.py"


def _golden() -> dict:
    return json.loads(_GOLDEN.read_text(encoding="utf-8"))


def _has_kernel() -> bool:
    from goldenmatch.core import _native_loader as nl

    return nl._native is not None and hasattr(nl._native, "refdata_transform_batch")


needs_kernel = pytest.mark.skipif(not _has_kernel(), reason="native wheel predates refdata_transform")


def test_fallback_reproduces_the_golden_vectors(monkeypatch):
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    from goldenmatch.refdata.addresses import normalize_address, normalize_address_fallback
    from goldenmatch.refdata.business import strip_legal_form, strip_legal_form_fallback

    fns = {
        "legal_form_strip": (strip_legal_form_fallback, strip_legal_form),
        "address_normalize": (normalize_address_fallback, normalize_address),
    }
    cases = _golden()["cases"]
    assert len(cases) > 1500
    for c in cases:
        fallback, routed = fns[c["transform"]]
        assert fallback(c["input"]) == c["expected"], c
        assert routed(c["input"]) == c["expected"], c


@needs_kernel
def test_kernel_reproduces_the_golden_vectors():
    from goldenmatch.core import _native_loader as nl

    nm = nl._native
    cases = _golden()["cases"]
    for name in ("legal_form_strip", "address_normalize"):
        mine = [c for c in cases if c["transform"] == name]
        got = nm.refdata_transform_batch([c["input"] for c in mine], name)
        assert got == [c["expected"] for c in mine]
        for c in mine:
            if c["input"] is not None:
                assert nm.refdata_transform(c["input"], name) == c["expected"], c


@needs_kernel
def test_public_functions_route_to_the_kernel(monkeypatch):
    monkeypatch.delenv("GOLDENMATCH_NATIVE", raising=False)
    from goldenmatch.core import _native_loader as nl
    from goldenmatch.refdata import normalize_address, strip_legal_form

    nl.reset_native_dispatch_log()
    assert strip_legal_form("Acme Holdings, Inc.") == "Acme"
    assert normalize_address("100 Maple Drive #5") == "100 maple dr apt 5"
    assert strip_legal_form(None) is None
    assert nl.native_dispatch_report()["refdata_transforms"] == {"native": 2, "fallback": 0}

    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    nl.reset_native_dispatch_log()
    assert strip_legal_form("Acme Holdings, Inc.") == "Acme"
    assert nl.native_dispatch_report()["refdata_transforms"] == {"native": 0, "fallback": 1}


@pytest.mark.parametrize("native", ["auto", "0"])
def test_column_path_is_one_call_per_transform_and_identical(monkeypatch, native):
    import pyarrow as pa
    from goldenmatch.core import _native_loader as nl
    from goldenmatch.core.arrow_derive import transformed_column
    from goldenmatch.utils.transforms import apply_transforms

    monkeypatch.setenv("GOLDENMATCH_NATIVE", native)
    cases = _golden()["cases"]
    for name in ("legal_form_strip", "address_normalize"):
        values = [c["input"] for c in cases if c["transform"] == name]
        chain = [name, "lowercase", "strip"]
        nl.reset_native_dispatch_log()
        got = transformed_column(pa.array(values, type=pa.large_string()), chain).to_pylist()
        report = nl.native_dispatch_report()["refdata_transforms"]
        if native == "auto" and _has_kernel():
            assert report == {"native": 1, "fallback": 0}
        else:
            assert report["native"] == 0
        monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
        want = [None if v is None else apply_transforms(v, chain) for v in values]
        monkeypatch.setenv("GOLDENMATCH_NATIVE", native)
        assert got == want


def test_spark_jvm_mirror_lists_the_refdata_transforms():
    from goldenmatch.spark.jvm import jvm_supports_transform

    assert jvm_supports_transform("legal_form_strip")
    assert jvm_supports_transform("address_normalize")


def test_generated_data_and_vectors_are_fresh():
    spec = importlib.util.spec_from_file_location("emit_refdata_transforms", _SCRIPT)
    assert spec is not None and spec.loader is not None
    gen = importlib.util.module_from_spec(spec)
    sys.modules["emit_refdata_transforms"] = gen
    spec.loader.exec_module(gen)
    assert gen.main(["--check"]) == 0, "re-run scripts/emit_refdata_transforms.py"
