"""Help text for the run commands, from the output catalog (ADR 0071 §7).

Panel names, the ``--help-all`` wording and each command's examples live in
``output/contract/catalog.json`` so the Python and TypeScript CLIs say the same
thing. Which flags are rare enough to hide is a per-CLI choice and lives on the
options themselves (``hidden=True``).
"""

from __future__ import annotations

from typing import Any

import click
import typer

from goldenmatch.output.contract import load_catalog

_HELP: dict[str, Any] = load_catalog()["help"]

INPUT: str = _HELP["panels"]["input"]
MATCHING: str = _HELP["panels"]["matching"]
OUTPUT: str = _HELP["panels"]["output"]
ADVANCED: str = _HELP["panels"]["advanced"]


def examples_epilog(command: str, cli: str = "goldenmatch") -> str:
    """The command's examples, shell-style: a ``#`` line saying what it does,
    then the command. Paragraph-separated, because Typer's Rich renderer joins
    single newlines and strips leading spaces."""
    parts = [f"{_HELP['examples_heading']}:"]
    for ex in _HELP["examples"][cli][command]:
        parts += ["", f"# {ex['why']}", f"{cli} {ex['args']}"]
    parts += ["", _HELP["help_all_hint"]]
    return "\n\n".join(parts)


def _show_all(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    """``--help-all``: un-hide every option, print help, exit."""
    if not value or ctx.resilient_parsing:
        return
    for p in ctx.command.params:
        if isinstance(p, click.Option):
            p.hidden = False
    click.echo(ctx.get_help(), color=ctx.color)
    ctx.exit()


def help_all_option() -> Any:
    return typer.Option(
        False,
        "--help-all",
        is_eager=True,
        expose_value=False,
        callback=_show_all,
        help=_HELP["help_all"],
    )
