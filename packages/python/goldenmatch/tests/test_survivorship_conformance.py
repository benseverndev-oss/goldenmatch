"""Every Python survivorship path against the conformance corpus.

The corpus (``survivorship-core/tests/fixtures/survivorship_corpus.json``) is emitted
from ``merge_field`` by ``scripts/emit_survivorship_corpus.py``: one field of one
cluster per case, with the value, confidence and winning member ``merge_field``
chooses. Each case runs here as a one-cluster frame through:

- ``slow``: ``build_golden_records_batch`` with a field rule, the per-cluster
  ``merge_field`` path. Checks the frame plumbing (sources, dates, quality
  weights, pair-score remapping) delivers what ``merge_field`` expects.
- ``polars_native``: ``build_golden_records_batch`` with only a default strategy,
  the columnar fast path (``most_complete`` / ``first_non_null`` without quality
  weights; other cases are not eligible and are skipped).
- ``polars_df``: ``build_golden_records_df``, the same fast path in the columnar
  form the pipeline's golden stage calls. It returns no winning member, so only
  value and confidence are compared (the frame's one user column makes
  ``__golden_confidence__`` that field's confidence).
- ``fused``: ``run_golden_fused_arrow``, the Rust ``golden_fused`` kernel.
- ``merge_field_python`` / ``merge_field_native``: ``merge_field`` itself, called
  as the emitter calls it, with ``GOLDENMATCH_NATIVE=0`` (the Python strategies,
  the reference) and with the kernel (survivorship-core through
  ``survivorship_decide_values``, or ``survivorship_decide`` on an older wheel,
  counted so a silent fallback cannot pass).

A path that differs from the reference on a case must list that case in
``KNOWN`` with the reason. The comparison is exact in both directions: a new
divergence fails, and so does a listed one that has stopped diverging, so the
lists only ever shrink (step 4's later PRs fix toward ``merge_field``).
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[4]
CORPUS = REPO / "packages/rust/extensions/survivorship-core/tests/fixtures/survivorship_corpus.json"
EMITTER = REPO / "packages/python/goldenmatch/scripts/emit_survivorship_corpus.py"

pl = pytest.importorskip("polars")

# path -> {case id: why it differs}. Filled from the first run of this test; each
# entry is a real divergence from merge_field, to be fixed in step 4.
KNOWN: dict[str, dict[int, str]] = {
    "slow": {},
    # The polars fast path (_build_golden_records_polars_native) used to score a
    # unique longest value 0.7 where merge_field gives 1.0 (9 cases); step 4 D3
    # fixed it, so it now matches every case.
    "polars_native": {},
    "polars_df": {},
    "fused": {},
    "merge_field_python": {},
    "merge_field_native": {},
}


def _cases() -> list[dict[str, Any]]:
    return json.loads(CORPUS.read_text(encoding="utf-8"))["cases"]


def _frame(case: dict[str, Any]) -> Any:
    n = len(case["values"])
    cols: dict[str, Any] = {
        "__cluster_id__": [1] * n,
        "__row_id__": list(range(n)),
        "v": case["values"],
        "__source__": case["sources"],
    }
    if "dates" in case:
        cols["d"] = [None if d is None else dt.date.fromisoformat(d) for d in case["dates"]]
    return pl.DataFrame(cols, schema_overrides={"v": pl.String})


def _rules(case: dict[str, Any], *, field_rule: bool) -> Any:
    from goldenmatch.config.schemas import GoldenFieldRule, GoldenRulesConfig

    if not field_rule:
        return GoldenRulesConfig(default_strategy=case["strategy"])
    extra: dict[str, Any] = {}
    if "source_priority" in case:
        extra["source_priority"] = list(case["source_priority"])
    if case["strategy"] == "most_recent":
        extra["date_column"] = "d"
    rule = GoldenFieldRule(strategy=case["strategy"], **extra)
    # The date column is merged too; give it a strategy that never raises.
    return GoldenRulesConfig(default_strategy="first_non_null", field_rules={"v": rule})


def _side(case: dict[str, Any]) -> tuple[Any, Any]:
    quality = None
    if "quality_weights" in case:
        quality = {(i, "v"): w for i, w in enumerate(case["quality_weights"])}
    pairs = None
    if "pair_scores" in case:
        pairs = {1: {(a, b): s for a, b, s in case["pair_scores"]}}
    return quality, pairs


def _field(records: list[dict[str, Any]]) -> dict[str, Any]:
    assert len(records) == 1, records
    f = records[0]["v"]
    return {"value": f["value"], "confidence": f["confidence"], "source_index": f["source_row_id"]}


def _run(path: str, case: dict[str, Any]) -> dict[str, Any] | None:
    """The field ``path`` produces for ``case``, or ``None`` when it does not apply."""
    from goldenmatch.core.golden import _polars_native_eligible, build_golden_records_batch

    quality, pairs = _side(case)
    if path == "slow":
        return _field(build_golden_records_batch(
            _frame(case), _rules(case, field_rule=True), quality_scores=quality,
            cluster_pair_scores=pairs, provenance=True,
        ))
    if path == "polars_native":
        rules = _rules(case, field_rule=False)
        if not _polars_native_eligible(rules, quality):
            return None
        return _field(build_golden_records_batch(_frame(case), rules, provenance=True))
    if path == "polars_df":
        from goldenmatch.core.golden import build_golden_records_df

        rules = _rules(case, field_rule=False)
        if not _polars_native_eligible(rules, quality):
            return None
        out = build_golden_records_df(_frame(case).drop("d", strict=False), rules)
        row = out.row(0, named=True)
        return {
            "value": row["v"],
            "confidence": row["__golden_confidence__"],
            # Not reported by this builder: compare value and confidence only.
            "source_index": case["expected"]["source_index"],
        }
    if path == "fused":
        from goldenmatch.core.golden_fused import run_golden_fused_arrow

        out = run_golden_fused_arrow(
            _frame(case), _rules(case, field_rule=True), quality_scores=quality,
            cluster_pair_scores=pairs, provenance=True,
        )
        if not isinstance(out, tuple):
            return None
        return _field(out[1])
    raise AssertionError(path)


def _same(got: dict[str, Any], want: dict[str, Any]) -> bool:
    return (
        got["value"] == want["value"]
        and got["source_index"] == want["source_index"]
        and math.isclose(got["confidence"], want["confidence"], rel_tol=0, abs_tol=1e-12)
    )


def _emitter() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("_emit_survivorship_corpus", EMITTER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_corpus_is_fresh() -> None:
    """The committed corpus is what merge_field gives today."""
    r = subprocess.run([sys.executable, str(EMITTER), "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


PATHS = ["slow", "polars_native", "polars_df", "fused", "merge_field_python", "merge_field_native"]


@pytest.mark.parametrize("path", PATHS)
def test_path_matches_merge_field(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if path == "fused":
        from goldenmatch.core.golden_fused import _native_golden_symbol

        if _native_golden_symbol() is None:
            pytest.skip("golden_fused kernel not in this goldenmatch-native build")
    kernel_calls = [0]
    if path == "merge_field_python":
        monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    if path == "merge_field_native":
        from goldenmatch.core._native_loader import native_enabled, native_module

        if os.environ.get("GOLDENMATCH_NATIVE") == "0" or not native_enabled("survivorship"):
            pytest.skip("survivorship_decide not in this goldenmatch-native build")
        mod = native_module()
        for name in ("survivorship_decide", "survivorship_decide_values"):
            real = getattr(mod, name, None)
            if real is None:
                continue

            def counted(*args: Any, _real: Any = real) -> Any:
                kernel_calls[0] += 1
                return _real(*args)

            monkeypatch.setattr(mod, name, counted)
        # merge_field binds the kernel once; drop that so it binds the counter.
        import goldenmatch.core.golden as golden_mod

        monkeypatch.setattr(golden_mod, "_NATIVE_SURVIVORSHIP", None)
    emit = _emitter() if path.startswith("merge_field_") else None
    ran = 0
    diverged: dict[int, str] = {}
    for case in _cases():
        got = emit.expected(case) if emit is not None else _run(path, case)
        if got is None:
            continue
        ran += 1
        if not _same(got, case["expected"]):
            diverged[case["id"]] = f"{case['strategy']}: got {got}, want {case['expected']}"
    assert ran > 0, f"{path} ran no cases: the harness measured nothing"
    if path == "merge_field_native":
        # The kernel answers the early-outs too, so every case reaches it: one
        # call each, none skipped and none repeated.
        assert kernel_calls[0] == ran, f"kernel ran {kernel_calls[0]} times for {ran} cases"
    known = KNOWN[path]
    new = {k: v for k, v in diverged.items() if k not in known}
    fixed = sorted(set(known) - set(diverged))
    assert not new, f"{path}: {len(new)} new divergence(s):\n" + "\n".join(
        f"  {k}: {v}" for k, v in sorted(new.items())
    )
    assert not fixed, f"{path}: now matches on {fixed}; drop them from KNOWN"


@pytest.mark.parametrize("v2", [True, False], ids=["v2_loaded", "v2_hidden"])
def test_default_route_for_zero_config_rules(v2: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Step 4 D3: the default golden route for the zero-config rules (default
    strategy only, no quality scores) asks the kernel when golden_fused_v2 is
    loaded, and the polars columnar path otherwise. Either way every eligible
    corpus case matches merge_field. Counting the kernel calls is what makes
    this fail if the route bypasses the owner (or, with v2 hidden, takes the
    slower old-wheel kernel ahead of the polars path)."""
    import goldenmatch.core.golden as golden_mod
    import goldenmatch.core.golden_fused as gf
    from goldenmatch.core.golden import _polars_native_eligible
    from goldenmatch.core.pipeline import _golden_from_multi_df

    real_lookup = gf._native_golden_symbol
    if real_lookup("golden_fused_v2") is None:
        pytest.skip("goldenmatch-native without golden_fused_v2 (< 0.5.0)")
    monkeypatch.delenv("GOLDENMATCH_GOLDEN_FUSED", raising=False)
    monkeypatch.delenv("GOLDENMATCH_FRAME", raising=False)
    kernel = [0]

    def lookup(name: str = "golden_fused") -> Any:
        if name == "golden_fused_v2" and not v2:
            return None
        fn = real_lookup(name)

        def counted(*a: Any, **k: Any) -> Any:
            kernel[0] += 1
            return fn(*a, **k)

        return counted

    monkeypatch.setattr(gf, "_native_golden_symbol", lookup)
    columnar = [0]
    real_df = golden_mod.build_golden_records_df

    def counted_df(*a: Any, **k: Any) -> Any:
        columnar[0] += 1
        return real_df(*a, **k)

    import goldenmatch.core.pipeline as pipeline_mod

    monkeypatch.setattr(pipeline_mod, "build_golden_records_df", counted_df)
    ran = 0
    diverged: dict[int, str] = {}
    for case in _cases():
        rules = _rules(case, field_rule=False)
        if not _polars_native_eligible(rules, None) or "quality_weights" in case:
            continue
        ran += 1
        out, used = _golden_from_multi_df(
            _frame(case).drop("d", strict=False), rules, None, provenance_on=False
        )
        assert used is v2, case["id"]
        row = out.row(0, named=True)
        got = {
            "value": row["v"],
            "confidence": row["__golden_confidence__"],
            "source_index": case["expected"]["source_index"],
        }
        if not _same(got, case["expected"]):
            diverged[case["id"]] = f"{case['strategy']}: got {got}, want {case['expected']}"
    assert ran > 0, "no zero-config corpus case ran: the harness measured nothing"
    if v2:
        assert (kernel[0], columnar[0]) == (ran, 0), (kernel[0], columnar[0], ran)
    else:
        assert (kernel[0], columnar[0]) == (0, ran), (kernel[0], columnar[0], ran)
    assert not diverged, "\n".join(f"  {k}: {v}" for k, v in sorted(diverged.items()))
