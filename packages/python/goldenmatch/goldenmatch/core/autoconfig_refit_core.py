"""Route the auto-config controller's decisions through ``autoconfig-core``.

Migration M3 of ``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``:
the refit rules (``DEFAULT_RULES``) and their guards, the per-iteration stop
check and the commit pick are owned by the Rust core
(``autoconfig-core/src/refit``). The controller loop stays here (AC-5): it
samples, runs the pipeline and keeps the wall clock; it asks the core what to
do with what it measured.

Boundary (design doc §3): JSON in, JSON out, nothing bulk. The config crosses
as its ``model_dump(mode="json")`` with each field's ``tf_freqs`` table reduced
to its truthiness (the only thing a rule reads from it). The core never builds
a config: it returns a closed list of edits, applied here with ``model_copy``
exactly as the Python rules apply them, so the config model's validators stay
the single authority on validity.

Every entry point returns :data:`NOT_ROUTED` when the native kernel is off or
the input cannot cross (a non-finite float), and the caller then runs the pure
Python reference (``autoconfig_rules.py`` / ``autoconfig_policy.py`` /
``autoconfig_history.py``), which stays exact behind ``GOLDENMATCH_NATIVE=0``
(D5). ``tests/test_autoconfig_refit_core_parity.py`` holds the two equal.
"""
from __future__ import annotations

import dataclasses
import json
from functools import lru_cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from goldenmatch.core.autoconfig_controller import IndicatorContext
    from goldenmatch.core.autoconfig_history import HistoryEntry, RunHistory
    from goldenmatch.core.complexity_profile import ComplexityProfile


class _NotRouted:
    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return "NOT_ROUTED"


#: Sentinel: the core was not asked; run the pure-Python reference.
NOT_ROUTED: Any = _NotRouted()


def _kernel(symbol: str) -> Any | None:
    from goldenmatch.core._native_loader import native_enabled, native_module

    if not native_enabled("autoconfig", symbol):
        return None
    return getattr(native_module(), symbol, None)


def _dumps(obj: Any) -> str | None:
    """JSON for the core, or None when a value cannot cross (NaN / inf)."""
    try:
        return json.dumps(obj, allow_nan=False)
    except ValueError:
        return None


# ── Serializers ─────────────────────────────────────────────────────────────

def profile_dict(profile: ComplexityProfile) -> dict[str, Any]:
    return dataclasses.asdict(profile)


_TF_EXCLUDE = {"matchkeys": {"__all__": {"fields": {"__all__": {"tf_freqs"}}}}}


def config_dict(cfg: Any) -> dict[str, Any]:
    """``model_dump(mode="json")`` minus the bulk ``tf_freqs`` tables, which
    cross as their truthiness (``any(f.tf_freqs ...)`` is all a rule reads)."""
    exclude: dict[str, Any] = dict(_TF_EXCLUDE)
    if getattr(cfg, "match_settings", None) is not None:
        exclude["match_settings"] = dict(_TF_EXCLUDE)
    data = cfg.model_dump(mode="json", exclude=exclude)
    for mk_out, mk in zip(data.get("matchkeys") or [], cfg.matchkeys or []):
        for f_out, f in zip(mk_out.get("fields") or [], mk.fields or []):
            f_out["tf_freqs"] = bool(f.tf_freqs)
    return data


@lru_cache(maxsize=1)
def _blocking_key_defaults() -> dict[str, Any]:
    from goldenmatch.config.schemas import BlockingKeyConfig

    d = BlockingKeyConfig(fields=["_"]).model_dump(mode="json")
    d.pop("fields", None)
    d.pop("transforms", None)
    return d


def _decision_dict(d: Any) -> dict[str, Any] | None:
    if d is None:
        return None
    return {
        "rule_name": d.rule_name,
        "rationale": d.rationale,
        "predicts": d.predicts,
        "predicts_direction": d.predicts_direction,
    }


def _ctx_dict(ctx: IndicatorContext | None, measured: dict[str, Any]) -> dict[str, Any] | None:
    if ctx is None:
        return None
    df_columns: list[str] | None = None
    if getattr(ctx, "_df", None) is not None:
        from goldenmatch.core.frame import to_frame

        df_columns = list(to_frame(ctx._df).columns)
    sv = ctx.sparsity_verdict
    return {
        "column_priors": {
            c: {"identity_score": p.identity_score, "corruption_score": p.corruption_score}
            for c, p in ctx.column_priors.items()
        },
        "is_sparse": bool(sv.is_sparse),
        "estimated_n_true_pairs": int(sv.estimated_n_true_pairs),
        "df_columns": df_columns,
        "fired": sorted(getattr(ctx, "_fired", set())),
        "full_pop_matchkey_hits": measured["full_pop_matchkey_hits"],
        "cross_blocking_overlap": measured["cross_blocking_overlap"],
    }


