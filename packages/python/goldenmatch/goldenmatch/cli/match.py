"""CLI match command for GoldenMatch."""

from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table

from goldenmatch.cli._help import ADVANCED, INPUT, MATCHING, OUTPUT, help_all_option
from goldenmatch.cli._summary import (
    CliFailure,
    check_inputs,
    classify_exception,
    cli_run,
    describe_config_error,
    emit_summary,
    enable_verbose_logging,
)
from goldenmatch.cli.dedupe import _parse_file_source, _resolve_column_maps
from goldenmatch.config.loader import load_config

console = Console()
err_console = Console(stderr=True)


@cli_run("match")
def match_cmd(
    target: str = typer.Argument(
        ..., help="Target file as path or path:source_name"
    ),
    against: list[str] = typer.Option(
        ..., "--against", "-a", help="Reference files as path or path:source_name",
        rich_help_panel=INPUT,
    ),
    config: str | None = typer.Option(
        None, "--config", "-c", help="Path to YAML config file (optional - auto-detects if omitted)",
        rich_help_panel=INPUT,
    ),
    auto_fix: bool = typer.Option(False, "--auto-fix", help="Run auto-fix before matching", rich_help_panel=INPUT),
    exclude_columns: str | None = typer.Option(
        None, "--exclude-columns",
        help=(
            "Comma-separated columns to skip across the suite. "
            "GoldenMatch never picks these for matchkeys/blocking; "
            "GoldenFlow transforms skip them entirely."
        ),
        rich_help_panel=INPUT,
    ),
    match_mode: str = typer.Option("best", "--match-mode", help="Match mode: best or all", rich_help_panel=MATCHING),
    auto_block: bool = typer.Option(False, "--auto-block", help="Auto-suggest blocking keys", rich_help_panel=MATCHING),
    preview: bool = typer.Option(False, "--preview", help="Preview results without writing files", rich_help_panel=OUTPUT),
    output_matched: bool = typer.Option(False, "--output-matched", help="Output matched records", rich_help_panel=OUTPUT),
    output_unmatched: bool = typer.Option(False, "--output-unmatched", help="Output unmatched records", rich_help_panel=OUTPUT),
    output_scores: bool = typer.Option(False, "--output-scores", help="Output score details", rich_help_panel=OUTPUT),
    output_all: bool = typer.Option(False, "--output-all", help="Output all result types", rich_help_panel=OUTPUT),
    output_report: bool = typer.Option(False, "--output-report", help="Generate summary report", rich_help_panel=OUTPUT),
    output_dir: str | None = typer.Option(None, "--output-dir", help="Output directory", rich_help_panel=OUTPUT),
    format: str | None = typer.Option(None, "--format", "-f", help="Output format (csv, parquet)", rich_help_panel=OUTPUT),
    run_name: str | None = typer.Option(None, "--run-name", help="Run name for output files", rich_help_panel=OUTPUT),
    verbose: bool = typer.Option(
        False, "--verbose", "-v",
        help="Also show progress, info notes and goldenmatch's logs.",
        rich_help_panel=OUTPUT,
    ),
    quiet: bool = typer.Option(
        False, "--quiet", "-q", help="Print nothing unless the run fails.",
        rich_help_panel=OUTPUT,
    ),
    json_out: bool = typer.Option(
        False, "--json",
        help="Print the run summary as one JSON document on stdout "
        "(goldenmatch.run-summary/v1) and nothing else.",
        rich_help_panel=OUTPUT,
    ),
    preview_size: int = typer.Option(10000, "--preview-size", help="Number of records for preview sample", hidden=True, rich_help_panel=ADVANCED),
    preview_random: bool = typer.Option(False, "--preview-random", help="Deprecated no-op: accepted for back-compat but not applied (preview uses the first N).", hidden=True, rich_help_panel=ADVANCED),
    help_all: bool = help_all_option(),
) -> None:
    """Run list-matching: match a target file against reference files."""
    # --json: stdout carries the summary document and nothing else, so every
    # human-facing line is off, as under --quiet.
    quiet = quiet or json_out
    if verbose and not quiet:
        enable_verbose_logging()
    # Parse target and reference files
    target_parsed = _parse_file_source(target)
    refs_parsed = [_parse_file_source(f) for f in against]
    check_inputs([
        fp for raw, (fp, _name) in zip([target, *against], [target_parsed, *refs_parsed])
        if "://" not in raw  # remote inputs are left to their readers
    ])

    # Load config - from file, or auto-detect from the target + references
    # (zero-config, mirroring `dedupe`).
    if config:
        try:
            cfg = load_config(config)
        except FileNotFoundError:
            raise CliFailure("GM-E004", path=config) from None
        except ValueError as exc:
            raise CliFailure("GM-E005", path=config, reason=describe_config_error(exc)) from None
    else:
        from goldenmatch.core.autoconfig import auto_configure
        if verbose and not quiet:
            console.print("[yellow]No config file - auto-detecting column types...[/yellow]")
        try:
            cfg = auto_configure([target_parsed, *refs_parsed])
        except Exception as exc:
            failure = classify_exception(exc)
            if failure.code == "GM-E900":
                failure = CliFailure("GM-E007", reason=failure.params["reason"])
            raise failure from None

    # Merge --exclude-columns into config (additive with YAML field).
    from goldenmatch._exclusions_schema import merge_exclude_columns_into_config
    from goldenmatch.core.autoconfig import _RUNTIME_EXCLUDE_COLUMNS
    _resolved_excludes = merge_exclude_columns_into_config(cfg, exclude_columns)
    if _resolved_excludes and verbose and not quiet:
        console.print(
            f"[dim]exclude_columns ({len(_resolved_excludes)}): "
            f"{', '.join(_resolved_excludes)}[/dim]",
        )
    if _resolved_excludes:
        _RUNTIME_EXCLUDE_COLUMNS.set(list(_resolved_excludes))

    # ── Preview mode ──
    if preview:
        from goldenmatch.core.preview import (
            format_preview_clusters,
            format_preview_golden,
            format_preview_stats,
            format_score_histogram,
        )
        from goldenmatch.tui.engine import MatchEngine

        # Load all files into engine for a dedupe-style preview
        all_file_paths = [target_parsed[0]] + [fp for fp, _name in refs_parsed]
        engine = MatchEngine(all_file_paths)

        err_console.print(
            "[cyan]Preview shows cross-file matching results.[/cyan]",
        )

        if preview_size < engine.row_count:
            err_console.print(
                f"[yellow]Previewing {preview_size} of {engine.row_count} records.[/yellow]",
            )

        result = engine.run_sample(cfg, sample_size=preview_size)

        err_console.print(format_preview_stats(result.stats))
        err_console.print(
            format_preview_clusters(result.clusters, engine.data, max_clusters=10),
        )
        err_console.print(format_preview_golden(result.golden, max_records=10))
        err_console.print(
            format_score_histogram([s for _, _, s in result.scored_pairs]),
        )

        run_full = typer.confirm("Run full job now?", default=False)
        if not run_full:
            raise typer.Exit(code=0)
        # Fall through to normal match

    # Apply CLI overrides
    if output_dir:
        cfg.output.directory = output_dir
    if format:
        cfg.output.format = format
    if run_name:
        cfg.output.run_name = run_name

    if output_all:
        output_matched = True
        output_unmatched = True
        output_scores = True
        output_report = True

    # Zero-config default, as in `dedupe`: a bare `goldenmatch match t.csv -a r.csv`
    # writes its results (matched + unmatched) instead of only printing counts.
    # An explicit --config run keeps its exact prior behavior.
    if not config and not any([output_matched, output_unmatched, output_scores, output_report]):
        output_matched = True
        output_unmatched = True

    # Enable auto-fix from CLI flag
    if auto_fix:
        from goldenmatch.config.schemas import ValidationConfig
        if cfg.validation is None:
            cfg.validation = ValidationConfig(auto_fix=True)
        else:
            cfg.validation.auto_fix = True

    # Enable auto-block from CLI flag
    if auto_block:
        from goldenmatch.config.schemas import BlockingConfig
        if cfg.blocking is None:
            cfg.blocking = BlockingConfig(keys=[], auto_suggest=True)
        else:
            cfg.blocking.auto_suggest = True

    # Resolve column maps
    all_parsed = [target_parsed] + refs_parsed
    all_resolved = _resolve_column_maps(all_parsed, cfg)
    target_file = all_resolved[0]
    reference_files = all_resolved[1:]

    # Run match
    try:
        from goldenmatch.core.pipeline import run_match

        results = run_match(
            target_file=target_file,
            reference_files=reference_files,
            config=cfg,
            output_matched=output_matched,
            output_unmatched=output_unmatched,
            output_scores=output_scores,
            output_report=output_report,
            match_mode=match_mode,
        )
    except Exception:
        raise  # cli_run turns it into a catalog error

    # Print report
    if not quiet and results.get("report"):
        report = results["report"]
        table = Table(title="Match Report")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")
        for key, val in report.items():
            table.add_row(str(key), str(val))
        console.print(table)

    # ── Run summary (ADR 0071): text on stderr, or the --json document ──
    if json_out or not quiet:
        from goldenmatch._api import _match_counts
        from goldenmatch.output.contract.run import (
            build_summary,
            current_run_context,
            describe_outputs,
        )

        n_matched, n_unmatched = _match_counts(results.get("matched"), results.get("unmatched"))
        ctx = current_run_context()
        emit_summary(
            build_summary(
                "match",
                records=n_matched + n_unmatched,
                matched_records=n_matched,
                unmatched_records=n_unmatched,
                confidence=ctx.confidence if ctx else None,
                notices=ctx.notices if ctx else [],
                outputs=describe_outputs(results.get("outputs", [])),
                input_files=[target, *against],
                elapsed_ms=ctx.elapsed_ms() if ctx else None,
            ),
            json_out=json_out,
            verbose=verbose,
        )
