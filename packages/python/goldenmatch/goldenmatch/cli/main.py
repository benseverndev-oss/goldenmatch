"""GoldenMatch CLI application."""

from __future__ import annotations

import platform
import sys

import typer
from rich.console import Console
from rich.syntax import Syntax
from rich.table import Table

from goldenmatch import __version__
from goldenmatch.cli._help import examples_epilog
from goldenmatch.cli.agent_serve import agent_serve_cmd
from goldenmatch.cli.anomalies import anomalies_cmd
from goldenmatch.cli.autoconfig import autoconfig_cmd
from goldenmatch.cli.certify_keys import certify_keys_cmd
from goldenmatch.cli.compare import compare_clusters_cmd
from goldenmatch.cli.dedupe import dedupe_cmd
from goldenmatch.cli.demo import demo_cmd
from goldenmatch.cli.discover_model import discover_model_cmd
from goldenmatch.cli.evaluate import evaluate_cmd
from goldenmatch.cli.explain import explain_cmd
from goldenmatch.cli.identity import identity_app
from goldenmatch.cli.import_dbt import import_dbt_cmd
from goldenmatch.cli.import_splink import import_splink_cmd
from goldenmatch.cli.incremental import incremental_cmd
from goldenmatch.cli.ingest_docs import ingest_docs_app
from goldenmatch.cli.label import label_cmd
from goldenmatch.cli.lineage import lineage_cmd
from goldenmatch.cli.llm import llm_app
from goldenmatch.cli.match import match_cmd
from goldenmatch.cli.mcp_serve import mcp_serve_cmd
from goldenmatch.cli.memory import memory_app
from goldenmatch.cli.migrate_splink import migrate_splink_cmd
from goldenmatch.cli.ontology import ontology_app
from goldenmatch.cli.pprl import pprl_app
from goldenmatch.cli.review import review_cmd
from goldenmatch.cli.rollback import rollback_cmd, runs_cmd, unmerge_cmd
from goldenmatch.cli.schedule import schedule_cmd
from goldenmatch.cli.sensitivity import sensitivity_cmd
from goldenmatch.cli.serve import serve_cmd
from goldenmatch.cli.serve_ui import serve_ui_cmd
from goldenmatch.cli.setup import setup_cmd
from goldenmatch.cli.sync import sync_cmd
from goldenmatch.cli.watch import watch_cmd
from goldenmatch.prefs.store import PresetStore

LOGO = r"""[bold bright_yellow]
   ██████╗  ██████╗ ██╗     ██████╗ ███████╗███╗   ██╗
  ██╔════╝ ██╔═══██╗██║     ██╔══██╗██╔════╝████╗  ██║
  ██║  ███╗██║   ██║██║     ██║  ██║█████╗  ██╔██╗ ██║
  ██║   ██║██║   ██║██║     ██║  ██║██╔══╝  ██║╚██╗██║
  ╚██████╔╝╚██████╔╝███████╗██████╔╝███████╗██║ ╚████║
   ╚═════╝  ╚═════╝ ╚══════╝╚═════╝ ╚══════╝╚═╝  ╚═══╝
  ███╗   ███╗ █████╗ ████████╗ ██████╗██╗  ██╗
  ████╗ ████║██╔══██╗╚══██╔══╝██╔════╝██║  ██║
  ██╔████╔██║███████║   ██║   ██║     ███████║
  ██║╚██╔╝██║██╔══██║   ██║   ██║     ██╔══██║
  ██║ ╚═╝ ██║██║  ██║   ██║   ╚██████╗██║  ██║
  ╚═╝     ╚═╝╚═╝  ╚═╝   ╚═╝    ╚═════╝╚═╝  ╚═╝[/bold bright_yellow]"""


