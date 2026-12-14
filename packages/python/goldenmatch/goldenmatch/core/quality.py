"""GoldenCheck integration — enhanced data quality scanning before matching."""
from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any

from goldenmatch._polars_lazy import pl

logger = logging.getLogger(__name__)

# One-time guard for the arrow-lane quality-fix polars-absent warning.
_QUALITY_FIX_POLARS_WARNED = False


def _warn_quality_fix_needs_polars_once() -> None:
    """Warn (once) that auto-fix is skipped on the arrow lane because polars is
    absent. The arrow-native SCAN still ran; only the polars-native goldencheck
    fixer is unavailable. Install ``goldenmatch[polars]`` to re-enable auto-fix."""
    global _QUALITY_FIX_POLARS_WARNED
    if _QUALITY_FIX_POLARS_WARNED:
        return
    _QUALITY_FIX_POLARS_WARNED = True
    logger.warning(
        "GoldenCheck auto-fix skipped: the fixer is polars-native and polars is "
        "not installed. The arrow-native quality SCAN still ran; detected issues "
        "are reported but not auto-fixed. Install goldenmatch[polars] to re-enable "
        "auto-fix on the arrow lane."
    )


def _scan_findings(df, domain: str | None):
    """Run the goldencheck scan and confidence-downgrade pass.

    A1 (arrow-native endgame): ``df`` may be a ``pa.Table`` -- goldencheck
    3.x's ``scan_dataframe`` accepts it NATIVELY (its own Arrow Flip), so
    the Frame lane's scan runs polars-free end to end. The temp-CSV
    fallback (older goldencheck) bridges to polars for write_csv only.

    Prefers the in-memory `scan_dataframe` entry point (added 2026-05-28
    to skip the write_csv/read_csv round-trip that was 121s of the 10M
    pipeline_prep_quality_scan wall).
    """
    from goldencheck.engine.confidence import apply_confidence_downgrade

    try:
        from goldencheck.engine.scanner import scan_dataframe
    except ImportError:
        scan_dataframe = None  # type: ignore[assignment]

    if scan_dataframe is not None:
        try:
            findings, _ = scan_dataframe(df, domain=domain)
        except Exception:
            if isinstance(df, pl.DataFrame):
                raise
            # Installed goldencheck predates its Arrow Flip (scan_dataframe
            # is polars-only there): bridge and retry. Floor bumps to
            # goldencheck>=3.0 remove this at D6.
            findings, _ = scan_dataframe(pl.from_arrow(df), domain=domain)  # polars-lane: legacy goldencheck (<3.0) scan_dataframe is polars-only; removed at the >=3.0 floor bump
        return apply_confidence_downgrade(findings, llm_boost=False)

    from goldencheck.engine.scanner import scan_file
    if not isinstance(df, pl.DataFrame):  # legacy goldencheck: polars csv path
        df = pl.from_arrow(df)  # type: ignore[assignment]  # polars-lane: legacy goldencheck scan_file csv path is polars-only
    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as tmp:
        df.write_csv(tmp.name)
        tmp_path = Path(tmp.name)
    try:
        findings, _ = scan_file(tmp_path, domain=domain)
        return apply_confidence_downgrade(findings, llm_boost=False)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not delete temp file %s", tmp_path)


def _goldencheck_available() -> bool:
    """Check if goldencheck is installed."""
    try:
        import goldencheck  # noqa: F401
        return True
    except ImportError:
        return False


def _as_arrow_table(df: Any) -> Any:
    """Coerce a frame to a ``pyarrow.Table`` without importing polars.

    The arrow runtime hands us a ``pa.Table`` directly; a polars frame (or
    anything else exposing ``to_arrow``) is coerced via its own method, so this
    stays polars-free."""
    import pyarrow as pa

    if isinstance(df, pa.Table):
        return df
    _to_arrow = getattr(df, "to_arrow", None)
    return _to_arrow() if callable(_to_arrow) else pa.table(df)


