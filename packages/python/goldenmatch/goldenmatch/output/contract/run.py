"""The notice channel and run summary (ADR 0071, spec section 5).

Library code reports something the USER should know with ``notice(code, **params)``
instead of ``logger.warning``. A notice is a catalog entry: stable code, message,
fix. Where it goes:

- The innermost open ``run_context()`` records it, deduplicated, for
  ``result.notices`` and the run summary.
- A warning-level notice is also printed to stderr once per process, unless an
  open run context turned echo off or output is quiet (``GOLDENMATCH_QUIET=1`` /
  ``set_output(quiet=True)``). The CLI and MCP do both: they render notices
  themselves.

Logs are a separate channel for people debugging goldenmatch: the ``goldenmatch``
logger has a ``NullHandler``, so its records only appear where the application
configured logging or the CLI ran with ``--verbose``.

Run contexts nest: the auto-config controller runs ``dedupe_df`` on samples inside
the user's run. A notice belongs to the innermost run, so what a sample run hit
stays with the sample and never reaches the user's result; a nested API call does
not print. Context variables do not flow into worker threads, so a notice raised
there is printed (unless quiet) but not recorded; facts the summary must carry
(the native kernel's state) are read directly when it is built.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from goldenmatch.output.contract import (
    SUMMARY_SCHEMA,
    format_notice,
    load_catalog,
    render_template,
)

__all__ = [
    "RunContext",
    "run_context",
    "current_run_context",
    "notice",
    "emit_notice",
    "record_confidence",
    "set_output",
    "output_quiet",
    "render_notice_text",
    "build_summary",
    "describe_outputs",
    "native_state",
]

_TRUTHY = {"1", "true", "yes", "on"}


@dataclass
class RunContext:
    """What one run collected for its summary."""

    echo: bool = True
    notices: list[dict[str, Any]] = field(default_factory=list)
    confidence: dict[str, str] | None = None
    started: float = field(default_factory=time.perf_counter)

    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self.started) * 1000)

    def add(self, n: dict[str, Any]) -> None:
        if not any(x["code"] == n["code"] and x["message"] == n["message"] for x in self.notices):
            self.notices.append(n)


_STACK: ContextVar[tuple[RunContext, ...]] = ContextVar("goldenmatch_run_contexts", default=())
_QUIET: bool | None = None
_SHOWN: set[tuple[str, str]] = set()


def set_output(*, quiet: bool | None = None) -> None:
    """Silence (``quiet=True``) or restore stderr notices for this process.
    ``None`` defers to ``GOLDENMATCH_QUIET``. ``result.notices`` is filled either way."""
    global _QUIET
    _QUIET = quiet


def output_quiet() -> bool:
    if _QUIET is not None:
        return _QUIET
    return os.environ.get("GOLDENMATCH_QUIET", "").strip().lower() in _TRUTHY


@contextmanager
def run_context(*, echo: bool = True) -> Iterator[RunContext]:
    """Collect the notices (and auto-config confidence) of the code run inside."""
    ctx = RunContext(echo=echo)
    token = _STACK.set((*_STACK.get(), ctx))
    try:
        yield ctx
    finally:
        _STACK.reset(token)


def current_run_context() -> RunContext | None:
    """The innermost open run context, if any."""
    stack = _STACK.get()
    return stack[-1] if stack else None


def _reset_shown_for_tests() -> None:
    _SHOWN.clear()


def render_notice_text(n: dict[str, Any]) -> str:
    t = load_catalog()["summary"]
    lines = [render_template(t["notice_line"][n["level"]], n)]
    if n.get("fix"):
        lines.append(render_template(t["fix_line"], n))
    return "\n".join(lines)


def notice(code: str, **params: Any) -> dict[str, Any]:
    """Raise a catalog notice. Returns the rendered notice.

    An unknown code or a missing parameter is a bug: it raises under pytest and
    degrades to a generic notice in production rather than breaking a run."""
    try:
        n = format_notice(code, params)
    except (KeyError, TypeError, ValueError):
        if os.environ.get("PYTEST_CURRENT_TEST"):
            raise
        n = {
            "code": code,
            "slug": "unrendered",
            "level": "warning",
            "message": f"{code} was raised but could not be rendered.",
            "fix": None,
        }
    _emit(n)
    return n


def emit_notice(n: dict[str, Any]) -> None:
    """Raise an already-rendered notice (from ``format_notice``). For hot paths
    that render once and may raise many times; recording and printing dedupe."""
    _emit(n)


def _emit(n: dict[str, Any]) -> None:
    stack = _STACK.get()
    if stack:
        stack[-1].add(n)
    if n["level"] != "warning" or output_quiet() or not all(c.echo for c in stack):
        return
    key = (n["code"], n["message"])
    if key in _SHOWN:
        return
    _SHOWN.add(key)
    try:
        sys.stderr.write(render_notice_text(n) + "\n")
    except Exception:  # noqa: BLE001 - a closed stderr must never break a run
        pass


def record_confidence(level: str, weakest: str | None = None) -> dict[str, str]:
    """Record the auto-config verdict for the open run contexts.

    ``level`` is ``green`` / ``amber`` / ``red``; ``weakest`` names the check that
    set it (a key of the catalog's ``confidence_reasons``)."""
    reasons = load_catalog()["confidence_reasons"]
    reason = "" if level == "green" else reasons.get(weakest or "rollup", reasons["rollup"])
    conf = {"level": level, "reason": reason}
    for ctx in _STACK.get():
        ctx.confidence = conf
    return conf


def native_state() -> dict[str, Any]:
    """``{"loaded", "reason"}`` for the summary, read from the loader directly."""
    try:
        from goldenmatch.core._native_loader import native_available, native_unavailable_reason
    except Exception:  # noqa: BLE001
        return {"loaded": False, "reason": "the native loader could not be imported"}
    loaded = native_available()
    return {"loaded": loaded, "reason": None if loaded else native_unavailable_reason()}


def _native_notice(native: dict[str, Any]) -> dict[str, Any] | None:
    if native["loaded"] or os.environ.get("GOLDENMATCH_NATIVE", "auto").lower() == "0":
        return None
    try:
        from goldenmatch.core._native_loader import _native_fix_hint

        hint = _native_fix_hint()
    except Exception:  # noqa: BLE001
        hint = "pip install goldenmatch-native"
    return format_notice("GM-W001", {"reason": native["reason"] or "unknown", "fix_hint": hint})


def describe_outputs(paths: list[tuple[str, Any]]) -> list[dict[str, str]]:
    """``[(kind, path), ...]`` -> summary ``outputs`` entries, described by the catalog."""
    desc = load_catalog()["outputs"]
    return [
        {"kind": kind, "path": _display_path(path), "description": desc.get(kind, kind)}
        for kind, path in paths
    ]


def _display_path(path: Any) -> str:
    """Relative to the working directory when the file is under it (how the user
    named it), absolute otherwise."""
    from pathlib import Path

    p = Path(str(path))
    if not p.is_absolute():
        return str(p)
    try:
        return str(p.relative_to(Path.cwd()))
    except ValueError:
        return str(p)


def build_summary(
    command: str,
    *,
    records: int,
    entities: int | None = None,
    duplicate_groups: int | None = None,
    matched_records: int,
    unmatched_records: int | None = None,
    confidence: dict[str, str] | None = None,
    notices: list[dict[str, Any]] | None = None,
    outputs: list[dict[str, str]] | None = None,
    input_files: list[str] | None = None,
    steps: list[str] | None = None,
    elapsed_ms: int | None = None,
    cli: str = "goldenmatch",
) -> dict[str, Any]:
    """The ``goldenmatch.run-summary/v1`` object for a finished run.

    ``next_steps`` are CLI commands, so they are offered only when the caller
    names the ``input_files`` they should run against: ``review`` whenever
    auto-config was not confident, plus any catalog ``next_steps`` keys in
    ``steps``. ``cli`` is the command name they start with (the TypeScript
    binary is ``goldenmatch-js``)."""
    from goldenmatch import __version__

    native = native_state()
    all_notices = list(notices or [])
    w001 = _native_notice(native)
    if w001 is not None and not any(n["code"] == "GM-W001" for n in all_notices):
        all_notices.insert(0, w001)

    next_steps: list[dict[str, str]] = []
    if input_files:
        keys = list(steps or [])
        if confidence and confidence["level"] != "green" and "review" not in keys:
            keys.insert(0, "review")
        catalog_steps = load_catalog()["next_steps"]
        files = " ".join(_shell_quote(f) for f in input_files)
        for key in keys:
            tmpl = catalog_steps[key]
            next_steps.append({
                "command": render_template(tmpl["command"], {"cli": cli, "files": files}),
                "why": tmpl["why"],
            })

    summary: dict[str, Any] = {
        "schema": SUMMARY_SCHEMA,
        "command": command,
        "status": "ok",
        "records": records,
    }
    if command == "dedupe":
        summary["entities"] = entities if entities is not None else records
        summary["duplicate_groups"] = duplicate_groups or 0
    summary["matched_records"] = matched_records
    if unmatched_records is not None:
        summary["unmatched_records"] = unmatched_records
    summary["match_rate"] = (matched_records / records) if records else 0.0
    summary.update({
        "confidence": confidence,
        "native": native,
        "outputs": outputs or [],
        "notices": all_notices,
        "next_steps": next_steps,
        "elapsed_ms": elapsed_ms,
        "version": __version__,
    })
    return summary


def _shell_quote(s: str) -> str:
    import shlex

    return s if s and all(c.isalnum() or c in "-_./:@%+=," for c in s) else shlex.quote(s)


def build_error_summary(
    command: str, error: dict[str, Any], *, elapsed_ms: int | None = None
) -> dict[str, Any]:
    """The run summary of a failed run: ``status: "error"`` and the rendered
    catalog error (``format_error``)."""
    from goldenmatch import __version__

    return {
        "schema": SUMMARY_SCHEMA,
        "command": command,
        "status": "error",
        "error": error,
        "elapsed_ms": elapsed_ms,
        "version": __version__,
    }