def _print_banner() -> None:
    console = Console(stderr=True)
    console.print(LOGO)
    console.print()

    info = Table(show_header=False, box=None, padding=(0, 2), show_edge=False)
    info.add_column(style="bold cyan", no_wrap=True)
    info.add_column(style="white")

    info.add_row("version", __version__)
    info.add_row("python", f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
    info.add_row("platform", platform.system() + " " + platform.machine())

    store = PresetStore()
    presets = store.list_presets()
    info.add_row("presets", str(len(presets)) + " saved")

    import importlib
    for pkg in ["polars", "rapidfuzz", "typer", "pydantic"]:
        try:
            mod = importlib.import_module(pkg)
            ver = getattr(mod, "__version__", "installed")
            info.add_row(pkg, ver)
        except ImportError:
            info.add_row(pkg, "[red]missing[/red]")

    console.print(info)
    console.print()
    console.print("[dim]Usage: goldenmatch <command> [options][/dim]")
    console.print("[dim]Commands: dedupe, match, config, init[/dim]")
    console.print("[dim]Run goldenmatch <command> --help for details[/dim]")
    console.print()


def _callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        _print_banner()
        return
    # Anonymous, opt-in usage event: the command name only (static, from our own
    # command table -- never args/values). No-op unless GOLDENMATCH_ANALYTICS=1.
    try:
        from goldenmatch.core.analytics import capture
        capture("cli_command", {"surface": "cli", "command": ctx.invoked_subcommand})
    except Exception:  # noqa: BLE001 - analytics is never load-bearing
        pass


app = typer.Typer(
    name="goldenmatch",
    help="GoldenMatch: deduplication and list-matching toolkit.",
    invoke_without_command=True,
    callback=_callback,
)

app.command("autoconfig", help="Run AutoConfigController on input files; print the committed config + telemetry without running the pipeline.")(autoconfig_cmd)
app.command("dedupe", help="Run deduplication on one or more files.", epilog=examples_epilog("dedupe"))(dedupe_cmd)
app.command("match", help="Match a target file against reference files.", epilog=examples_epilog("match"))(match_cmd)
app.command("sync", help="Sync database table, match new records against existing.")(sync_cmd)
app.command("serve", help="Start REST API server for real-time matching.")(serve_cmd)
app.command("serve-ui", help="Launch the local web UI.")(serve_ui_cmd)
app.command("mcp-serve", help="Start MCP server for Claude Desktop integration.")(mcp_serve_cmd)
app.command("watch", help="Watch database table and match new records continuously.")(watch_cmd)
app.command("setup", help="Interactive setup wizard for GPU, API keys, and database.")(setup_cmd)
app.command("demo", help="Run built-in demo with sample data, no files needed.")(demo_cmd)
app.command("rollback", help="Undo a previous merge run.")(rollback_cmd)
app.command("runs", help="List previous runs for rollback.")(runs_cmd)
app.command("unmerge", help="Remove a record from its cluster (per-entity unmerge).")(unmerge_cmd)
app.command("schedule", help="Run deduplication on a schedule.")(schedule_cmd)
app.command("evaluate", help="Evaluate matching quality against ground truth pairs.")(evaluate_cmd)
app.command("import-dbt", help="Distill a hand-rolled dbt project's ER logic (manifest.json) into a GoldenMatch config.")(import_dbt_cmd)
app.command("import-splink", help="Convert a Splink settings or trained-model JSON to a GoldenMatch config.")(import_splink_cmd)
app.command("migrate-splink", help="One-shot Splink migration: convert a model, verify it against Splink, and run the dedupe.")(migrate_splink_cmd)
app.add_typer(llm_app, name="llm")
app.add_typer(pprl_app, name="pprl")
app.add_typer(memory_app, name="memory")
app.add_typer(identity_app, name="identity")
app.add_typer(ontology_app, name="ontology")
app.add_typer(ingest_docs_app, name="ingest-docs")
app.command("label", help="Build ground truth by labeling record pairs interactively.")(label_cmd)
app.command("review", help="Review borderline pairs interactively; decisions feed Learning Memory.")(review_cmd)
app.command("explain", help="Explain why a pair matched or summarize a cluster (plain language).")(explain_cmd)
app.command("lineage", help="Build + persist the per-pair match lineage for a run.")(lineage_cmd)
app.command("anomalies", help="Detect suspicious/fake records (standalone).")(anomalies_cmd)
app.command("agent-serve", help="Start the A2A agent server for AI-to-AI discovery.")(agent_serve_cmd)
app.command("incremental", help="Match new records against an existing base dataset.")(incremental_cmd)
app.command("compare-clusters", help="Compare two ER clustering outcomes (CCMS).")(compare_clusters_cmd)
app.command("sensitivity", help="Analyze parameter sensitivity using CCMS comparison.")(sensitivity_cmd)
app.command("certify-keys", help="Certify the entity keys a semantic model (MetricFlow/Cube/OSI) declares.")(certify_keys_cmd)
app.command("discover-model", help="Discover a draft semantic model from source tables, every key pre-graded by the certifier.")(discover_model_cmd)


@app.command("analyze-blocking")
def analyze_blocking_cmd(
    files: list[str] = typer.Argument(..., help="File(s) to analyze"),
    config: str = typer.Option(..., "--config", "-c", help="Config file with matchkeys"),
) -> None:
    """Analyze data and suggest optimal blocking strategies."""

    from goldenmatch.config.loader import load_config
    from goldenmatch.core.block_analyzer import analyze_blocking
    from goldenmatch.core.io_arrow import read_files_arrow

    # Load config
    try:
        cfg = load_config(config)
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]Config error:[/red] {exc}")
        raise typer.Exit(code=1)

    # Extract matchkey columns
    matchkey_columns = sorted({
        f.field for mk in cfg.get_matchkeys() for f in mk.fields
    })
    if not matchkey_columns:
        console.print("[red]Error:[/red] No matchkey columns found in config.")
        raise typer.Exit(code=1)

    # Arrow ingest, not polars: polars is an OPTIONAL extra since v3.1.0, so
    # `import polars` here made this command raise ImportError on a default
    # install. analyze_blocking already reads through `to_frame`, so it takes
    # the arrow table unchanged.
    try:
        combined_df = read_files_arrow(files)
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]Error loading input:[/red] {exc}")
        raise typer.Exit(code=1)

    console.print(
        f"[cyan]Analyzing {combined_df.num_rows} records across "
        f"{len(files)} file(s)...[/cyan]"
    )
    console.print(f"[dim]Matchkey columns: {', '.join(matchkey_columns)}[/dim]\n")

    # Run analyzer
    suggestions = analyze_blocking(combined_df, matchkey_columns)

    if not suggestions:
        console.print("[yellow]No blocking suggestions found.[/yellow]")
        raise typer.Exit(code=0)

    # Display results as Rich table
    table = Table(title="Blocking Strategy Suggestions")
    table.add_column("#", style="bold", justify="right")
    table.add_column("Strategy", style="cyan")
    table.add_column("Blocks", justify="right")
    table.add_column("Max Size", justify="right")
    table.add_column("Est. Comparisons", justify="right")
    table.add_column("Recall", justify="right")
    table.add_column("Score", justify="right")
    table.add_column("", style="bold green")

    for i, s in enumerate(suggestions[:10]):
        label = "recommended" if i == 0 else ""
        table.add_row(
            str(i + 1),
            s.description,
            f"{s.group_count:,}",
            f"{s.max_group_size:,}",
            f"{s.total_comparisons:,}",
            f"{s.estimated_recall:.2%}",
            f"{s.score:.4f}",
            label,
        )

    console.print(table)

