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
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

import click
import typer

from goldenmatch.output.contract import render_summary_text
from goldenmatch.output.contract import run as _run
from goldenmatch.output.contract.run import run_context

_F = TypeVar("_F", bound=Callable[..., Any])

_VERBOSE_HANDLER: logging.Handler | None = None


# What the Python readers accept, for GM-E003's fix.
INPUT_FORMATS = "CSV, TSV, JSON, Parquet or Excel"


class CliFailure(Exception):
    """A command failure with a catalog error code (``GM-E###``). ``cli_run``
    renders it and exits with the catalog's exit code."""

    def __init__(self, code: str, **params: Any) -> None:
        super().__init__(code)
        self.code = code
        self.params = {k: str(v) for k, v in params.items()}


def _one_line(text: str, limit: int = 300) -> str:
    line = " ".join(str(text).split())
    return line if len(line) <= limit else line[: limit - 3] + "..."


def describe_config_error(exc: BaseException) -> str:
    """A config error, in one line: the setting and what is wrong with it."""
    cause = exc.__cause__ or exc
    errors = getattr(cause, "errors", None)
    if callable(errors):  # pydantic ValidationError
        try:
            parts = [
                f"{'.'.join(str(x) for x in e.get('loc', ())) or 'config'}: {e.get('msg', '')}"
                for e in errors()
            ]
            if parts:
                return _one_line("; ".join(parts))
        except Exception:  # noqa: BLE001 - fall back to the message below
            pass
    mark = getattr(cause, "problem_mark", None)
    if mark is not None:  # yaml MarkedYAMLError
        problem = getattr(cause, "problem", None) or "invalid YAML"
        return f"YAML syntax error at line {mark.line + 1}, column {mark.column + 1} ({problem})"
    return _one_line(str(exc))


def classify_exception(exc: BaseException) -> CliFailure:
    """The catalog error for an exception a command did not handle itself."""
    from goldenmatch.core.ingest import MissingColumnsError

    if isinstance(exc, CliFailure):
        return exc
    if isinstance(exc, MissingColumnsError):
        return CliFailure(
            "GM-E006", missing=", ".join(exc.missing), available=", ".join(exc.available)
        )
    if isinstance(exc, IsADirectoryError):
        return CliFailure("GM-E002", path=exc.filename or str(exc))
    if isinstance(exc, FileNotFoundError):
        return CliFailure("GM-E001", path=exc.filename or str(exc), cwd=Path.cwd())
    if isinstance(exc, OSError):
        return CliFailure(
            "GM-E003",
            path=exc.filename or "the input",
            reason=_one_line(exc.strerror or str(exc)),
            formats=INPUT_FORMATS,
        )
    return CliFailure("GM-E900", reason=_one_line(f"{type(exc).__name__}: {exc}"))


def check_inputs(paths: list[str]) -> None:
    """Fail before any work when an input path is missing or is a directory.
    Remote inputs (``s3://``, ``https://``, ...) are left to their readers."""
    for raw in paths:
        if "://" in raw:
            continue
        p = Path(raw)
        if p.is_dir():
            raise CliFailure("GM-E002", path=raw)
        if not p.exists():
            raise CliFailure("GM-E001", path=raw, cwd=Path.cwd())


def _report_failure(command: str, failure: CliFailure, *, json_out: bool, started: float) -> int:
    """Print the error (always, even under --quiet) and, under --json, the error
    summary as the stdout document. Returns the exit code."""
    from goldenmatch.output.contract import format_error
    from goldenmatch.output.contract.run import build_error_summary

    err = format_error(failure.code, failure.params)
    summary = build_error_summary(command, err, elapsed_ms=int((time.monotonic() - started) * 1000))
    typer.echo(render_summary_text(summary), err=True)
    if json_out:
        typer.echo(json.dumps(summary, ensure_ascii=False))
    return int(err["exit"])


def cli_run(command: str) -> Callable[[_F], _F]:
    """Run a CLI command inside a collecting (non-echoing) run context, with
    stderr notices off for the process while it runs: a notice raised in a worker
    thread (no run context there) must not print around the summary.

    A failure becomes a catalog error (ADR 0071): ``Error GM-E### (slug): ...``
    on stderr, the error summary on stdout under ``--json``, and the catalog's
    exit code (1 input, 3 internal). Usage errors stay click's (exit 2)."""

    def decorate(fn: _F) -> _F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            previous = _run._QUIET
            _run.set_output(quiet=True)
            started = time.monotonic()
            try:
                with run_context(echo=False):
                    return fn(*args, **kwargs)
            except (typer.Exit, typer.Abort, click.exceptions.ClickException):
                raise
            except Exception as exc:  # noqa: BLE001 - every failure gets a catalog error
                failure = classify_exception(exc)
                if failure.code == "GM-E900" and kwargs.get("verbose"):
                    traceback.print_exc()
                code = _report_failure(
                    command, failure, json_out=bool(kwargs.get("json_out")), started=started
                )
                raise typer.Exit(code=code) from None
            finally:
                _run.set_output(quiet=previous)

        return wrapper  # type: ignore[return-value]

    return decorate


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