def compute_quality_scores(
    df: Any,
    row_id_col: str = "__row_id__",
) -> dict[tuple[int, str], float] | None:
    """Per-cell quality weights for quality-weighted survivorship, keyed by
    ``(__row_id__, column)`` so the golden-record builders prefer the
    higher-quality value when merging a cluster (e.g. ``"California"`` over
    ``"Californa"``; a real date over a ``2099`` one).

    Delegates to ``goldencheck.cell_quality`` -- the single source of DQ truth.
    Fail-open: returns ``None`` when goldencheck is absent, too old to expose
    ``cell_quality``, or finds no penalized cells. Callers treat ``None`` as "no
    weighting" and keep the fast survivorship path, so a clean frame has ZERO
    behaviour/perf change -- weighting only kicks in when there are real issues.

    ``cell_quality`` returns positional row indices; we remap them to
    ``row_id_col`` so the builders' ``(row_id, col)`` lookups line up.

    Arrow-native: ``cell_quality`` itself takes a ``pa.Table``, so this runs
    unchanged on a polars-free install (weighting must NOT depend on the
    optional ``[polars]`` extra -- that silently changed survivorship)."""
    if not _goldencheck_available():
        return None
    tbl = _as_arrow_table(df)
    if row_id_col not in tbl.column_names:
        return None
    try:
        from goldencheck import cell_quality
    except ImportError:
        return None  # older goldencheck without the per-cell API

    try:
        positional = cell_quality(tbl)
    except Exception:  # noqa: BLE001 - never let DQ scoring break a dedupe run
        logger.debug("goldencheck.cell_quality failed; skipping quality weighting", exc_info=True)
        return None
    if not positional:
        return None

    row_ids = tbl.column(row_id_col).to_pylist()
    scores: dict[tuple[int, str], float] = {}
    for (idx, col), weight in positional.items():
        if 0 <= idx < len(row_ids) and row_ids[idx] is not None:
            scores[(int(row_ids[idx]), col)] = weight
    return scores or None


def blocking_risk(df: Any) -> dict[str, float] | None:
    """Per-column "block-shatter risk" for quality-aware blocking.

    `risk[col]` is the fraction of rows whose value is an edit-distance variant
    of a more-frequent value in that (string) column -- the records that would
    shard off their canonical exact block and be lost to recall. Derived
    fail-open by reusing `goldencheck.cell_quality`: every penalized cell in a
    string column is such a fuzzy variant (the date/future-dated penalties live
    on non-string columns and are excluded here).

    Returns ``None`` when goldencheck is absent, too old, or the data is clean --
    callers treat that as "no risk" and leave blocking unchanged."""
    if not _goldencheck_available():
        return None
    try:
        from goldencheck import cell_quality
    except ImportError:
        return None
    # Arrow-native: GoldenMatch is polars-free, so operate on a pyarrow.Table.
    # cell_quality is itself arrow-native.
    import pyarrow as pa

    tbl = _as_arrow_table(df)
    n = tbl.num_rows
    if n == 0:
        return None
    try:
        positional = cell_quality(tbl)
    except Exception:  # noqa: BLE001 - never let DQ scoring break auto-config
        logger.debug("goldencheck.cell_quality failed; skipping blocking risk", exc_info=True)
        return None
    if not positional:
        return None

    string_cols = {
        f.name
        for f in tbl.schema
        if pa.types.is_string(f.type) or pa.types.is_large_string(f.type)
    }
    counts: dict[str, int] = {}
    for (_idx, col), _weight in positional.items():
        if col in string_cols:
            counts[col] = counts.get(col, 0) + 1
    if not counts:
        return None
    return {col: cnt / n for col, cnt in counts.items()}


