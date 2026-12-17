"""M3: the controller's decisions through ``autoconfig-core`` == the pure-Python reference.

``HeuristicRefitPolicy.propose`` (``DEFAULT_RULES`` and their guards), the
controller's per-iteration stop check, ``pick_committed`` and the health rollup
are owned by the Rust core (``autoconfig-core/src/refit``) and routed through
the native wheel; the Python code is the fallback behind ``GOLDENMATCH_NATIVE=0``.

Each test runs seeded random signal histories (``scripts/emit_refit_core_vectors.py``,
biased toward each rule's trigger edges) through BOTH paths and requires the
same observable outcome: the next config, the recorded decision, the policy's
oscillation key, the rules marked fired and the lazy indicators measured. A
call counter on the kernel makes each test fail if the core were bypassed.
``test_refit_vectors_are_fresh`` keeps the committed golden vectors (replayed
by ``autoconfig-core/tests/refit_golden.rs``) in step with the Python reference.
"""
from __future__ import annotations

import dataclasses
import importlib.util
import random
import sys
import warnings
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "emit_refit_core_vectors.py"
_spec = importlib.util.spec_from_file_location("emit_refit_core_vectors", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gen = importlib.util.module_from_spec(_spec)
sys.modules["emit_refit_core_vectors"] = gen
_spec.loader.exec_module(gen)

from goldenmatch.core import autoconfig_refit_core as arc  # noqa: E402
from goldenmatch.core._native_loader import native_module  # noqa: E402

_N_CASES = 1500


def _native_or_skip():
    nm = native_module()
    if nm is None or not hasattr(nm, "autoconfig_decide_refit"):
        pytest.skip("native wheel without the M3 refit kernels")
    return nm


@pytest.fixture
def counted(monkeypatch):
    """Force the native path and count every core call by symbol."""
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
    nm = _native_or_skip()
    calls: dict[str, int] = {}
    real = arc._kernel

    def _counting(symbol):
        fn = real(symbol)
        assert fn is not None, f"{symbol} not routed under GOLDENMATCH_NATIVE=auto"

        def _wrapped(payload):
            calls[symbol] = calls.get(symbol, 0) + 1
            return fn(payload)

        return _wrapped

    monkeypatch.setattr(arc, "_kernel", _counting)
    assert nm is not None
    return calls


def _run_core(case, last_fire=None):
    policy, profile, config, history, ctx = gen.build(case)
    policy._last_fire = last_fire
    new = policy.propose(profile, config, history, ctx=ctx)
    return gen.observe(new, policy, history, ctx)


def _cases(n, seed):
    rng = random.Random(seed)
    return [gen.random_case(rng) for _ in range(n)]


def test_refit_core_equals_python_on_random_histories(counted):
    warnings.simplefilter("ignore")
    fired: dict[str, int] = {}
    refusals = 0
    for i, case in enumerate(_cases(_N_CASES, 20261217)):
        pure = gen.run_pure(case)
        before = counted.get("autoconfig_decide_refit", 0)
        core = _run_core(case)
        n_calls = counted.get("autoconfig_decide_refit", 0) - before
        # More round-trips than indicators measured = the host's config model
        # refused an edit (a repeated field in a probabilistic swap) and the
        # core moved on to the next rule, as Python does.
        refusals += n_calls - 1 - len(core["measured"] or []) > 0
        assert core == pure, f"case {i} diverged:\n python={pure}\n core  ={core}"
        name = (pure["decision"] or {}).get("rule_name", "satisfied")
        fired[name] = fired.get(name, 0) + 1
        # Re-run with the policy's previous fire set to this one: the #127
        # oscillation guard must skip it identically on both paths.
        if pure["last_fire"]:
            lf = tuple(pure["last_fire"])
            assert _run_core(case, lf) == gen.run_pure(case, lf), f"case {i} (oscillation)"
    assert counted.get("autoconfig_decide_refit", 0) >= _N_CASES
    assert refusals > 0, "no case exercised the refused-edit round-trip"
    # Every rule in the table fired somewhere in the sweep, so none of them is
    # compared only on its "abstain" branch.
    from goldenmatch.core.autoconfig_rules import DEFAULT_RULES

    names = {r.__name__.removeprefix("rule_") for r in DEFAULT_RULES}
    missing = names - set(fired)
    assert not missing, f"rules never fired in the sweep: {sorted(missing)}; counts={fired}"


def test_lazy_indicators_are_measured_only_when_a_rule_reaches_them(counted):
    """The core asks for `full_pop_matchkey_hits` / `cross_blocking_overlap`
    with a `need` round-trip; the host measures exactly what the Python rules
    would have measured, no more (they scan the frame)."""
    warnings.simplefilter("ignore")
    asked = 0
    for case in _cases(600, 7):
        pure = gen.run_pure(case)
        core = _run_core(case)
        assert core["measured"] == pure["measured"]
        asked += len(pure["measured"] or [])
    assert asked > 0, "no case reached a lazy indicator; the sweep is too narrow"


def test_stop_check_and_health_equal_python(counted):
    from goldenmatch.core.autoconfig_history import HistoryEntry, PolicyDecision, RunHistory

    warnings.simplefilter("ignore")
    rng = random.Random(11)
    seen: set = set()
    for _ in range(800):
        case = gen.random_case(rng)
        cols = case["cols"]
        profiles = [gen.random_profile(rng, cols) for _ in range(rng.randint(1, 5))]
        cfgs = [case["config"], gen.random_config(rng, cols)]
        history = RunHistory()
        for i, p in enumerate(profiles):
            # Repeat profiles / configs so CONVERGED and OSCILLATING are reachable.
            if i and rng.random() < 0.4:
                p = profiles[i - 1]
            d = None
            if i < len(profiles) - 1 and rng.random() < 0.6:
                d = PolicyDecision(rule_name=rng.choice(gen.RULE_NAMES), rationale="r", config_diff={})
            history.entries.append(HistoryEntry(
                iteration=i, config=rng.choice(cfgs), profile=p,
                decision=d, error=None, wall_clock_ms=0,
            ))
        iteration = len(profiles) - 1 if rng.random() < 0.7 else 0
        eps = rng.choice([0.0, 0.01, 0.5])
        got = arc.core_stop_check(history, iteration, eps)
        want = _pure_stop(history, iteration, eps)
        assert got == want
        seen.add(want)
        for p in profiles:
            assert arc.core_profile_health(p) == p.health()
    assert {None} < seen and len(seen) >= 3, seen
    assert counted.get("autoconfig_decide_stop", 0) >= 800
    assert counted.get("autoconfig_profile_health", 0) >= 800


def _pure_stop(history, iteration, eps):
    """The controller's stop block (autoconfig_controller.run), verbatim."""
    from goldenmatch.core.complexity_profile import HealthVerdict, StopReason

    profile_n = history.entries[-1].profile
    if profile_n.health() == HealthVerdict.GREEN:
        sp, bp = profile_n.scoring, profile_n.blocking
        n = profile_n.data.n_rows
        tight = (
            iteration == 0 and sp.mass_above_threshold >= 1.0
            and sp.candidates_compared > 0 and n > 0
            and sp.candidates_compared < n * 0.5 and bp.reduction_ratio > 0.995
        )
        if not tight:
            return StopReason.GREEN
    if history.profile_distance_to_prev() < eps:
        prev = history.entries[-2] if len(history.entries) >= 2 else None
        if prev is None or prev.decision is None:
            return StopReason.CONVERGED
    if history.is_oscillating():
        return StopReason.OSCILLATING
    return None


def test_pick_committed_equals_python(counted):
    from goldenmatch.core.autoconfig_history import ErrorRecord, HistoryEntry, RunHistory
    from goldenmatch.core.autoconfig_rules import precision_anchor_would_fire

    warnings.simplefilter("ignore")
    rng = random.Random(23)
    for _ in range(800):
        case = gen.random_case(rng)
        cols = case["cols"]
        history = RunHistory()
        for i in range(rng.randint(1, 6)):
            p = gen.random_profile(rng, cols)
            if rng.random() < 0.3:
                p = dataclasses.replace(
                    p, cluster=dataclasses.replace(p.cluster, n_clusters=p.data.n_rows),
                )
            history.entries.append(HistoryEntry(
                iteration=i - 1, config=gen.random_config(rng, cols), profile=p,
                decision=None,
                error=ErrorRecord("X", "tb") if rng.random() < 0.15 else None,
                wall_clock_ms=0,
            ))
        floor = rng.choice([None, 0.9, 0.5])
        zl = rng.random() < 0.5
        demote = rng.random() < 0.5
        ctx = None
        if case["ctx"] is not None:
            c = case["ctx"]
            ctx = gen.make_ctx(c["priors"], c["sparse"], c["n_true"], c["cols"])
        def _suspect(e, ctx=ctx):
            return precision_anchor_would_fire(e.config, e.profile, ctx)

        # The controller's tag: the core evaluates the detector itself.
        _suspect.precision_anchor_ctx = (ctx,)
        kernel = arc._kernel
        arc._kernel = lambda _s: None  # the pure-Python reference
        try:
            want = history.pick_committed(
                precision_collapse_floor=floor, use_zero_label_confidence=zl,
                demote_suspect=_suspect if demote else None,
            )
        finally:
            arc._kernel = kernel
        got = history.pick_committed(
            precision_collapse_floor=floor, use_zero_label_confidence=zl,
            demote_suspect=_suspect if demote else None,
        )
        assert got is want
    assert counted.get("autoconfig_pick_committed", 0) >= 800


def test_refit_vectors_are_fresh():
    """`autoconfig-core/golden/refit_vectors.json` is what the pure Python
    reference decides today (the Rust replay is only as good as this)."""
    import os

    saved = os.environ.get("GOLDENMATCH_NATIVE")
    try:
        assert gen.main(["--check"]) == 0, (
            "refit vectors are stale: run "
            "`uv run --no-sync python packages/python/goldenmatch/scripts/emit_refit_core_vectors.py`"
        )
    finally:
        if saved is None:
            os.environ.pop("GOLDENMATCH_NATIVE", None)
        else:
            os.environ["GOLDENMATCH_NATIVE"] = saved


def test_custom_rule_list_stays_on_the_python_loop(counted):
    """A caller-supplied rule list is not the table the core owns."""
    from goldenmatch.core.autoconfig_policy import HeuristicRefitPolicy
    from goldenmatch.core.autoconfig_rules import DEFAULT_RULES

    warnings.simplefilter("ignore")
    case = _cases(1, 3)[0]
    _p, profile, config, history, ctx = gen.build(case)
    HeuristicRefitPolicy(rules=list(DEFAULT_RULES)[:-1]).propose(profile, config, history, ctx=ctx)
    assert counted.get("autoconfig_decide_refit", 0) == 0
