"""CLI glue for the output contract (ADR 0071).

A CLI command runs inside a run context with echo off: notices are collected
rather than printed as they happen, and appear once, in the run summary the
command prints to stderr when it finishes. Library logs reach the terminal only
under ``--verbose``.
"""

from __future__ import annotations

import functools
import json
import logging
from collections.abc import Callable
from typing import Any, TypeVar

import typer

from goldenmatch.output.contract import render_summary_text
from goldenmatch.output.contract import run as _run
from goldenmatch.output.contract.run import run_context

_F = TypeVar("_F", bound=Callable[..., Any])

_VERBOSE_HANDLER: logging.Handler | None = None


def cli_run(fn: _F) -> _F:
    """Run a CLI command inside a collecting (non-echoing) run context, with
    stderr notices off for the process while it runs: a notice raised in a worker
    thread (no run context there) must not print around the summary."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        previous = _run._QUIET
        _run.set_output(quiet=True)
        try:
            with run_context(echo=False):
                return fn(*args, **kwargs)
        finally:
            _run.set_output(quiet=previous)

    return wrapper  # type: ignore[return-value]


def enable_verbose_logging() -> None:
    """Show goldenmatch's own log records (INFO and up) on stderr. Idempotent."""
    global _VERBOSE_HANDLER
    if _VERBOSE_HANDLER is not None:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    lg = logging.getLogger("goldenmatch")
    lg.addHandler(handler)
    if lg.level == logging.NOTSET or lg.level > logging.INFO:
        lg.setLevel(logging.INFO)
    _VERBOSE_HANDLER = handler


def print_summary(summary: dict[str, Any], *, verbose: bool = False) -> None:
    """The run summary, as plain text on stderr (stdout stays free for data)."""
    typer.echo(render_summary_text(summary, verbose=verbose), err=True)


def emit_summary(summary: dict[str, Any], *, json_out: bool = False, verbose: bool = False) -> None:
    """Under ``--json``, the summary is the one JSON document on stdout. Otherwise
    it is text on stderr."""
    if json_out:
        typer.echo(json.dumps(summary, ensure_ascii=False))
    else:
        print_summary(summary, verbose=verbose)
