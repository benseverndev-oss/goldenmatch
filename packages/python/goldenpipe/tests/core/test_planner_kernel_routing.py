"""The planner's runtime path reaches goldenpipe-core, and agrees with its Python fallback.

``test_planner_parity.py`` holds the Python planner and the wheel each to the core's
golden vectors. This file covers the routing on top: ``Resolver.resolve``,
``Router.apply``, the built-in decisions and the auto-config planner call the kernel
when it is present, and on random inputs give exactly what the Python fallback gives
(the same order, the same error with the same message, the same plan).
"""
from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

import pytest
from goldenpipe import decisions as dec
from goldenpipe.autoconfig_planner import (
    ComplexityProfile,
    PipePlan,
    PipeProfile,
    PlannerInput,
    apply_scale_hints,
    band_of,
    plan_pipeline,
)
from goldenpipe.autoconfig_planner import PlannedStage as PlanStage
from goldenpipe.core import _native_loader as NL
from goldenpipe.core import _planner_kernel as PK
from goldenpipe.engine.registry import StageRegistry
from goldenpipe.engine.resolver import PlannedStage, Resolver
from goldenpipe.engine.router import Router
from goldenpipe.models.config import PipelineConfig, StageSpec
from goldenpipe.models.context import Decision, PipeContext
from goldenpipe.models.stage import StageInfo

pytestmark = pytest.mark.skipif(
    not (NL.native_enabled("planner") and hasattr(NL.native_module(), "resolve_json")),
    reason="goldenpipe native planner not built (CI: goldenpipe_native lane)",
)

ARTIFACTS = ["df", "a", "b", "c"]


class _Stage:
    def __init__(self, info: StageInfo) -> None:
        self.info = info


class _Registry(StageRegistry):
    """A real registry keyed explicitly (``key`` may differ from ``info.name``)."""

    def __init__(self, infos: dict[str, StageInfo]) -> None:
        super().__init__()
        self._stages = {k: _Stage(i) for k, i in infos.items()}


def _random_case(rng: random.Random) -> tuple[PipelineConfig, _Registry]:
    keys = [f"s{i}" for i in range(rng.randint(1, 5))]
    infos = {
        k: StageInfo(
            name=k,
            produces=rng.sample(ARTIFACTS[1:], rng.randint(0, 2)),
            consumes=rng.sample(ARTIFACTS, rng.randint(0, 2)),
        )
        for k in keys
    }
    if rng.random() < 0.5:
        infos["load"] = StageInfo(name="load", produces=["df"], consumes=[])
    stages: list[StageSpec | str] = []
    for _ in range(rng.randint(1, 5)):
        use = rng.choice(keys)
        if rng.random() < 0.3:
            stages.append(use)
            continue
        stages.append(StageSpec(
            use=use,
            name=rng.choice([None, None, f"n{rng.randint(0, 2)}"]),
            needs=rng.sample(keys, rng.randint(0, 1)) if rng.random() < 0.3 else [],
            on_error=rng.choice(["continue", "abort"]),
            config={"k": rng.randint(0, 3)} if rng.random() < 0.3 else {},
        ))
    return PipelineConfig(pipeline="p", stages=stages), _Registry(infos)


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


def test_resolve_matches_python_on_random_pipelines(kernel_calls: list[str]) -> None:
    rng = random.Random(7)
    errors = 0
    for _ in range(400):
        config, reg = _random_case(rng)
        native = _outcome(lambda: [(p.name, p.spec.use) for p in Resolver.resolve(config, reg).stages])
        with PK.pure_python():
            python = _outcome(lambda: [(p.name, p.spec.use) for p in Resolver.resolve(config, reg).stages])
        assert native == python, (config, reg.list_all())
        errors += native[0] == "err"
    assert kernel_calls.count("resolve_json") >= 300, "the default path must reach the kernel"
    assert 40 < errors < 360, "the generator must exercise both plans and planner errors"


def _remaining(rng: random.Random) -> list[PlannedStage]:
    names = ["goldencheck.scan", "goldenflow.transform", "goldenmatch.dedupe", "x"]
    return [
        PlannedStage(name=n, stage=None, spec=StageSpec(use=n))
        for n in rng.sample(names, rng.randint(0, 4))
    ]