# ── Edits ───────────────────────────────────────────────────────────────────

class _EditRefused(Exception):
    """The config model refused an edit (only ``matchkey_type_swap`` can)."""


def _key(blocking: Any, ref: dict[str, Any]) -> Any:
    from goldenmatch.config.schemas import BlockingKeyConfig

    if "keys" in ref:
        return blocking.keys[ref["keys"]]
    if "passes" in ref:
        return (blocking.passes or [])[ref["passes"]]
    new = ref["new"]
    return BlockingKeyConfig(fields=list(new["fields"]), transforms=list(new["transforms"]))


def apply_edits(cfg: Any, edits: list[dict[str, Any]]) -> Any:
    """Apply the core's edits with ``model_copy``, as the Python rules do."""
    from goldenmatch.config.schemas import ClusterConfig, StandardizationConfig
    from goldenmatch.core.config_edits import MatchkeyTypeSwap

    updates: dict[str, Any] = {}
    mks = list(cfg.matchkeys or [])
    for e in edits:
        op = e["op"]
        if op == "blocking":
            b = cfg.blocking
            upd: dict[str, Any] = {}
            if "strategy" in e:
                upd["strategy"] = e["strategy"]
            if "keys" in e:
                upd["keys"] = [_key(b, r) for r in e["keys"]]
            if "passes" in e:
                upd["passes"] = [_key(b, r) for r in e["passes"]]
            updates["blocking"] = b.model_copy(update=upd)
        elif op == "matchkey_threshold":
            i = e["index"]
            mks[i] = mks[i].model_copy(update={"threshold": e["threshold"]})
            updates["matchkeys"] = mks
        elif op == "primary_threshold":
            gm = cfg.get_matchkeys()
            updates["matchkeys"] = [gm[0].model_copy(update={"threshold": e["threshold"]})] + list(gm[1:])
        elif op == "matchkey_fields":
            i = e["index"]
            fields = mks[i].fields
            mks[i] = mks[i].model_copy(update={"fields": [fields[j] for j in e["keep"]]})
            updates["matchkeys"] = mks
        elif op == "field_scorer":
            i = e["index"]
            which = set(e["fields"])
            new_fields = [
                f.model_copy(update={"scorer": e["scorer"]}) if j in which else f
                for j, f in enumerate(mks[i].fields)
            ]
            mks[i] = mks[i].model_copy(update={"fields": new_fields})
            updates["matchkeys"] = mks
        elif op == "drop_matchkeys":
            drop = set(e["indices"])
            mks = [m for j, m in enumerate(mks) if j not in drop]
            updates["matchkeys"] = mks
        elif op == "split_weak_bridges":
            c = cfg.cluster
            updates["cluster"] = (
                ClusterConfig(split_weak_bridges=True)
                if c is None
                else c.model_copy(update={"split_weak_bridges": True})
            )
        elif op == "add_standardization":
            rules = dict(cfg.standardization.rules) if cfg.standardization else {}
            rules[e["column"]] = list(e["rules"])
            updates["standardization"] = StandardizationConfig(rules=rules)
        elif op == "matchkey_type_swap":
            swapped = MatchkeyTypeSwap(
                matchkey=e["name"], target_type=e["target_type"]
            ).apply(cfg)
            if swapped is None:
                raise _EditRefused(e["name"])
            return swapped
        else:  # pragma: no cover - a core newer than this host
            raise ValueError(f"unknown refit edit op {op!r}")
    return cfg.model_copy(update=updates)


# ── decide_refit ────────────────────────────────────────────────────────────

