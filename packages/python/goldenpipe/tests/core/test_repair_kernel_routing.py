"""The repair plan's runtime path reaches goldenpipe-core, and agrees with its Python fallback.

``test_planner_parity.py`` holds the Python mirror (``repair.py``, under
``pure_python()``) and the wheel each to the core's golden vectors. This file covers
the routing on top: ``build_repair_plan`` and the host's ``attach_repair_plan`` call
the kernel when it is present, and on random inputs give exactly what the Python
fallback gives. Inputs the kernel's typed structs cannot take (a non-string column,
check or sample) stay in Python and still agree.
"""
from __future__ import annotations

import json
import random
import string
from collections.abc import Callable
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from goldenpipe.core import _native_loader as NL
from goldenpipe.core import _planner_kernel as PK
from goldenpipe.models.context import PipeContext
from goldenpipe.repair import build_repair_plan
from goldenpipe.repair_host import attach_repair_plan

pytestmark = pytest.mark.skipif(
    not (NL.native_enabled("planner") and hasattr(NL.native_module(), "build_repair_plan_json")),
    reason="goldenpipe native planner not built (CI: goldenpipe_native lane)",
)

_VECTORS = (
    Path(__file__).resolve().parents[5]
    / "packages/rust/extensions/goldenpipe-core/tests/vectors/build_repair_plan.json"
)

CHECKS = [
    "encoding_detection", "future_dated", "temporal_order", "stale_data",
    "format_detection", "pattern_consistency", "nulls", "",
]
NAMES = [
    "iban", "npi_id", "cusip", "imei", "ean_code", "isbn", "routing_no", "card",
    "signup_date", "email", "full_name", "phone", "zip", "notes", "Ünïcode",
]
COARSE = ["date", "email", "name", "phone", "zip", "string", "", "unknown"]


def _luhn(rng: random.Random, n: int) -> str:
    digits = [rng.randint(0, 9) for _ in range(n - 1)]
    for check in range(10):
        total, alt = 0, True
        for x in reversed(digits + [check]):
            alt = not alt
            if alt:
                x *= 2
                x -= 9 if x > 9 else 0
            total += x
        if total % 10 == 0:
            return "".join(map(str, digits + [check]))
    raise AssertionError


def _sample(rng: random.Random) -> str:
    up, dg = string.ascii_uppercase, string.digits
    kind = rng.randint(0, 11)
    if kind == 0:
        return "".join(rng.choices(dg, k=rng.choice([8, 9, 10, 12, 13, 15])))
    if kind == 1:  # IBAN-shaped
        return "".join(rng.choices(up, k=2)) + "".join(rng.choices(dg, k=2)) + "".join(
            rng.choices(up + dg, k=rng.randint(11, 30)))
    if kind == 2:  # ISIN-shaped
        return "".join(rng.choices(up, k=2)) + "".join(rng.choices(up + dg, k=9)) + rng.choice(dg)
    if kind == 3:  # SWIFT-shaped
        return "".join(rng.choices(up, k=6)) + "".join(rng.choices(up + dg, k=rng.choice([2, 5])))
    if kind == 4:  # Luhn-valid card, sometimes spaced
        s = _luhn(rng, rng.randint(13, 19))
        return " ".join(s[i:i + 4] for i in range(0, len(s), 4)) if rng.random() < 0.3 else s
    if kind == 5:  # ISBN-10 with X
        return "".join(rng.choices(dg, k=9)) + rng.choice("Xx0")
    if kind == 6:
        return rng.choice(["", "   ", "\t", " ", "é" * rng.randint(1, 12)])
    if kind == 7:  # 9 upper-alnum (CUSIP-shaped)
        return "".join(rng.choices(up + dg, k=9))
    return "".join(rng.choices(string.printable + "éßΩ中", k=rng.randint(0, 25)))


def _random_case(rng: random.Random) -> tuple[list[dict], list[dict]]:
    cols = [
        {"name": rng.choice(NAMES), "coarse_type": rng.choice(COARSE),
         "samples": [_sample(rng) for _ in range(rng.randint(0, 6))]}
        for _ in range(rng.randint(0, 5))
    ]
    if cols and rng.random() < 0.5:  # many samples of one detector shape
        maker = rng.randint(0, 7)
        sub = random.Random(rng.random())
        cols[0]["samples"] = [_sample(_Fixed(sub, maker)) for _ in range(rng.randint(1, 8))]
    pool = [c["name"] for c in cols] + ["absent", None]
    findings: list[dict[str, Any]] = []
    for _ in range(rng.randint(0, 6)):
        f: dict[str, Any] = {"column": rng.choice(pool)}
        if rng.random() < 0.9:
            f["check"] = rng.choice(CHECKS)
        if rng.random() < 0.9:
            f["message"] = rng.choice([
                "", "short", "x" * rng.randint(70, 120), "é中" * rng.randint(30, 50),
                rng.randint(0, 9), None,
            ])
        f["severity"] = rng.choice(["warning", "critical", "info"])
        findings.append(f)
    return findings, cols


