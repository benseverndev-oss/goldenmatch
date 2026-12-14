"""CLI dedupe command for GoldenMatch."""

from __future__ import annotations

from pathlib import Path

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
from goldenmatch.config.loader import load_config

console = Console()
err_console = Console(stderr=True)


def _parse_file_source(raw: str) -> tuple[str, str]:
    """Parse 'file_path:source_name' handling Windows drive letters.

    Only split on the last colon if the first part is longer than 1 char
    (to avoid treating C: in C:\\path as a separator).
    """
    # Find last colon
    idx = raw.rfind(":")
    if idx <= 0:
        # No colon or colon at position 0 -> treat whole thing as path
        return (raw, Path(raw).stem)
    # Check if first part is a single char (Windows drive letter like C:)
    left = raw[:idx]
    if len(left) == 1 and left.isalpha():
        # This is a drive letter, not a separator
        return (raw, Path(raw).stem)
    return (left, raw[idx + 1:])


def _resolve_column_maps(parsed_files, cfg):
    """Match CLI files against config input.files to pick up column_map settings.

    Returns list of (path, source_name, column_map_or_None) tuples.
    """
    config_files = {}
    if cfg.input and hasattr(cfg.input, "files") and cfg.input.files:
        for fc in cfg.input.files:
            config_files[Path(fc.path).name] = fc
    elif cfg.input and hasattr(cfg.input, "file_a") and cfg.input.file_a:
        config_files[Path(cfg.input.file_a.path).name] = cfg.input.file_a
        if cfg.input.file_b:
            config_files[Path(cfg.input.file_b.path).name] = cfg.input.file_b

    result = []
    for file_path, source_name in parsed_files:
        fname = Path(file_path).name
        col_map = None
        if fname in config_files:
            fc = config_files[fname]
            col_map = fc.column_map
            if fc.source_name and source_name == Path(file_path).stem:
                source_name = fc.source_name
        result.append((file_path, source_name, col_map))
    return result