def core_propose(
    policy: Any,
    profile: ComplexityProfile,
    current: Any,
    history: RunHistory,
    ctx: IndicatorContext | None,
) -> Any:
    """``HeuristicRefitPolicy.propose`` through the core. Returns the next
    config, ``None`` (satisfied), or :data:`NOT_ROUTED`."""
    kernel = _kernel("autoconfig_decide_refit")
    if kernel is None:
        return NOT_ROUTED
    from goldenmatch.core.autoconfig_history import PolicyDecision

    measured: dict[str, Any] = {"full_pop_matchkey_hits": {}, "cross_blocking_overlap": []}
    base = {
        "profile": profile_dict(profile),
        "config": config_dict(current),
        "blocking_key_defaults": _blocking_key_defaults(),
        "history": [
            {"profile": profile_dict(e.profile), "decision": _decision_dict(e.decision)}
            for e in history.entries
        ],
        "last_fire": list(policy._last_fire) if policy._last_fire is not None else None,
    }
    skip: list[str] = []
    # Each round-trip either finishes or adds one measurement / one refused
    # rule, so the loop is bounded by (#lazy indicator calls + #rules).
    for _ in range(64):
        payload = _dumps({**base, "ctx": _ctx_dict(ctx, measured), "skip_rules": skip})
        if payload is None:
            return NOT_ROUTED
        out = json.loads(kernel(payload))
        kind = out["kind"]
        if kind == "need":
            assert ctx is not None, "the core asks for indicators only when ctx is set"
            if out["indicator"] == "full_pop_matchkey_hits":
                (col,) = out["args"]
                measured["full_pop_matchkey_hits"][col] = ctx.full_pop_matchkey_hits(col)
            else:
                a, b = out["args"]
                measured["cross_blocking_overlap"].append(
                    {"a": a, "b": b, "value": ctx.cross_blocking_overlap(a, b)}
                )
            continue
        for name in out.get("mark_fired", []):
            if ctx is not None:
                ctx.mark_fired(name)
        if kind == "satisfied":
            return None
        try:
            new_config = apply_edits(current, out["edits"])
        except _EditRefused:
            skip.append(out["rule_name"])
            continue
        decision = PolicyDecision(
            rule_name=out["rule_name"],
            rationale=out["rationale"],
            config_diff=out["config_diff"],
            expand_sample=out.get("expand_sample"),
            targets=tuple(out.get("targets") or ()),
            predicts=out.get("predicts"),
            predicts_direction=out.get("predicts_direction") or "up",
        )
        policy._last_fire = (decision.rule_name, decision.rationale)
        if history.entries:
            history.entries[-1].decision = decision
        return new_config
    raise RuntimeError("autoconfig_decide_refit did not settle")  # pragma: no cover


# ── decide_stop ─────────────────────────────────────────────────────────────

def core_stop_check(history: RunHistory, iteration: int, converge_epsilon: float) -> Any:
    """The controller's GREEN / CONVERGED / OSCILLATING check. Returns a
    ``StopReason``, ``None`` (ask the policy), or :data:`NOT_ROUTED`."""
    kernel = _kernel("autoconfig_decide_stop")
    if kernel is None:
        return NOT_ROUTED
    from goldenmatch.core.complexity_profile import StopReason

    payload = _dumps({
        "iteration": iteration,
        "converge_epsilon": converge_epsilon,
        "entries": [
            {
                "profile": profile_dict(e.profile),
                # RunHistory.is_oscillating's own config identity.
                "config_sig": str(hash(repr(e.config))),
                "rule_name": e.decision.rule_name if e.decision else None,
            }
            for e in history.entries
        ],
    })
    if payload is None:
        return NOT_ROUTED
    stop = json.loads(kernel(payload))["stop"]
    return None if stop is None else StopReason(stop)


# ── pick_committed ──────────────────────────────────────────────────────────

def core_pick_committed(
    history: RunHistory,
    *,
    precision_collapse_floor: float | None,
    use_zero_label_confidence: bool,
    demote_precision_anchor: bool,
    ctx: IndicatorContext | None,
) -> Any:
    """``RunHistory.pick_committed`` (with the #1319 precision-anchor demotion
    when ``demote_precision_anchor``). Returns the entry, ``None``, or
    :data:`NOT_ROUTED`. Called from ``RunHistory.pick_committed`` itself."""
    kernel = _kernel("autoconfig_pick_committed")
    if kernel is None:
        return NOT_ROUTED
    if (precision_collapse_floor is not None
            and not (0.0 <= precision_collapse_floor <= 1.0)):
        return NOT_ROUTED  # the pure path raises the ValueError
    entries: list[HistoryEntry] = history.entries
    payload = _dumps({
        "entries": [
            {
                "iteration": e.iteration,
                "errored": e.error is not None or e.profile is None,
                "profile": profile_dict(e.profile) if e.profile is not None else {},
                "config": config_dict(e.config) if demote_precision_anchor else None,
            }
            for e in entries
        ],
        "precision_collapse_floor": precision_collapse_floor,
        "use_zero_label_confidence": use_zero_label_confidence,
        "demote_precision_anchor": demote_precision_anchor,
        "ctx": _ctx_dict(ctx, {"full_pop_matchkey_hits": {}, "cross_blocking_overlap": []})
        if demote_precision_anchor
        else None,
    })
    if payload is None:
        return NOT_ROUTED
    idx = json.loads(kernel(payload))["index"]
    return None if idx is None else entries[idx]


def core_profile_health(profile: ComplexityProfile) -> Any:
    """``ComplexityProfile.health()`` through the core, or :data:`NOT_ROUTED`."""
    kernel = _kernel("autoconfig_profile_health")
    if kernel is None:
        return NOT_ROUTED
    from goldenmatch.core.complexity_profile import HealthVerdict

    payload = _dumps(profile_dict(profile))
    if payload is None:
        return NOT_ROUTED
    return HealthVerdict(json.loads(kernel(payload))["health"])