# ── Config subcommands ─────────────────────────────────────────────────────

config_app = typer.Typer(
    name="config",
    help="Manage saved config presets.",
    no_args_is_help=True,
)
app.add_typer(config_app, name="config")

console = Console()


def _get_store() -> PresetStore:
    return PresetStore()


@config_app.command("save")
def config_save(
    name: str = typer.Argument(..., help="Preset name"),
    config_path: str = typer.Argument(..., help="Path to config YAML file"),
) -> None:
    """Save a config file as a named preset."""
    store = _get_store()
    try:
        dest = store.save(name, config_path)
        console.print(f"[green]Preset '{name}' saved to {dest}[/green]")
    except FileNotFoundError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)


@config_app.command("load")
def config_load(
    name: str = typer.Argument(..., help="Preset name to load"),
    dest: str = typer.Option("goldenmatch.yaml", "--dest", "-d", help="Destination path"),
) -> None:
    """Load a named preset to a local file."""
    store = _get_store()
    try:
        out = store.load(name, dest)
        console.print(f"[green]Preset '{name}' loaded to {out}[/green]")
    except FileNotFoundError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)


@config_app.command("list")
def config_list() -> None:
    """List all saved presets."""
    store = _get_store()
    presets = store.list_presets()
    if not presets:
        console.print("[dim]No presets found.[/dim]")
        return
    for name in presets:
        console.print(f"  - {name}")


@config_app.command("delete")
def config_delete(
    name: str = typer.Argument(..., help="Preset name to delete"),
) -> None:
    """Delete a named preset."""
    store = _get_store()
    try:
        store.delete(name)
        console.print(f"[green]Preset '{name}' deleted.[/green]")
    except FileNotFoundError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)


@config_app.command("show")
def config_show(
    name: str = typer.Argument(..., help="Preset name to display"),
) -> None:
    """Show the contents of a named preset."""
    store = _get_store()
    try:
        content = store.show(name)
        syntax = Syntax(content, "yaml", theme="monokai", line_numbers=True)
        console.print(syntax)
    except FileNotFoundError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)


# ── Init command (wizard) ──────────────────────────────────────────────────


@app.command("init")
def init_cmd(
    output: str | None = typer.Option(None, "--output", "-o", help="Output path for generated config"),
) -> None:
    """Launch the interactive config wizard."""
    from goldenmatch.config.wizard import run_wizard

    run_wizard(output_path=output)


# ── Profile command ───────────────────────────────────────────────────────


@app.command("interactive")
def interactive_cmd(
    files: list[str] = typer.Argument(..., help="File(s) to load"),
) -> None:
    """Launch the interactive TUI for building configs with live feedback."""
    from goldenmatch.tui.app import GoldenMatchApp

    tui_app = GoldenMatchApp(files=files)
    tui_app.run()


# Same command under the TypeScript CLI's name. `interactive` (Python) and `tui`
# (TS) were always the SAME operation, so the parity manifest counted one
# capability as both a python_only and a ts_only gap; both CLIs now answer to
# both names. Registering the function twice (rather than aliasing) is what the
# surface emitters actually see.
app.command("tui", help="Launch the interactive TUI (alias of `interactive`).")(
    interactive_cmd
)