@cli_run("dedupe")
def dedupe_cmd(
    files: list[str] = typer.Argument(
        ..., help="Input files as path or path:source_name"
    ),
    config: str | None = typer.Option(
        None, "--config", "-c", help="Path to YAML config file (optional - auto-detects if omitted)",
        rich_help_panel=INPUT,
    ),
    across_files_only: bool = typer.Option(False, "--across-files-only", help="Only match across different sources", rich_help_panel=INPUT),
    auto_fix: bool = typer.Option(False, "--auto-fix", help="Run auto-fix before matching", rich_help_panel=INPUT),
    exclude_columns: str | None = typer.Option(
        None, "--exclude-columns",
        help=(
            "Comma-separated columns to skip across the suite. "
            "GoldenMatch auto-config never picks these for "
            "matchkeys/blocking; GoldenFlow transforms skip them "
            "entirely. Layered with config.exclude_columns when "
            "both are present."
        ),
        rich_help_panel=INPUT,
    ),
    model: str | None = typer.Option(None, "--model", help="Override embedding model selection", rich_help_panel=MATCHING),
    auto_block: bool = typer.Option(False, "--auto-block", help="Auto-suggest blocking keys", rich_help_panel=MATCHING),
    anomalies: bool = typer.Option(False, "--anomalies", help="Detect suspicious/fake records", rich_help_panel=MATCHING),
    llm_boost: bool = typer.Option(False, "--llm-boost", help="Boost accuracy with LLM-labeled training data", rich_help_panel=MATCHING),
    llm_provider: str | None = typer.Option(None, "--llm-provider", help="LLM provider: auto, anthropic, or openai", rich_help_panel=MATCHING),
    backend: str | None = typer.Option(None, "--backend", help="Processing backend: default, bucket, chunked, ray, duckdb", rich_help_panel=MATCHING),
    preview: bool = typer.Option(False, "--preview", help="Preview results without writing files", rich_help_panel=OUTPUT),
    output_golden: bool = typer.Option(False, "--output-golden", help="Output golden records", rich_help_panel=OUTPUT),
    original_values: bool | None = typer.Option(
        None,
        "--original-values/--standardized-values",
        help="Write unique/duplicate/deduplicated records with the values as entered, or as standardized. Unset: as entered up to 1,000,000 input rows.",
        rich_help_panel=OUTPUT,
    ),
    output_deduplicated: bool = typer.Option(False, "--output-deduplicated", help="Output the deduplicated list: one row per entity (golden records + unique records)", rich_help_panel=OUTPUT),
    output_clusters: bool = typer.Option(False, "--output-clusters", help="Output cluster info", rich_help_panel=OUTPUT),
    output_dupes: bool = typer.Option(False, "--output-dupes", help="Output duplicate records", rich_help_panel=OUTPUT),
    output_unique: bool = typer.Option(False, "--output-unique", help="Output unique records", rich_help_panel=OUTPUT),
    output_all: bool = typer.Option(False, "--output-all", help="Output all result types", rich_help_panel=OUTPUT),
    output_report: bool = typer.Option(False, "--output-report", help="Generate summary report", rich_help_panel=OUTPUT),
    output_dir: str | None = typer.Option(None, "--output-dir", help="Output directory", rich_help_panel=OUTPUT),
    format: str | None = typer.Option(None, "--format", "-f", help="Output format (csv, parquet)", rich_help_panel=OUTPUT),
    run_name: str | None = typer.Option(None, "--run-name", help="Run name for output files", rich_help_panel=OUTPUT),
    diff: bool = typer.Option(False, "--diff", help="Generate before/after CSV diff", rich_help_panel=OUTPUT),
    merge_preview: bool = typer.Option(False, "--merge-preview", help="Show merge preview (what will change) without writing", rich_help_panel=OUTPUT),
    verbose: bool = typer.Option(
        False, "--verbose", "-v",
        help="Also show progress, auto-config telemetry, info notes and goldenmatch's logs.",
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
    tui: bool = typer.Option(
        False, "--tui",
        help="Open the interactive review TUI instead of running directly (auto-config path only).",
        rich_help_panel=ADVANCED,
    ),
    show_controller: bool | None = typer.Option(
        None,
        "--show-controller/--hide-controller",
        help="Render AutoConfigController telemetry (stop_reason, decisions, Path Y) when auto-config ran. Shown with --verbose unless hidden. No-op for runs with an explicit --config.",
        rich_help_panel=ADVANCED,
    ),
    suggest: bool = typer.Option(
        False, "--suggest",
        help="Show verified config-improvement suggestions for this run.",
        rich_help_panel=ADVANCED,
    ),
    heal: bool = typer.Option(
        False, "--heal",
        help="Apply the suggestion heal loop and print the applied trail.",
        rich_help_panel=ADVANCED,
    ),
    no_tui: bool = typer.Option(
        False, "--no-tui",
        help="Deprecated: non-interactive is now the default. Accepted for back-compat (no-op).",
        hidden=True, rich_help_panel=ADVANCED,
    ),
    preview_size: int = typer.Option(10000, "--preview-size", help="Number of records for preview sample", hidden=True, rich_help_panel=ADVANCED),
    preview_random: bool = typer.Option(False, "--preview-random", help="Deprecated no-op: accepted for back-compat but not applied (preview uses the first N).", hidden=True, rich_help_panel=ADVANCED),
    html_report: bool = typer.Option(False, "--html-report", help="Not implemented: accepted for back-compat, writes nothing.", hidden=True, rich_help_panel=ADVANCED),
    dashboard: bool = typer.Option(False, "--dashboard", help="Not implemented: accepted for back-compat, writes nothing.", hidden=True, rich_help_panel=ADVANCED),
    chunked: bool = typer.Option(False, "--chunked", help="Deprecated no-op: use --backend chunked for large-dataset chunked processing.", hidden=True, rich_help_panel=ADVANCED),
    chunk_size: int = typer.Option(100000, "--chunk-size", help="Records per chunk in chunked mode", hidden=True, rich_help_panel=ADVANCED),
    diff_html: bool = typer.Option(False, "--diff-html", help="Deprecated no-op: accepted for back-compat but not generated; use --diff for a CSV diff.", hidden=True, rich_help_panel=ADVANCED),
    anomaly_sensitivity: str = typer.Option("medium", "--anomaly-sensitivity", help="Deprecated no-op: accepted for back-compat but not applied (anomaly sensitivity is fixed).", hidden=True, rich_help_panel=ADVANCED),
    llm_retrain: bool = typer.Option(False, "--llm-retrain", help="Force re-labeling (ignore saved model)", hidden=True, rich_help_panel=ADVANCED),
    llm_max_labels: int = typer.Option(500, "--llm-max-labels", help="Max pairs to label with LLM", hidden=True, rich_help_panel=ADVANCED),
    help_all: bool = help_all_option(),
) -> None:
    """Run deduplication on one or more input files."""
    # --json: stdout carries the summary document and nothing else, so every
    # human-facing line is off, as under --quiet.
    quiet = quiet or json_out
    if verbose and not quiet:
        enable_verbose_logging()
    # Whether this run resolved its config via auto-config (zero-config path).
    # The default-run healer hint only fires here -- the free trigger reads the
    # controller history that only the auto-config path produces.
    _used_autoconfig = False
    # Telemetry captured if/when auto_configure runs in this command. Stays
    # None on the explicit-config path; the panel is suppressed in that case.
    _ctrl_profile: object = None
    _ctrl_history: object = None
    _ctrl_committed_config: object = None
    # Parse file:source pairs
    parsed_files = [_parse_file_source(f) for f in files]
    check_inputs([
        fp for raw, (fp, _name) in zip(files, parsed_files)
        if "://" not in raw  # remote inputs are left to their readers
    ])

    # Reject clearly-structured non-tabular inputs early with a helpful message.
    # Without this a .json/.xml file is routed to the text loader and surfaces as
    # a confusing "no data to configure on" instead of "this format isn't tabular".
    _structured_suffixes = {".json", ".jsonl", ".ndjson", ".xml", ".yaml", ".yml"}
    for _fp, _ in parsed_files:
        _fp_str = str(_fp)
        if "://" in _fp_str:
            continue  # cloud URI -- let the connector decide
        _suffix = Path(_fp_str).suffix.lower()
        if _suffix in _structured_suffixes:
            raise typer.BadParameter(
                f"{_fp_str!r} looks like a structured non-tabular format "
                f"({_suffix}). GoldenMatch dedupes tabular files "
                "(CSV/TSV/Parquet/Excel); convert it to CSV first.",
                param_hint="FILES",
            )

    # Positive-value guards on size flags -- a negative/zero value was silently
    # accepted (benign on tiny data, but a negative chunk size on a real chunked
    # run is undefined).
    if chunk_size < 1:
        raise typer.BadParameter("--chunk-size must be >= 1.", param_hint="--chunk-size")
    if preview_size < 1:
        raise typer.BadParameter(
            "--preview-size must be >= 1.", param_hint="--preview-size"
        )

    # Load config - from file, project settings, or auto-detect
    if config:
        # A failure is reported by cli_run, on stderr REGARDLESS of --quiet: a
        # command that exits non-zero in silence cannot be diagnosed.
        try:
            cfg = load_config(config)
        except FileNotFoundError:
            raise CliFailure("GM-E004", path=config) from None
        except ValueError as exc:
            raise CliFailure("GM-E005", path=config, reason=describe_config_error(exc)) from None
    else:
        # Try project settings first
        from goldenmatch.config.settings import load_project_settings
        project = load_project_settings()
        if project and "matchkeys" in project:
            try:
                from goldenmatch.config.schemas import GoldenMatchConfig
                cfg = GoldenMatchConfig(**project)
                if verbose and not quiet:
                    console.print("[green]Loaded project settings from .goldenmatch.yaml[/green]")
            except Exception:
                project = None

        if not project or "matchkeys" not in (project or {}):
            # Auto-configure from input files
            try:
                from goldenmatch.cli._controller_render import capture_controller_state
                from goldenmatch.core.autoconfig import auto_configure
                if verbose and not quiet:
                    console.print("[yellow]No config file - auto-detecting column types...[/yellow]")
                cfg = auto_configure(parsed_files)
                # Pull controller telemetry off the ContextVar set by
                # auto_configure_df. None on legacy paths that bypass it.
                _ctrl_profile, _ctrl_history = capture_controller_state()
                _ctrl_committed_config = cfg
                _used_autoconfig = True
                if verbose and not quiet:
                    console.print("[green]Auto-config complete.[/green]")
            except Exception as exc:
                failure = classify_exception(exc)
                if failure.code == "GM-E900":
                    failure = CliFailure("GM-E007", reason=failure.params["reason"])
                raise failure from None

            # Override model if specified
            if model:
                for mk in cfg.get_matchkeys():
                    for f in mk.fields:
                        if f.scorer in ("embedding", "record_embedding"):
                            f.model = model

            # Launch the interactive TUI only when explicitly requested via
            # --tui. The default is non-interactive (run auto-config, write
            # output, print a summary) so `goldenmatch dedupe file.csv` delivers
            # CSV-in/CSV-out without a full-screen app. --no-tui stays accepted
            # (now a no-op) for back-compat.
            if tui and not no_tui and not preview:
                from goldenmatch.tui.app import GoldenMatchApp
                file_paths = [fp for fp, _name in parsed_files]
                tui_app = GoldenMatchApp(files=file_paths)
                tui_app.current_config = cfg
                tui_app.run()
                raise typer.Exit(code=0)

    # ── Preview mode ──
    if preview:
        from goldenmatch.core.preview import (
            format_preview_clusters,
            format_preview_golden,
            format_preview_stats,
            format_score_histogram,
        )
        from goldenmatch.tui.engine import MatchEngine

        file_paths = [fp for fp, _name in parsed_files]
        engine = MatchEngine(file_paths)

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
        # Fall through to normal dedupe

    # Apply CLI overrides
    if output_dir:
        cfg.output.directory = output_dir
    if format:
        cfg.output.format = format
    if run_name:
        cfg.output.run_name = run_name
    if original_values is not None:
        cfg.output.keep_original_values = original_values

    if output_all:
        output_golden = True
        output_deduplicated = True
        output_clusters = True
        output_dupes = True
        output_unique = True
        output_report = True

    # Zero-config default: a bare `goldenmatch dedupe file.csv` (auto-config path,
    # no explicit output flag) writes golden records by default, so "CSV in ->
    # CSV out" actually happens without needing --output-golden. Confined to the
    # auto-config path -- an explicit --config run keeps its exact prior behavior.
    if (
        _used_autoconfig
        and not preview
        and not merge_preview
        and not any([
            output_golden, output_deduplicated, output_clusters, output_dupes,
            output_unique, output_report, html_report, dashboard,
        ])
    ):
        # Golden records alone are only the entities that HAD duplicates (4 of
        # the 7 people in a 12-record file with 4 duplicate groups), so the
        # default also writes the deduplicated list -- one row per entity (#2991).
        # Golden stays on so existing `*_golden.csv` consumers keep working.
        output_golden = True
        output_deduplicated = True
        if verbose and not quiet:
            console.print(
                "[dim]No output flag given -- writing the deduplicated list (one row per "
                "entity) and golden records by default (use --output-all / --output-dir "
                "to control, --tui to review).[/dim]"
            )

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

    # Enable LLM boost from CLI flag
    if llm_boost or llm_retrain:
        cfg.llm_boost = True

    # Validate --format at parse time. It was only checked at WRITE time, so on a
    # large dataset the user waited for the entire matching run and then failed at
    # the last step with an unsupported-format error.
    if format and format.strip().lower() not in {"csv", "parquet", "xlsx"}:
        raise typer.BadParameter(
            f"Unsupported output format {format!r}. Valid: csv, parquet, xlsx.",
            param_hint="--format",
        )

    # Set backend from CLI flag (validate first -- an unknown value was silently
    # accepted and dropped by the auto-planner, so a user opting into a scaling
    # backend on a 100M-row run got no signal their choice wasn't honored).
    if backend:
        _valid_backends = {
            "default", "auto", "bucket", "chunked",
            "ray", "duckdb", "datafusion", "polars-direct",
        }
        if backend.strip().lower() not in _valid_backends:
            raise typer.BadParameter(
                f"Unknown backend {backend!r}. "
                "Valid: default, bucket, chunked, ray, duckdb.",
                param_hint="--backend",
            )
        cfg.backend = backend

    # Resolve column maps from config input.files section
    file_specs = _resolve_column_maps(parsed_files, cfg)

    # Merge --exclude-columns into the resolved config. Mutation happens
    # AFTER auto-config has built the config (if zero-config path) so
    # detector exclusions are already in place; user CLI exclusions
    # layer on top additively. See spec
    # docs/superpowers/specs/2026-05-21-exclude-columns-surfaces-design.md.
    from goldenmatch._exclusions_schema import merge_exclude_columns_into_config
    from goldenmatch.core.autoconfig import _RUNTIME_EXCLUDE_COLUMNS
    _resolved_excludes = merge_exclude_columns_into_config(cfg, exclude_columns)
    if _resolved_excludes and verbose and not quiet:
        console.print(
            f"[dim]exclude_columns ({len(_resolved_excludes)}): "
            f"{', '.join(_resolved_excludes)}[/dim]",
        )
    _excl_token = (
        _RUNTIME_EXCLUDE_COLUMNS.set(list(_resolved_excludes))
        if _resolved_excludes else None
    )

    # Run dedupe
    try:
        from goldenmatch.core.pipeline import run_dedupe

        results = run_dedupe(
            files=file_specs,
            config=cfg,
            output_golden=output_golden,
            output_clusters=output_clusters,
            output_dupes=output_dupes,
            output_unique=output_unique,
            output_report=output_report,
            output_deduplicated=output_deduplicated,
            across_files_only=across_files_only,
            llm_retrain=llm_retrain,
            llm_provider=llm_provider,
            llm_max_labels=llm_max_labels,
        )
    except Exception:
        if _excl_token is not None:
            _RUNTIME_EXCLUDE_COLUMNS.reset(_excl_token)
        raise  # cli_run turns it into a catalog error
    if _excl_token is not None:
        _RUNTIME_EXCLUDE_COLUMNS.reset(_excl_token)

    # Show AutoConfigController telemetry before the report. We only render
    # when the controller actually ran in this command (i.e., auto-config
    # path) — explicit --config skips this entirely.
    if (
        (show_controller or (show_controller is None and verbose))
        and not quiet
        and _ctrl_history is not None
        and _ctrl_committed_config is not None
    ):
        from goldenmatch.cli._controller_render import render_controller_panel
        err_console.print(render_controller_panel(
            profile=_ctrl_profile,
            history=_ctrl_history,
            committed_config=_ctrl_committed_config,
            verbose=verbose,
        ))

    # Print report
    if not quiet and results.get("report"):
        report = results["report"]
        table = Table(title="Dedupe Report")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")
        for key, val in report.items():
            if key == "cluster_size_distribution":
                val = dict(val)
            table.add_row(str(key), str(val))
        console.print(table)

    # ── Run summary (ADR 0071) ──
    # One block on stderr: what happened, how confident auto-config was, what
    # the user should know, which files were written and what to run next.
    # stdout stays free for data (under --json it carries this summary only).
    if json_out or not quiet:
        from goldenmatch._api import _extract_stats
        from goldenmatch.output.contract.run import (
            build_summary,
            current_run_context,
            describe_outputs,
        )

        stats = _extract_stats(results)
        ctx = current_run_context()
        steps = (
            ["suggest"]
            if not (suggest or heal) and _healer_hint(results, used_autoconfig=_used_autoconfig)
            else []
        )
        emit_summary(
            build_summary(
                "dedupe",
                records=stats["total_records"],
                entities=stats["total_entities"],
                duplicate_groups=stats["total_clusters"],
                matched_records=stats["matched_records"],
                confidence=ctx.confidence if ctx else None,
                notices=ctx.notices if ctx else [],
                outputs=describe_outputs(results.get("outputs", [])),
                input_files=[str(f) for f in files],
                steps=steps,
                elapsed_ms=ctx.elapsed_ms() if ctx else None,
            ),
            json_out=json_out,
            verbose=verbose,
        )

    # ── Config-suggestion (healer), on request ──
    # --suggest prints the verified candidates; --heal applies the loop and
    # prints the trail. Wrapped so a healer failure NEVER breaks a dedupe. The
    # default run's hint is a next step in the summary above.
    if suggest or heal:
        _emit_healer_surface(
            file_specs, cfg, results,
            suggest=suggest, heal=heal, quiet=quiet,
            used_autoconfig=_used_autoconfig,
            out=err_console if json_out else console,
        )


def _healer_hint(results, *, used_autoconfig: bool) -> bool:
    """Whether the FREE headroom trigger fired on the run that already happened
    (reads ``results["postflight_report"]``, no second pipeline). Zero-config
    runs only; kill-switch ``GOLDENMATCH_SUGGEST_ON_DEDUPE=0``. Never raises."""
    import os

    if not used_autoconfig:
        return False
    if os.environ.get("GOLDENMATCH_SUGGEST_ON_DEDUPE", "1").strip() == "0":
        return False
    try:
        from goldenmatch.core.suggest.surface import headroom_signal

        class _R:  # shim so headroom_signal can read .postflight_report
            postflight_report = (results or {}).get("postflight_report")

        return headroom_signal(_R()) is not None
    except Exception:  # noqa: BLE001 - advisory; never break dedupe
        return False


def _load_combined_frame(file_specs):
    """Load + concat the input files into one frame for the advisory healer.

    Mirrors the ingest the dedupe pipeline does (load + optional column_map),
    but skips source/row-id bookkeeping -- ``dedupe_df`` handles that itself.
    """
    import polars as pl

    from goldenmatch.core.ingest import apply_column_map, load_file

    frames = []
    for spec in file_specs:
        path = spec[0]
        col_map = spec[2] if len(spec) == 3 else None
        lf = load_file(path)
        if col_map:
            lf = apply_column_map(lf, col_map)
        frames.append(lf.collect())
    if len(frames) == 1:
        return frames[0]
    return pl.concat(frames, how="diagonal_relaxed")


def _render_suggestion_lines(items) -> list[str]:
    """One ASCII line per serialized suggestion dict: kind + target + rationale."""
    lines = []
    for s in items:
        kind = s.get("kind", "")
        target = s.get("target", "")
        rationale = s.get("rationale", "")
        lines.append(f"- {kind}: {target} - {rationale}")
    return lines


def _emit_healer_surface(
    file_specs, cfg, results, *, suggest: bool, heal: bool, quiet: bool, used_autoconfig: bool,
    out: Console | None = None,
) -> None:
    """The ``--suggest`` / ``--heal`` output. NEVER raises.

    Both pay a `dedupe_df` re-run, because the file-based `run_dedupe` result
    carries no `scored_pairs` for the kernel; that cost is accepted by explicit
    request. (A default run's free hint is ``_healer_hint``, shown as a next
    step in the run summary.)
    """
    if not (suggest or heal):
        return
    out = out or console

    try:
        from goldenmatch import _api

        df = _load_combined_frame(file_specs)

        if heal:
            result = _api.dedupe_df(df, config=cfg, heal=True)
            trail = result.heal_trail or []
            if trail:
                out.print(
                    f"[green]Config healed - {len(trail)} suggestion(s) applied:[/green]"
                )
                for line in _render_suggestion_lines(trail):
                    out.print(line)
                out.print(
                    "[dim]Output above reflects the pre-heal config; re-run with "
                    "the healed config to apply it to the written output.[/dim]"
                )
            else:
                out.print("Healer found nothing to apply - config looks good.")
        elif suggest:
            result = _api.dedupe_df(df, config=cfg, suggest=True)
            items = result.suggestions or []
            if items:
                out.print(f"[cyan]{len(items)} suggestion(s):[/cyan]")
                for line in _render_suggestion_lines(items):
                    out.print(line)
            else:
                out.print("No suggestions - config looks good.")
    except Exception as exc:  # noqa: BLE001 - healer is advisory; never break dedupe
        if not quiet:
            err_console.print(f"[dim]suggestions unavailable: {exc}[/dim]")