def fd_identity_scores(df: pl.DataFrame) -> dict[str, float] | None:
    """Per-column data-driven "identity anchor" strength for FD-driven negative
    evidence (door #3). ``d[col]`` is the strongest functional dependency the
    column supports as a determinant (1.0 for a strict FD, ``1 - violations/rows``
    for an approximate one) -- a column that determines other columns is, by
    construction, a discriminative entity attribute, so disagreement on it is
    negative evidence.

    Delegates to ``goldencheck.functional_dependencies``. Fail-open: ``None`` when
    goldencheck is absent/too old or no FDs are found.

    Note: perfectly-unique keys (cardinality 1.0) are NOT surfaced -- FD discovery
    excludes them as trivial determinants. The complementary signal for those is
    format/structure consistency (a separate door); this catches identity anchors
    with cardinality in [0.5, 1.0) that the name heuristic misses."""
    if not _goldencheck_available():
        return None
    try:
        from goldencheck import functional_dependencies
    except ImportError:
        return None  # older goldencheck without the FD API
    try:
        fds = functional_dependencies(df)
    except Exception:  # noqa: BLE001 - never let FD discovery break auto-config
        logger.debug("goldencheck.functional_dependencies failed; skipping", exc_info=True)
        return None
    if not fds:
        return None
    # one record per determinant; confidence is already the max it supports.
    return {fd.determinant: fd.confidence for fd in fds} or None


def row_quality_floor(
    df: pl.DataFrame,
    row_id_col: str = "__row_id__",
) -> dict[int, float] | None:
    """Per-row quality floor for quality-gated review routing (door #5).

    ``floor[row_id]`` is the **worst** cell quality in that row (min over its
    penalized cells) -- one suspect cell is enough to warrant a steward look.
    Sparse: only rows with a penalized cell appear; callers treat a missing row
    as 1.0 (clean). Reuses ``goldencheck.cell_quality``.

    Fail-open: ``None`` when goldencheck is absent, the row-id column is missing
    (some review surfaces reconstruct the frame), or the data is clean -- the
    caller then leaves review gating unchanged."""
    if not _goldencheck_available() or row_id_col not in df.columns:
        return None
    try:
        from goldencheck import cell_quality
    except ImportError:
        return None
    try:
        positional = cell_quality(df)
    except Exception:  # noqa: BLE001 - never let DQ scoring break review gating
        logger.debug("goldencheck.cell_quality failed; skipping review quality gate", exc_info=True)
        return None
    if not positional:
        return None

    row_ids = df[row_id_col].to_list()
    floor: dict[int, float] = {}
    for (idx, _col), weight in positional.items():
        if 0 <= idx < len(row_ids) and row_ids[idx] is not None:
            rid = int(row_ids[idx])
            if weight < floor.get(rid, 1.0):
                floor[rid] = weight
    return floor or None


def run_quality_check(
    df,  # pl.DataFrame | pa.Table (A1: scan arrow-native; lane preserved)
    config=None,
) -> tuple:
    """Run GoldenCheck scan + fix if available.

    Returns (fixed_df, list_of_fixes) matching autofix format.
    Falls back gracefully if goldencheck is not installed.
    """
    if not _goldencheck_available():
        return df, []

    # Parse config
    enabled = True
    mode = "announced"
    fix_mode = "safe"
    domain = None

    if config is not None:
        mode = getattr(config, "mode", "announced")
        fix_mode = getattr(config, "fix_mode", "safe")
        domain = getattr(config, "domain", None)
        enabled = getattr(config, "enabled", True)

    if not enabled or mode == "disabled":
        return df, []

    if fix_mode == "none":
        # Scan only, no fixes
        return _scan_only(df, mode, domain)

    return _scan_and_fix(df, mode, fix_mode, domain)