@app.command("score")
def score_cmd(
    a: str = typer.Argument(..., help="First string."),
    b: str = typer.Argument(..., help="Second string."),
    scorer: str = typer.Option(
        "jaro_winkler", "-s", "--scorer",
        help="Scorer: exact, jaro_winkler, levenshtein, token_sort, "
             "soundex_match, dice, jaccard, ensemble.",
    ),
) -> None:
    """Score similarity between two strings."""
    from goldenmatch import score_strings

    typer.echo(f"{scorer}: {score_strings(a, b, scorer):.4f}")


@app.command("info")
def info_cmd() -> None:
    """Show package info: version, native-kernel status, available scorers/strategies/blocking/transforms."""
    from typing import get_args

    from goldenmatch.config.schemas import (
        VALID_SCORERS,
        VALID_SIMPLE_TRANSFORMS,
        VALID_STRATEGIES,
        BlockingConfig,
    )

    blocking = get_args(BlockingConfig.model_fields["strategy"].annotation)
    typer.echo(f"GoldenMatch v{__version__}")
    typer.echo(f"Scorers: {', '.join(sorted(VALID_SCORERS))}")
    typer.echo(f"Strategies: {', '.join(sorted(VALID_STRATEGIES))}")
    typer.echo(f"Blocking: {', '.join(sorted(blocking))}")
    typer.echo(f"Transforms: {', '.join(sorted(VALID_SIMPLE_TRANSFORMS))}")
    from goldenmatch.core._native_loader import native_unavailable_reason

    _why = native_unavailable_reason()
    typer.echo(
        "Native kernel: loaded" if _why is None
        else f"Native kernel: NOT loaded, running the slow pure-Python fallback ({_why})"
    )


@app.command("profile")
def profile_cmd(
    files: list[str] = typer.Argument(..., help="File(s) to profile"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show detailed per-column info"),
    suggest_fixes: bool = typer.Option(False, "--suggest-fixes", help="Show what auto-fix would do (dry run)"),
    exclusions: bool = typer.Option(
        False, "--exclusions",
        help="Show GoldenCheck auto-config column exclusions (#404). "
             "Lists columns auto-config will skip (audit timestamps, "
             "foreign IDs, sentinel values, etc) and why.",
    ),
) -> None:
    """Scan input files and generate a data quality report."""
    from pathlib import Path

    from goldenmatch.core.ingest import load_file
    from goldenmatch.core.profiler import format_profile_report, profile_dataframe

    for file_path in files:
        p = Path(file_path)
        console.print(f"\n[bold cyan]Profiling:[/bold cyan] {p.name}")
        try:
            # return_frame=True keeps this on the arrow lane. Without it
            # load_file ends at `pl.from_arrow(tbl).lazy()` -- a legacy boundary
            # conversion -- which made `goldenmatch profile` raise ImportError on
            # a default install, where polars is not present at all.
            df = load_file(p, return_frame=True)
        except (FileNotFoundError, ValueError) as exc:
            console.print(f"[red]Error:[/red] {exc}")
            continue

        profile = profile_dataframe(df)
        report = format_profile_report(profile, df=df if verbose else None)
        console.print(report)

        if suggest_fixes:
            from goldenmatch.core.autofix import auto_fix_dataframe

            _, fixes = auto_fix_dataframe(df, profile=profile)
            console.print("\n[bold yellow]Suggested Fixes (dry run):[/bold yellow]")
            any_fix = False
            for fix in fixes:
                if fix["rows_affected"] > 0:
                    any_fix = True
                    console.print(f"  [green]{fix['fix']}[/green]: {fix['detail']}")
            if not any_fix:
                console.print("  [dim]No fixes needed.[/dim]")

        if exclusions:
            from goldenmatch.core.quality_exclusions import (
                detect_autoconfig_exclusions,
            )

            excluded = detect_autoconfig_exclusions(df)
            console.print(
                "\n[bold yellow]Auto-config exclusions (#404):[/bold yellow]"
            )
            if not excluded:
                console.print(
                    "  [dim]No columns excluded -- auto-config will use "
                    "every column.[/dim]"
                )
            else:
                for ec in excluded:
                    console.print(
                        f"  [red]{ec.column}[/red] "
                        f"[dim]({ec.detector})[/dim]: {ec.reason}"
                    )
                console.print(
                    "\n  [dim]Override via "
                    "GOLDENMATCH_AUTOCONFIG_FORCE_INCLUDE=col1,col2 "
                    "to rescue, or "
                    "GOLDENMATCH_AUTOCONFIG_FORCE_EXCLUDE=col1,col2 "
                    "to add more.[/dim]"
                )
