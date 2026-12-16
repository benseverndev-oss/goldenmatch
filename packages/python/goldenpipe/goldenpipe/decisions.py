"""Built-in decision functions for pipeline routing."""
from __future__ import annotations

from typing import Any

from goldenpipe.models.context import Decision, PipeContext

_NO_KERNEL = object()


def _kernel_decision(name: str, ctx: PipeContext) -> Any:
    """goldenpipe-core's answer for built-in ``name``: a Decision, ``None`` (no
    decision), or ``_NO_KERNEL`` to run the Python body below. Only the inputs the
    built-ins read cross (``findings``, ``input_rows``)."""
    from goldenpipe.core._planner_kernel import UNAVAILABLE, call

    artifacts = {"findings": ctx.artifacts["findings"]} if "findings" in ctx.artifacts else {}
    metadata = {"input_rows": ctx.metadata["input_rows"]} if "input_rows" in ctx.metadata else {}
    out = call("evaluate_builtin_json", {
        "name": name, "ctx": {"artifacts": artifacts, "metadata": metadata},
    })
    if out is UNAVAILABLE:
        return _NO_KERNEL
    if out is None:  # the kernel's "no decision"
        return None
    return Decision(skip=out.get("skip", []), abort=out.get("abort", False),
                    insert=out.get("insert", []), reason=out.get("reason", ""))


def severity_gate(ctx: PipeContext) -> Decision | None:
    """Abort pipeline if any finding has critical severity."""
    routed = _kernel_decision("severity_gate", ctx)
    if routed is not _NO_KERNEL:
        return routed
    findings = ctx.artifacts.get("findings")
    if not findings:
        return None

    has_critical = any(f.get("severity") == "critical" for f in findings)
    if has_critical:
        return Decision(abort=True, reason="Critical findings detected")
    return None


def pii_router(ctx: PipeContext) -> Decision | None:
    """Route to PPRL matching if PII is detected."""
    routed = _kernel_decision("pii_router", ctx)
    if routed is not _NO_KERNEL:
        return routed
    findings = ctx.artifacts.get("findings")
    if not findings:
        return None

    has_pii = any(f.get("check") == "pii_detection" for f in findings)
    if has_pii:
        return Decision(
            skip=["goldenmatch.dedupe"],
            insert=["goldenmatch.dedupe_pprl"],
            reason="PII detected, routing to PPRL matching",
        )
    return None


def row_count_gate(ctx: PipeContext) -> Decision | None:
    """Skip matching if fewer than 2 rows."""
    routed = _kernel_decision("row_count_gate", ctx)
    if routed is not _NO_KERNEL:
        return routed
    row_count = ctx.metadata.get("input_rows", 0)
    if row_count < 2:
        return Decision(
            skip=["goldenmatch.dedupe"],
            reason=f"Only {row_count} row(s), skipping deduplication",
        )
    return None