def test_router_matches_python(kernel_calls: list[str]) -> None:
    rng = random.Random(11)
    reg = _Registry({n: StageInfo(name=n, produces=[], consumes=[]) for n in ["ins1", "ins2"]})
    for _ in range(300):
        remaining = _remaining(rng)
        pool = [p.name for p in remaining] + ["nope"]
        decision = Decision(
            skip=rng.sample(pool, rng.randint(0, min(2, len(pool)))),
            abort=rng.random() < 0.15,
            insert=rng.sample(["ins1", "ins2"], rng.randint(0, 2)),
            reason=rng.choice(["", "why"]),
        )
        ctx_k, ctx_p = PipeContext(), PipeContext()
        out_k = Router.apply(decision, list(remaining), ctx_k, reg)
        with PK.pure_python():
            out_p = Router.apply(decision, list(remaining), ctx_p, reg)
        assert [(p.name, p.spec.use) for p in out_k] == [(p.name, p.spec.use) for p in out_p]
        assert ctx_k.reasoning == ctx_p.reasoning
        kept = [p for p in out_k if p.name in {r.name for r in remaining}]
        assert all(any(p is r for r in remaining) for p in kept), "kept stages are the caller's own"
    assert kernel_calls.count("apply_decision_json") == 300


def test_builtin_decisions_match_python(kernel_calls: list[str]) -> None:
    rng = random.Random(3)
    for _ in range(200):
        artifacts = {}
        if rng.random() < 0.8:
            artifacts["findings"] = [
                {"severity": rng.choice(["critical", "warning", "info"]),
                 "check": rng.choice(["pii_detection", "nulls", "format"])}
                for _ in range(rng.randint(0, 3))
            ]
        metadata = {"input_rows": rng.randint(0, 3)} if rng.random() < 0.8 else {}
        ctx = PipeContext(artifacts=artifacts, metadata=metadata)
        for fn in (dec.severity_gate, dec.pii_router, dec.row_count_gate):
            got = fn(ctx)
            with PK.pure_python():
                want = fn(ctx)
            assert got == want, (fn.__name__, artifacts, metadata)
    assert kernel_calls.count("evaluate_builtin_json") == 600


def test_autoconfig_planner_matches_python(kernel_calls: list[str]) -> None:
    rng = random.Random(5)
    for _ in range(200):
        runtime = PipeProfile(
            n_rows=rng.choice([0, 1, 50, 10_000, 999_999, 1_000_000, 3_000_000]),
            n_cols=rng.randint(0, 6),
            column_names=tuple(f"c{i}" for i in range(rng.randint(0, 3))),
            dtypes=tuple(rng.choice(["str", "i64", "f64"]) for _ in range(rng.randint(0, 3))),
            inferred_domain=rng.choice([None, "people", "product"]),
            domain_confidence=rng.random(),
        )
        complexity = ComplexityProfile(
            max_null_density=rng.random(), mean_null_density=rng.random() / 2,
        )
        inp = PlannerInput(runtime=runtime, complexity=complexity)
        got = plan_pipeline(inp)
        with PK.pure_python():
            want = plan_pipeline(inp)
        assert got == want
        hinted = apply_scale_hints(got, runtime)
        with PK.pure_python():
            assert hinted == apply_scale_hints(got, runtime)
        c = rng.choice([rng.random(), 0.0, 0.4, 0.7, 1.0])
        assert band_of(c) == _band_python(c)
    assert kernel_calls.count("plan_pipeline_json") == 200
    assert kernel_calls.count("apply_scale_hints_json") == 200
    assert kernel_calls.count("band_of_json") == 200


def _band_python(c: float) -> str:
    with PK.pure_python():
        return band_of(c)


def test_custom_rules_stay_in_python(kernel_calls: list[str]) -> None:
    plan = PipePlan(stages=(PlanStage("x", {}),), rule_name="mine", confidence=1.0, evidence={})
    from goldenpipe.autoconfig_planner import PipePlannerRule

    rule = PipePlannerRule(rule_name="mine", predicate=lambda _inp: True, action=lambda _inp: plan)
    inp = PlannerInput(
        runtime=PipeProfile(1, 1, ("a",), ("str",), None, 0.0),
        complexity=ComplexityProfile(0.0, 0.0),
    )
    assert plan_pipeline(inp, rules=[rule]) is plan
    assert "plan_pipeline_json" not in kernel_calls


def test_native_off_never_calls_the_kernel(
    kernel_calls: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOLDENPIPE_NATIVE", "0")
    config, reg = _random_case(random.Random(1))
    _outcome(lambda: Resolver.resolve(config, reg))
    dec.row_count_gate(PipeContext(metadata={"input_rows": 0}))
    assert kernel_calls == []
