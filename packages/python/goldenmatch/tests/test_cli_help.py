"""CLI help for the run commands (ADR 0071 §7): panels, hidden flags,
``--help-all`` and examples, all worded by the output catalog.

Rendered ``--help`` is never scraped for option tokens (Rich wraps them at CI
terminal widths); the click params are introspected instead.
"""

from __future__ import annotations

import csv
import shlex

import click
import pytest
from goldenmatch.cli.main import app
from goldenmatch.output.contract import load_catalog
from typer.main import get_command
from typer.testing import CliRunner

HELP = load_catalog()["help"]
PANELS = set(HELP["panels"].values())
runner = CliRunner()

HIDDEN = {
    "dedupe": {
        "--no-tui", "--preview-size", "--preview-random", "--html-report", "--dashboard",
        "--chunked", "--chunk-size", "--diff-html", "--anomaly-sensitivity",
        "--llm-retrain", "--llm-max-labels",
    },
    "match": {"--preview-size", "--preview-random"},
}


def _cmd(name: str) -> click.Command:
    return get_command(app).commands[name]  # type: ignore[attr-defined]


def _options(name: str) -> list[click.Option]:
    return [
        p for p in _cmd(name).params
        if isinstance(p, click.Option) and p.name not in {"help", "help_all"}
    ]


@pytest.mark.parametrize("name", ["dedupe", "match"])
def test_every_option_is_in_a_catalog_panel(name):
    missing = [p.opts[0] for p in _options(name) if getattr(p, "rich_help_panel", None) not in PANELS]
    assert missing == []


@pytest.mark.parametrize("name", ["dedupe", "match"])
def test_rare_options_are_hidden_and_filed_under_advanced(name):
    hidden = {p.opts[0] for p in _options(name) if p.hidden}
    assert hidden == HIDDEN[name]
    assert {p.rich_help_panel for p in _options(name) if p.hidden} == {HELP["panels"]["advanced"]}  # type: ignore[attr-defined]


@pytest.mark.parametrize("name", ["dedupe", "match"])
def test_help_all_shows_the_hidden_options(name, monkeypatch):
    # Records which options are hidden at the moment help is rendered, rather
    # than scraping Rich's output: under GITHUB_ACTIONS Typer forces colour,
    # and the escape codes split flags like --preview-size.
    shown: dict[str, bool] = {}

    def fake_get_help(ctx: click.Context) -> str:
        shown.update(
            {p.opts[0]: not p.hidden for p in ctx.command.params if isinstance(p, click.Option)}
        )
        return ""

    monkeypatch.setattr(click.Context, "get_help", fake_get_help)
    assert _cmd(name).main(["--help-all"], prog_name=name, standalone_mode=False) == 0
    assert all(shown[flag] for flag in HIDDEN[name]), shown
    assert all(shown.values())


@pytest.mark.parametrize("name", ["dedupe", "match"])
@pytest.mark.parametrize("flag", ["--help", "--help-all"])
def test_help_flags_exit_zero(name, flag):
    assert runner.invoke(app, [name, flag]).exit_code == 0


@pytest.mark.parametrize("name", ["dedupe", "match"])
def test_epilog_carries_the_catalog_examples(name):
    epilog = _cmd(name).epilog or ""
    for ex in HELP["examples"]["goldenmatch"][name]:
        assert f"# {ex['why']}" in epilog
        assert f"goldenmatch {ex['args']}" in epilog
    assert HELP["help_all_hint"] in epilog


def _people(path):
    rows = [
        ["first_name", "last_name", "email"],
        ["Ann", "Smith", "ann@example.com"],
        ["Anne", "Smith", "ann@example.com"],
        ["Bob", "Jones", "bob@example.com"],
        ["Robert", "Jones", "bob@example.com"],
        ["Cara", "Diaz", "cara@example.com"],
        ["Dev", "Patel", "dev@example.com"],
    ]
    with path.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(rows)


@pytest.mark.parametrize(
    "example",
    [(c, ex["args"]) for c in ("dedupe", "match") for ex in HELP["examples"]["goldenmatch"][c]],
    ids=lambda e: e[1],
)
def test_every_example_runs(example, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    monkeypatch.setenv("GOLDENMATCH_AUTOCONFIG_MEMORY", "0")
    for name in ("customers.csv", "leads.csv", "crm.csv"):
        _people(tmp_path / name)
    (tmp_path / "gm.yaml").write_text(
        "matchkeys:\n  - name: email\n    type: exact\n    fields:\n      - field: email\n"
    )
    result = runner.invoke(app, shlex.split(example[1]))
    assert result.exit_code == 0, result.stderr