def _scan_only(
    df,  # pl.DataFrame | pa.Table (scan is arrow-native; passthrough return)
    mode: str,
    domain: str | None,
) -> tuple:
    """Run GoldenCheck scan without fixes. Reports findings."""
    from goldencheck.models.finding import Severity

    findings = _scan_findings(df, domain=domain)

    errors = sum(1 for f in findings if f.severity == Severity.ERROR)
    warnings = sum(1 for f in findings if f.severity == Severity.WARNING)

    if mode == "announced":
        logger.info(
            "GoldenCheck: %d issues found (%d errors, %d warnings)",
            len(findings), errors, warnings,
        )

    # Return findings as dicts so callers (MCP tools) can inspect them
    issues = []
    for f in findings:
        issues.append({
            # goldencheck's Finding dataclass exposes `check` and
            # `affected_rows` (see goldencheck/models/finding.py); the
            # `rule_id`/`rows_affected` names used previously don't exist
            # and raised AttributeError, which the caller swallowed as a
            # quality-scan warning. The serialized dict keys stay
            # "rule"/"rows_affected" (the MCP scan_quality contract).
            "rule": f.check,
            # Severity is goldencheck's IntEnum (INFO=1/WARNING=2/ERROR=3),
            # so `.value` is an int — but consumers compare against the
            # lowercase name (the web router does
            # `i["severity"].lower() == "error"`). Serialize the name, not the
            # int, so `severity` is always a string like "warning"/"error".
            "severity": (
                f.severity.name.lower()
                if hasattr(f.severity, "name")
                else str(f.severity).lower()
            ),
            "column": f.column,
            "message": f.message,
            "rows_affected": f.affected_rows,
            "confidence": round(f.confidence, 2) if hasattr(f, "confidence") else None,
        })

    return df, issues


def _scan_and_fix(
    df,  # pl.DataFrame | pa.Table
    mode: str,
    fix_mode: str,
    domain: str | None,
) -> tuple:
    """Run GoldenCheck scan + apply fixes.

    A1: the SCAN runs arrow-native on a pa.Table; ``apply_fixes`` is the
    single remaining polars surface in goldencheck's fix engine (goldencheck's
    fixer is polars-native -- its ``[polars]`` extra), so the bridge narrows to
    exactly that call, and only when the scan found anything (a clean frame
    stays polars-free).

    Polars-absent degradation (zero-config arrow eviction): on the arrow lane
    when polars is not importable, keep the arrow-native SCAN but SKIP auto-fix,
    degrading to scan-only (report the detected issues, apply none) instead of
    crashing -- auto-fix on the arrow lane requires ``goldenmatch[polars]``. The
    polars-present path is byte-identical to before.
    """
    import pyarrow as _pa  # noqa: PLC0415
    from goldencheck.engine.fixer import apply_fixes

    findings = _scan_findings(df, domain=domain)

    # `isinstance(df, pa.Table)` is the arrow-lane discriminator and never imports
    # polars (pyarrow is always present). A non-arrow frame is the polars lane.
    _is_arrow = isinstance(df, _pa.Table)

    if not findings and _is_arrow:
        return df, []

    if _is_arrow:
        try:
            import polars as _pl_fix  # noqa: PLC0415
        except ImportError:
            _warn_quality_fix_needs_polars_once()
            return _scan_only(df, mode, domain)
        _df_pl = _pl_fix.from_arrow(df)
    else:
        _df_pl = df  # already a polars frame

    fixed_df, report = apply_fixes(_df_pl, findings, mode=fix_mode)
    if _is_arrow:
        fixed_df = fixed_df.to_arrow()  # stay on the caller's lane

    # Convert to autofix-compatible format
    fixes = []
    for entry in report.entries:
        fixes.append({
            "fix": f"goldencheck:{entry.fix_type}",
            "column": entry.column,
            "rows_affected": entry.rows_affected,
            "detail": (
                f"{entry.fix_type}: {entry.rows_affected} rows"
                + (f" (e.g., {entry.sample_before[0]} → {entry.sample_after[0]})"
                   if entry.sample_before and entry.sample_after else "")
            ),
        })

    if mode == "announced" and fixes:
        # Data changed before matching: worth recording (result.notices, the
        # summary under --verbose), not worth a line on every default run. A
        # scan that changed nothing says nothing (ADR 0071).
        from goldenmatch.output.contract.run import notice

        notice(
            "GM-I001",
            fixes=len(fixes),
            fix_types=", ".join(sorted({e.fix_type for e in report.entries})),
        )

    return fixed_df, fixes
