"""The output contract: one catalog for what every surface shows (ADR 0071).

``catalog.json`` beside this file owns all user-facing wording: the run-summary
templates, every notice and error (stable code, message, fix) and the exit codes.
The TypeScript package imports the same file (``src/core/outputContract.ts``),
so both languages render from one source. This module is the Python renderer,
and it carries no wording of its own.

Both renderers must reproduce ``tests/output_conformance/*.json`` exactly. Keep
the template language as small as it is: anything Python and JavaScript would
format differently (banker's vs half-up rounding, code-point vs UTF-16 string
length) is avoided by construction, not tolerated.
"""

from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from importlib import resources
from typing import Any

__all__ = [
    "FORMATTERS",
    "SUMMARY_SCHEMA",
    "load_catalog",
    "render_template",
    "format_notice",
    "format_error",
    "render_summary_text",
]

_PLACEHOLDER = re.compile(r"\{([a-z_][a-z0-9_]*)(?:\|([a-z]+))?\}")
FORMATTERS = ("int", "pct", "ms", "count")


@lru_cache(maxsize=1)
def load_catalog() -> dict[str, Any]:
    """The parsed catalog (cached; treat it as read-only)."""
    text = resources.files(__name__).joinpath("catalog.json").read_text(encoding="utf-8")
    return json.loads(text)


SUMMARY_SCHEMA: str = load_catalog()["summary"]["schema"]


def _half_up(x: float) -> int:
    # Python's round() is banker's rounding; JavaScript's Math.round is half-up.
    # Both renderers use floor(x + 0.5) so they agree on every input.
    return math.floor(x + 0.5)


def _fmt_int(v: Any) -> str:
    if isinstance(v, bool) or not isinstance(v, int):
        raise TypeError(f"|int expects an int, got {type(v).__name__}")
    return f"{v:,}"


def _fmt_pct(v: Any) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise TypeError(f"|pct expects a number, got {type(v).__name__}")
    p = v * 100
    if 0 < p < 10:
        tenths = _half_up(p * 10)
        whole, frac = divmod(tenths, 10)
        return f"{whole}%" if frac == 0 else f"{whole}.{frac}%"
    return f"{_half_up(p)}%"


def _fmt_ms(v: Any) -> str:
    if isinstance(v, bool) or not isinstance(v, int):
        raise TypeError(f"|ms expects an int, got {type(v).__name__}")
    if v < 1000:
        return f"{v} ms"
    tenths = _half_up(v / 100)
    if tenths < 600:  # decide on the ROUNDED value: 59,999 ms is "1 min 0 s", not "60.0 s"
        return f"{tenths // 10}.{tenths % 10} s"
    secs = _half_up(v / 1000)
    return f"{secs // 60} min {secs % 60} s"


def _fmt_count(v: Any, name: str) -> str:
    # "1 duplicate group", "312 duplicate groups": the noun comes from the
    # catalog's `nouns` table, keyed by the parameter's name. Plural unless 1.
    nouns = load_catalog()["nouns"]
    if name not in nouns:
        raise KeyError(f"|count needs nouns[{name!r}] in the catalog")
    singular, plural = nouns[name]
    return f"{_fmt_int(v)} {singular if v == 1 else plural}"


_FORMAT = {"int": _fmt_int, "pct": _fmt_pct, "ms": _fmt_ms}


def render_template(template: str, params: dict[str, Any]) -> str:
    """Fill ``{name}`` / ``{name|fmt}`` placeholders.

    An unformatted placeholder takes a str or an int. Floats must name a
    formatter, because the two languages print raw floats differently. A missing
    parameter or an unknown formatter raises ``KeyError`` / ``ValueError``.
    """

    def sub(m: re.Match[str]) -> str:
        name, fmt = m.group(1), m.group(2)
        if name not in params:
            raise KeyError(f"template parameter {name!r} missing")
        v = params[name]
        if fmt is None:
            if isinstance(v, bool) or not isinstance(v, (str, int)):
                raise TypeError(f"{{{name}}} needs a str or int (use a formatter for {type(v).__name__})")
            return str(v)
        if fmt == "count":
            return _fmt_count(v, name)
        if fmt not in _FORMAT:
            raise ValueError(f"unknown formatter |{fmt}")
        return _FORMAT[fmt](v)

    return _PLACEHOLDER.sub(sub, template)


def format_notice(code: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """A catalog notice, rendered: ``{code, slug, level, message, fix}``."""
    entry = load_catalog()["notices"][code]
    p = params or {}
    return {
        "code": code,
        "slug": entry["slug"],
        "level": entry["level"],
        "message": render_template(entry["message"], p),
        "fix": render_template(entry["fix"], p) if entry.get("fix") else None,
    }


def format_error(code: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """A catalog error, rendered: ``{code, slug, exit, message, fix}`` with
    ``exit`` resolved to its numeric exit code."""
    cat = load_catalog()
    entry = cat["errors"][code]
    p = params or {}
    return {
        "code": code,
        "slug": entry["slug"],
        "exit": cat["exit_codes"][entry["exit"]],
        "message": render_template(entry["message"], p),
        "fix": render_template(entry["fix"], p) if entry.get("fix") else None,
    }


def render_summary_text(summary: dict[str, Any], *, verbose: bool = False) -> str:
    """The run summary as plain text (no trailing newline).

    Shows warning-level notices; info-level ones only with ``verbose``.
    """
    t = load_catalog()["summary"]
    lines: list[str] = []

    if summary.get("status") == "error" and summary.get("error"):
        err = summary["error"]
        lines.append(render_template(t["error_headline"], err))
        if err.get("fix"):
            lines.append(render_template(t["fix_line"], err))
        return "\n".join(lines)

    lines.append(render_template(t["headline"][summary["command"]], summary))

    conf = summary.get("confidence")
    if conf:
        lines.append(render_template(t["confidence"][conf["level"]], conf))

    for n in summary.get("notices") or []:
        if n["level"] == "info" and not verbose:
            continue
        lines.append(render_template(t["notice_line"][n["level"]], n))
        if n.get("fix"):
            lines.append(render_template(t["fix_line"], n))

    outputs = summary.get("outputs") or []
    if outputs:
        lines.append(t["outputs_heading"])
        lines.extend(render_template(t["output_line"], o) for o in outputs)

    steps = summary.get("next_steps") or []
    if steps:
        lines.append(t["next_heading"])
        lines.extend(render_template(t["next_line"], s) for s in steps)

    return "\n".join(lines)