class _Fixed(random.Random):
    """A Random whose first ``randint`` (the sample kind) is pinned."""

    def __init__(self, inner: random.Random, kind: int) -> None:
        super().__init__(inner.random())
        self._kind: int | None = kind

    def randint(self, a: int, b: int) -> int:
        if self._kind is not None:
            k, self._kind = self._kind, None
            return k
        return super().randint(a, b)


def _outcome(fn: Callable[[], Any]) -> tuple[Any, ...]:
    try:
        return ("ok", fn())
    except Exception as e:  # noqa: BLE001 - the error class + message ARE the result
        return ("err", type(e).__name__, str(e))


@pytest.fixture
def kernel_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = PK.call

    def spy(symbol: str, payload: Any) -> Any:
        out = real(symbol, payload)
        if out is not PK.UNAVAILABLE:
            calls.append(symbol)
        return out

    monkeypatch.setattr(PK, "call", spy)
    return calls


def test_default_path_reproduces_core_vectors(kernel_calls: list[str]) -> None:
    cases = json.loads(_VECTORS.read_text())
    for i, case in enumerate(cases):
        got = build_repair_plan(case["input"]["findings"], case["input"]["columns"])
        assert got == case["expected"], f"build_repair_plan[{i}]"
    assert kernel_calls.count("build_repair_plan_json") == len(cases)


def test_repair_plan_matches_python_on_random_inputs(kernel_calls: list[str]) -> None:
    rng = random.Random(17)
    nonempty = tagged = 0
    for _ in range(2000):
        findings, cols = _random_case(rng)
        got = build_repair_plan(findings, cols)
        with PK.pure_python():
            want = build_repair_plan(findings, cols)
        assert got == want, (findings, cols)
        nonempty += bool(got["repairs"])
        tagged += any(r["type_tag"] not in ("*",) for r in got["repairs"])
    assert kernel_calls.count("build_repair_plan_json") == 2000, "the default path must reach the kernel"
    assert nonempty > 400 and tagged > 200, "the generator must exercise real plans"


def test_untyped_inputs_stay_in_python(kernel_calls: list[str]) -> None:
    cols = [{"name": "email", "coarse_type": "email", "samples": ["a@b.co"]}]
    cases = [
        ([{"column": 3, "check": "format_detection"}], cols),
        ([{"column": "email", "check": None}], cols),
        ([{"column": "email", "check": "format_detection"}],
         [{"name": "email", "coarse_type": "email", "samples": [1, "a@b.co"]}]),
        ([{"column": "email", "check": "format_detection", "message": "\ud800 lone"}], cols),
    ]
    for findings, columns in cases:
        got = _outcome(lambda: build_repair_plan(findings, columns))  # noqa: B023
        with PK.pure_python():
            assert got == _outcome(lambda: build_repair_plan(findings, columns))  # noqa: B023
    # The lone surrogate crosses (str is JSON-safe) but the kernel rejects it: one
    # call, answered as a parse error, and Python planned it.
    assert kernel_calls.count("build_repair_plan_json") == 1


def test_host_attach_reaches_the_kernel(kernel_calls: list[str]) -> None:
    df = pl.DataFrame({
        "iban": ["GB82WEST12345698765432", "DE89370400440532013000", None],
        "signup_date": ["2020-01-01", "2021-05-05", "2022-02-02"],
    })

    class Ctx:
        def __init__(self, name: str, t: str) -> None:
            self.name, self.inferred_type = name, t

    findings = [
        {"column": "iban", "check": "pattern_consistency", "message": "bad", "severity": "warning"},
        {"column": "signup_date", "check": "future_dated", "message": "late", "severity": "warning"},
    ]
    contexts = [Ctx("iban", "string"), Ctx("signup_date", "date")]
    ctx_k, ctx_p = PipeContext(), PipeContext()
    plan = attach_repair_plan(ctx_k, findings, contexts, df)
    with PK.pure_python():
        attach_repair_plan(ctx_p, findings, contexts, df)
    assert [r["suggested_transforms"] for r in plan["repairs"]] == [["iban_validate"], ["date_validate"]]
    assert ctx_k.artifacts == ctx_p.artifacts and ctx_k.reasoning == ctx_p.reasoning
    assert kernel_calls == ["build_repair_plan_json"]


def test_native_off_never_calls_the_kernel(
    kernel_calls: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOLDENPIPE_NATIVE", "0")
    findings, cols = _random_case(random.Random(2))
    build_repair_plan(findings, cols)
    assert kernel_calls == []
