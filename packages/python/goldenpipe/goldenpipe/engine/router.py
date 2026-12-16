"""Decision router -- apply routing decisions to execution plan."""
from __future__ import annotations

from goldenpipe.engine.registry import StageRegistry
from goldenpipe.engine.resolver import PlannedStage
from goldenpipe.models.config import StageSpec
from goldenpipe.models.context import Decision, PipeContext


class Router:
    """Applies Decision objects to modify the remaining execution plan."""

    @staticmethod
    def apply(
        decision: Decision,
        remaining: list[PlannedStage],
        ctx: PipeContext,
        registry: StageRegistry,
    ) -> list[PlannedStage]:
        routed = _kernel_apply(decision, remaining)
        if routed is not None:
            kept, note = routed
            if note is not None:
                ctx.reasoning["_router"] = note
            inserted = [] if decision.abort else [
                PlannedStage(name=name, stage=registry.get(name), spec=StageSpec(use=name))
                for name in decision.insert
            ]
            return inserted + kept

        # Pure-Python fallback (the kernel above is goldenpipe-core's apply_decision).
        if decision.reason:
            ctx.reasoning["_router"] = decision.reason

        if decision.abort:
            ctx.reasoning["_router"] = f"ABORT: {decision.reason}"
            return []

        if decision.skip:
            remaining = [s for s in remaining if s.name not in decision.skip]

        if decision.insert:
            inserted = []
            for name in reversed(decision.insert):
                stage_obj = registry.get(name)
                inserted.insert(0, PlannedStage(
                    name=name,
                    stage=stage_obj,
                    spec=StageSpec(use=name),
                ))
            remaining = inserted + remaining

        return remaining


def _kernel_apply(
    decision: Decision, remaining: list[PlannedStage],
) -> tuple[list[PlannedStage], str | None] | None:
    """goldenpipe-core decides which stages survive and the router note.

    Returns the kept ``remaining`` stages (in order) and the note, or ``None`` to
    run the Python path. Stage configs do not cross: the decision never reads them.
    """
    from goldenpipe.core._planner_kernel import UNAVAILABLE, call

    out = call("apply_decision_json", {
        "decision": {"skip": list(decision.skip), "abort": decision.abort,
                     "insert": list(decision.insert), "reason": decision.reason},
        "remaining": [
            {"name": p.name, "use": p.spec.use, "config": {}, "on_error": p.spec.on_error,
             **({"skip_if": p.spec.skip_if} if p.spec.skip_if is not None else {})}
            for p in remaining
        ],
    })
    if out is UNAVAILABLE or "remaining" not in out:
        return None
    names = [r["name"] for r in out["remaining"]]
    n_ins = 0 if decision.abort else len(decision.insert)
    if names[:n_ins] != list(decision.insert):
        return None
    kept: list[PlannedStage] = []
    it = iter(remaining)
    for name in names[n_ins:]:
        for p in it:
            if p.name == name:
                kept.append(p)
                break
        else:
            return None
    return kept, out.get("router_note")
