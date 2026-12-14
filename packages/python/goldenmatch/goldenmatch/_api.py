"""Clean top-level API for GoldenMatch.

Designed for discoverability by coding AIs and human developers.
Thin convenience layer over the existing pipeline modules.

Usage:
    import goldenmatch as gm

    result = gm.dedupe("data.csv", exact=["email"], fuzzy={"name": 0.85})
    result.to_csv("output.csv")  # result frames are pa.Table (v3.0.0)
"""
from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from goldenmatch._polars_lazy import pl

# Imported at module level so tests can patch goldenmatch._api.auto_configure_df.
# The lazy import guard inside each function is kept for cycle safety — this
# top-level import is a re-export alias that tests can mock.
try:
    from goldenmatch.core.autoconfig import auto_configure_df
except ImportError:  # pragma: no cover
    auto_configure_df = None  # type: ignore[assignment]

# SplinkConversion/SplinkConversionError are re-exported alongside
# from_splink() below; they are lightweight dataclass/exception types (no
# heavy deps beyond config.schemas / core.probabilistic, both already
# imported transitively). The redundant alias marks the exception as an
# explicit re-export (it is not otherwise referenced in this module).
from goldenmatch.config.from_splink import (
    SplinkConversion,
)
from goldenmatch.config.from_splink import (
    SplinkConversionError as SplinkConversionError,
)

# MigrationResult/SplinkUpgradeError re-exported alongside
# upgrade_splink_conversion() below, mirroring the SplinkConversion pattern
# above -- lightweight dataclass/exception types, no heavy deps beyond
# config.splink_upgrade (which is itself import-light; the measurement
# stage's dedupe_df pull is lazy-imported inside the function body).
from goldenmatch.config.splink_upgrade import (
    MigrationResult,
)
from goldenmatch.config.splink_upgrade import (
    SplinkUpgradeError as SplinkUpgradeError,
)
from goldenmatch.core.autoconfig_verify import PostflightReport
from goldenmatch.core.diagnostics import guard_entrypoint

if TYPE_CHECKING:
    from goldenmatch.core._native_loader import NativeDispatchSummary
    from goldenmatch.core.memory.corrections import CorrectionStats
    from goldenmatch.core.recall_certificate import RecallEstimate

logger = logging.getLogger(__name__)


def _capture_run(event: str, df: Any, config: Any, *, had_reference: bool) -> None:
    """Emit an anonymous, PII-free usage event for a library run (opt-in only).

    Derives ONLY coarse scalars (scale band, backend, counts) -- never column
    names, values, or paths. Wrapped so analytics can never break a real run.
    """
    try:
        from goldenmatch.core._native_loader import native_available
        from goldenmatch.core.analytics import capture, scale_bucket

        mks = config.get_matchkeys() if hasattr(config, "get_matchkeys") else []
        capture(event, {
            "surface": "library",
            "row_bucket": scale_bucket(df.height),
            "backend": getattr(config, "backend", None) or "polars-direct",
            "matchkey_count": len(mks),
            "native_available": native_available(),
            "had_reference": had_reference,
            "planning_effort": getattr(config, "planning_effort", None) or "normal",
        })
    except Exception:  # noqa: BLE001 - analytics is never load-bearing
        pass


def _run_config_lint(df: Any, config: Any) -> list:
    """Pre-flight lint of the RESOLVED config against the data shape.

    Default ``warn``: logs each finding (with its doc anchor) and returns them
    to attach to the result; never blocks. ``GOLDENMATCH_CONFIG_LINT=strict``
    refuses on error-severity findings; ``off`` skips. Fail-open: a lint error
    never breaks the run -- only an explicit strict refusal does.
    """
    mode = os.environ.get("GOLDENMATCH_CONFIG_LINT", "warn").strip().lower()
    if mode in ("0", "off", "false", "no", "disabled"):
        return []
    try:
        from goldenmatch.core import config_lint as cl
        findings = cl.lint(config, cl.build_lint_input(df, config))
    except Exception as _lint_exc:  # noqa: BLE001 - linting must never break a run
        logger.debug("config-lint skipped (build/run error)", exc_info=True)
        # The linter itself crashing is an anomaly (not the user's config being
        # bad -- that surfaces as findings, below). Prompt an issue, but never
        # let diagnostics break the run.
        from goldenmatch.core.diagnostics import report_unexpected
        report_unexpected(_lint_exc, category="config-lint",
                          summary="the config linter crashed (linting was skipped)")
        return []
    for f in findings:
        logger.warning(
            "config-lint [%s] %s (rule=%s; see %s)",
            f.severity.value, f.message, f.rule_id, f.doc_anchor,
        )
    if mode == "strict":
        from goldenmatch.core.config_lint import ConfigLintError, Severity
        errors = [f for f in findings if f.severity == Severity.ERROR]
        if errors:
            raise ConfigLintError(errors)
    return findings


def _attach_memory_to_postflight(
    postflight_report: PostflightReport | None,
    memory_stats: CorrectionStats | None,
) -> PostflightReport | None:
    """Attach memory_stats onto the postflight report so str(report) renders
    a 'Memory:' line. Creates an empty report when memory ran but no
    postflight ran (explicit-config path), so the rendering is always
    reachable via ``result.postflight_report``.

    Returns None only when both the report and memory_stats are absent.
    """
    if memory_stats is None:
        return postflight_report
    if postflight_report is None:
        postflight_report = PostflightReport()
    postflight_report.memory_stats = memory_stats
    return postflight_report


def _detect_llm_provider() -> str | None:
    """Auto-detect LLM provider from environment variables."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    return None


# -- W5c: type-agnostic result-frame accessors ------------------------------
# The v3.0.0 flip turns the result frames into pa.Table; these helpers make
# every result surface (_repr_html_, to_csv, counts) work on BOTH types now,
# so the flip is a field-type change rather than a method rewrite.


def _to_result_table(obj: Any) -> Any:
    """v3.0.0: result frames are pa.Table. The pipeline's internal frames
    convert here (polars .to_arrow() zero-copy); pa.Table passes through.
    Migration guide: wrap with pl.from_arrow(...) for the old type."""
    if obj is None:
        return None
    if hasattr(obj, "num_rows"):  # already a pa.Table
        return obj
    return obj.to_arrow()


def _user_table(obj: Any, originals: Any = None) -> Any:
    """A pipeline result frame as the user sees it: a pa.Table without the
    pipeline's working columns (#2991), and -- for input records, when the run
    kept them -- with the values as entered rather than standardized (#3003).
    See ``core/output_tables``."""
    from goldenmatch.core.output_tables import restore_original_values, strip_pipeline_internals

    return strip_pipeline_internals(restore_original_values(_to_result_table(obj), originals))


def _frame_height(obj: Any) -> int:
    return obj.num_rows if hasattr(obj, "num_rows") else obj.height


def _frame_columns(obj: Any) -> list[str]:
    return list(obj.column_names) if hasattr(obj, "column_names") else list(obj.columns)


def _frame_head_dicts(obj: Any, cols: list[str], n: int) -> list[dict]:
    if hasattr(obj, "num_rows"):  # pa.Table
        return obj.select(cols).slice(0, n).to_pylist()
    return obj.select(cols).head(n).to_dicts()


def _frame_write_csv(obj: Any, path: Any) -> None:
    if hasattr(obj, "num_rows"):  # pa.Table
        from pyarrow import csv as _pacsv

        # pyarrow.csv re-exports write_csv at runtime but doesn't list it in
        # __all__, so pyright flags reportPrivateImportUsage on the attribute.
        _pacsv.write_csv(obj, str(path))  # pyright: ignore[reportPrivateImportUsage]
        return
    obj.write_csv(path)


def _frame_write_parquet(obj: Any, path: Any) -> int:
    """Write a polars DataFrame / pa.Table result frame to parquet; return its
    row count. Used by ``dedupe_to_parquet``'s in-memory fallback."""
    if hasattr(obj, "num_rows"):  # pa.Table
        import pyarrow.parquet as _pq

        _pq.write_table(obj, str(path))
        return int(obj.num_rows)
    obj.write_parquet(str(path))
    return int(obj.height)


_R = TypeVar("_R")


def _run_contract(fn: Callable[..., _R]) -> Callable[..., _R]:
    """Run ``fn`` inside a notice-collecting run context and attach what it
    collected (notices, auto-config confidence, wall time) to the result it
    returns (ADR 0071). Warning-level notices also print to stderr once per
    process unless output is quiet."""
    import functools
    import time

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> _R:
        from goldenmatch.output.contract.run import current_run_context, run_context

        t0 = time.perf_counter()
        # A call nested in another run (the auto-config controller scoring a
        # sample) keeps its notices to itself and prints nothing.
        with run_context(echo=current_run_context() is None) as ctx:
            result = fn(*args, **kwargs)
        if isinstance(result, (DedupeResult, MatchResult)):
            result.notices = list(ctx.notices)
            result.confidence = ctx.confidence
            result.elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return result

    return wrapper


@dataclass
class DedupeResult:
    """Result of a deduplication run.

    Attributes:
        golden: DataFrame of golden (canonical) records.
        clusters: Dict of cluster_id -> cluster info (members, pair_scores, confidence).
        dupes: DataFrame of duplicate records.
        unique: DataFrame of unique (non-duplicate) records.
        stats: Summary statistics (total_records, total_clusters, match_rate, etc.).
        scored_pairs: All scored pairs as canonical (min_id, max_id, score),
            sorted by id pair, max-score deduped. The full scored set -- includes
            pairs that auto-split later removed from clusters (a superset of the
            per-cluster pair_scores when oversized clusters split).
        config: The GoldenMatchConfig used for this run.
    """
    golden: Any | None = None  # pa.Table (v3.0.0)
    # Intentional field->property shadow: this annotation keeps `clusters` a
    # constructor kwarg + dataclass field; the property below (same name) is the
    # C-safe lazy accessor. pyright flags the shadow (reportRedeclaration) and
    # the field default vs the property type (reportAssignmentType); both are the
    # known idiom, suppressed here like the ruff F811 on the property.
    clusters: dict[int, dict] = field(default_factory=dict)  # pyright: ignore[reportRedeclaration, reportAssignmentType]
    dupes: Any | None = None  # pa.Table (v3.0.0)
    unique: Any | None = None  # pa.Table (v3.0.0)
    stats: dict = field(default_factory=dict)
    # Intentional field->property shadow (same idiom as `clusters` above): the
    # annotation keeps `scored_pairs` a constructor kwarg + dataclass field; the
    # property below (same name) is the lazy accessor. #2417.
    #
    # The CONSTRUCTOR type is Optional because `None` is a meaningful input --
    # it means "lazy, read `_scored_pairs_table`", which is what the pipeline
    # passes on the B2c FS path. The READ type is not: the property below always
    # returns a real `list`, so consumers never see None.
    scored_pairs: list[tuple[int, int, float]] | None = field(default_factory=list)  # pyright: ignore[reportRedeclaration, reportAssignmentType]
    # Arrow backing for the lazy `scored_pairs` (#2417). Set by the B2c FS path;
    # None elsewhere, where `scored_pairs` is already a real list.
    _scored_pairs_table: Any = None
    # Probabilistic pairs in [review_threshold, link_threshold). They are
    # attached for stewardship and never participate in clustering.
    review_pairs: list[tuple[int, int, float]] = field(default_factory=list)
    config: Any = None
    postflight_report: PostflightReport | None = None
    # Note: memory_stats is also attached to postflight_report.memory_stats by
    # _attach_memory_to_postflight. The duplication is intentional — converting
    # this field to a property delegating to postflight_report would break the
    # pipeline's direct field assignment pattern. Single source of truth would
    # require refactoring _attach_memory_to_postflight; tracked as follow-up.
    memory_stats: CorrectionStats | None = None
    # Unsupervised recall estimate (capture-recapture over decorrelated
    # matchkey/pass systems). Populated only when dedupe_df(..., certify=True);
    # None otherwise. The audit-calibrated SAFE lower bound stays evaluate-only
    # (it needs a labelled sample). See goldenmatch.core.recall_certificate.
    recall_certificate: RecallEstimate | None = None
    # Pre-flight config-lint findings (data-shape warnings on the resolved
    # config; goldenmatch.core.config_lint.Finding). Empty unless the linter
    # flagged something. Advisory in the default warn mode.
    lint_findings: list = field(default_factory=list)
    # Identity-graph resolution summary for THIS run (#1913): counts of
    # created / absorbed / merged identities + edges/events written, when
    # config.identity.enabled routed clustering through the durable identity
    # store. None when identity resolution was disabled or skipped (the
    # additive default). Mirrors the pipeline result's identity_summary so
    # callers -- and the goldenmatch-pg gm_resolve bridge -- can read the
    # write outcome off the public result without reaching into the pipeline
    # dict.
    identity_summary: dict | None = None
    # Native-kernel dispatch summary for THIS run (#1048, #957): did the scoring
    # hot path dispatch to the Rust kernel, or fall back to pure Python?
    # `result.native.hot_path_native` confirms dispatch directly instead of
    # inferring it from wall-clock. None only if telemetry capture was skipped.
    native: NativeDispatchSummary | None = None
    llm_cost: dict | None = None  # {llm_calls, llm_tokens, llm_usd} when the LLM scorer ran; else None
    # Throughput-tier posture (#1083): populated when dedupe_df(..., throughput=...)
    # ran the sketch-then-verify branch. Contains the LSH-theoretic expected_recall,
    # reduction_ratio, candidate/verified pair counts, and the banding params used.
    # None on all normal (accuracy-tier) runs — the no-op guarantee is tested.
    throughput_posture: dict | None = None
    # Config-suggestion (healer) surface output. Both hold SERIALIZED DICTS in the
    # serialize_suggestions wire shape (id/kind/target/rationale/verified/patch),
    # NOT raw Suggestion objects. `suggestions`: default-path = unverified
    # candidates when the free headroom trigger fires (else []); suggest=True =
    # verified candidates. `heal_trail`: the auditable applied-suggestion trail
    # when heal=True (else None).
    suggestions: list = field(default_factory=list)
    heal_trail: list | None = None
    # Fused-routing run-outcome markers (spec 2026-07-09). Originate in the
    # pipeline result dict; surfaced here (not in serialize_telemetry, which
    # never receives the result dict) so a caller/telemetry can observe the
    # fused path. `golden_fused_used`: the fused golden kernel genuinely built
    # this run's golden records (vs a silent decline to classic).
    # `match_fused_capacity_mode`: the run short-circuited to the fused match
    # kernel under est-RSS pressure and therefore SHED scored_pairs + cluster
    # confidence/bottleneck/lineage (clusters + golden stay byte-identical to
    # classic). The marker makes that capacity-survival tradeoff never silent.
    golden_fused_used: bool = False
    match_fused_capacity_mode: bool = False
    # `scored_pairs_shed`: the FS columnar-cluster path (#1811 B2c,
    # `GOLDENMATCH_FS_COLUMNAR_CLUSTER`) SHED `scored_pairs` above
    # `GOLDENMATCH_FS_SCORED_PAIRS_MAX` to keep the driver off the O(pairs) list
    # at scale (#2006). `clusters`/`golden`/`dupes`/`unique` are unaffected --
    # only the steward-facing raw pair list is empty. Never silent (this marker).
    scored_pairs_shed: bool = False
    # Closed-loop refit suggestion (D2, `dedupe_df(..., auto_refit=...)`). A
    # `goldenmatch.core.refit.RefitResult` when this run's confident corrections
    # yielded a refined Fellegi-Sunter model; None otherwise (auto_refit off, no
    # probabilistic matchkey, no memory store, or no confident labels). In
    # `auto_refit="apply"` mode the refined model was ALSO persisted and this
    # result is the second pass that used it; `config`'s probabilistic matchkey
    # then carries the applied `model_path`.
    refit_suggestion: Any | None = None
    # Run-summary contract (ADR 0071). `notices`: what the user should know about
    # this run, each a catalog entry {code, slug, level, message, fix}.
    # `confidence`: the auto-config verdict {level: green|amber|red, reason}, or
    # None when the run used an explicit config. `outputs`: files written,
    # [{kind, path, description}]. Read them together via `to_dict()`.
    notices: list = field(default_factory=list)
    confidence: dict | None = None
    outputs: list = field(default_factory=list)
    elapsed_ms: int | None = None

    # `clusters` (annotated above so it stays a constructor kwarg) is exposed as
    # a lazy, C-SAFE property. The frames-out path stores a ``LazyClusterDict``
    # whose underlying dict storage is EMPTY until a Python content method fires
    # ``_ensure()``. Python-level reads (``.items()``/``[k]``/``len``) build it,
    # but C-level consumers read the raw storage DIRECTLY and bypass those
    # overrides -- pyo3 ``.extract::<HashMap>()`` in the goldenmatch-pg bridge
    # (``dedupe_clusters``), ``json.dumps`` (empty-dict fast path via
    # ``PyDict_GET_SIZE``), ``PyDict_Next`` -- so they silently observe ZERO
    # clusters. That is the pg ``p4_typed`` smoke's "size-2 cluster, got 0". The
    # getter materializes a LazyClusterDict to a PLAIN dict once, on first read,
    # so any consumer (C or Python) sees real contents; a result whose
    # ``.clusters`` is never read never pays the build (the frames-out win).
    @property
    def clusters(self) -> dict[int, dict]:  # noqa: F811  (intentional field->property shadow; the field above keeps `clusters` a constructor kwarg)
        raw = self.__dict__.get("_clusters", None)
        if type(raw) is dict:
            return raw  # already a plain dict -- no copy, no rebuild
        # LazyClusterDict (or a missing/None slot): materialize once. dict()
        # fires the Python-level items()/_ensure path, so the plain dict we
        # cache back carries the real cluster contents.
        materialized: dict[int, dict] = dict(raw) if raw is not None else {}
        self.__dict__["_clusters"] = materialized
        return materialized

    @clusters.setter
    def clusters(self, value: Any) -> None:  # noqa: F811  (setter for the field->property shadow above)
        # On a plain ``DedupeResult(...)`` with no ``clusters=`` kwarg, dataclass
        # passes THIS property object as the "default" (the field default was
        # shadowed by the property); normalize that -- and None -- to ``{}``.
        if value is None or isinstance(value, property):
            value = {}
        self.__dict__["_clusters"] = value

    # `scored_pairs` is the SAME field->property lazy idiom as `clusters` above,
    # for the same reason at a different scale (#2417). The B2c FS path keeps
    # the pair stream columnar through scoring and clustering, then used to
    # rebuild the whole `list[tuple]` post-cluster just to populate this field.
    # MEASURED: ~168 B/pair resident (~192 B/pair peak) vs ~24 B/pair for the
    # Arrow table it comes from -- 7x -- and `GOLDENMATCH_FS_SCORED_PAIRS_MAX`
    # defaults to 50,000,000, so that permitted an ~8.4 GB list. On the
    # `dedupe_df` + identity path NOTHING reads it (`resolve_clusters` takes it
    # for signature compatibility only and works off `pair_score_view`), so the
    # cost was pure waste there.
    #
    # The getter caches a REAL `list`, so `isinstance(r.scored_pairs, list)` and
    # `r.scored_pairs == []` behave exactly as before -- a lazy sequence
    # stand-in would not (`== []` would read True until first access).
    @property
    def scored_pairs(self) -> list[tuple[int, int, float]]:  # noqa: F811  (intentional field->property shadow; see `clusters`)
        raw = self.__dict__.get("_scored_pairs", None)
        if type(raw) is list:
            return raw
        from goldenmatch.core.pairs import scored_pairs_from_table

        materialized = scored_pairs_from_table(
            self.__dict__.get("_scored_pairs_table")
        )
        self.__dict__["_scored_pairs"] = materialized
        return materialized

    @scored_pairs.setter
    def scored_pairs(self, value: Any) -> None:  # noqa: F811  (setter for the field->property shadow above)
        # Same dataclass-default normalization as `clusters`: with no
        # `scored_pairs=` kwarg the property object itself arrives as the
        # "default". `None` means "lazy -- read `_scored_pairs_table`", so it is
        # deliberately NOT normalized to [].
        if isinstance(value, property):
            value = []
        self.__dict__["_scored_pairs"] = value

    @property
    def deduplicated(self) -> Any:
        """One row per real-world entity: the golden records plus the unique ones.

        ``golden`` alone holds only the entities that had duplicates; this is the
        record list with the duplicates removed. Every row carries
        ``__cluster_id__``; values are post-standardization. (#2991)
        """
        from goldenmatch.core.output_tables import deduplicated_table

        return deduplicated_table(self.golden, self.unique, self.clusters)

    def to_csv(self, path: str, which: str = "golden") -> Path:
        """Write results to CSV.

        Args:
            path: Output file path.
            which: Which result to write: "golden", "deduplicated", "dupes",
                "unique", or "all" (all four, as ``<stem>_<which>.csv``).
        """
        valid = ("golden", "deduplicated", "dupes", "unique", "all")
        if which not in valid:
            raise ValueError(f"which must be one of {valid}, got {which!r}")
        p = Path(path)
        if which == "deduplicated":
            dedup = self.deduplicated
            if dedup is not None:
                _frame_write_csv(dedup, p)
        elif which == "golden" and self.golden is not None:
            _frame_write_csv(self.golden, p)
        elif which == "dupes" and self.dupes is not None:
            _frame_write_csv(self.dupes, p)
        elif which == "unique" and self.unique is not None:
            _frame_write_csv(self.unique, p)
        elif which == "all":
            stem = p.stem
            parent = p.parent
            if self.golden is not None:
                _frame_write_csv(self.golden, parent / f"{stem}_golden.csv")
            dedup = self.deduplicated
            if dedup is not None:
                _frame_write_csv(dedup, parent / f"{stem}_deduplicated.csv")
            if self.dupes is not None:
                _frame_write_csv(self.dupes, parent / f"{stem}_dupes.csv")
            if self.unique is not None:
                _frame_write_csv(self.unique, parent / f"{stem}_unique.csv")
        return p

    @property
    def match_rate(self) -> float:
        """Percentage of records that are duplicates."""
        return self.stats.get("match_rate", 0.0)

    @property
    def total_records(self) -> int:
        return self.stats.get("total_records", 0)

    @property
    def total_clusters(self) -> int:
        """Duplicate groups: clusters with two or more records. See ``total_entities``."""
        return self.stats.get("total_clusters", 0)

    @property
    def total_entities(self) -> int:
        """Distinct real-world entities: duplicate groups plus unmatched records.

        Equals ``len(result.clusters)`` and the rows of ``result.deduplicated``.
        """
        return self.stats.get("total_entities", 0)

    def to_dict(self) -> dict:
        """The run summary (``goldenmatch.run-summary/v1``), JSON-safe.

        Counts, confidence, notices and files written. The records themselves
        stay on ``golden`` / ``deduplicated`` / ``clusters``."""
        from goldenmatch.output.contract.run import build_summary

        return build_summary(
            "dedupe",
            records=self.total_records,
            entities=self.total_entities,
            duplicate_groups=self.total_clusters,
            matched_records=int(self.stats.get("matched_records", 0)),
            confidence=self.confidence,
            notices=self.notices,
            outputs=self.outputs,
            elapsed_ms=self.elapsed_ms,
        )

    def summary(self, *, verbose: bool = False) -> str:
        """The run summary as text: what happened, how confident, what to know."""
        from goldenmatch.output.contract import render_summary_text

        return render_summary_text(self.to_dict(), verbose=verbose)

    def __str__(self) -> str:
        return self.summary()

    def __repr__(self) -> str:
        conf = f", confidence={self.confidence['level']}" if self.confidence else ""
        return (
            f"DedupeResult(records={self.total_records}, "
            f"entities={self.total_entities}, "
            f"duplicate_groups={self.total_clusters}, "
            f"match_rate={self.match_rate:.1%}{conf})"
        )

    def _repr_html_(self) -> str:
        """Rich HTML display for Jupyter notebooks."""
        rows = [
            ("Total Records", str(self.total_records)),
            ("Entities", str(self.total_entities)),
            ("Duplicate groups", str(self.total_clusters)),
            ("Match Rate", f"{self.match_rate:.1%}"),
            ("Duplicates", str(_frame_height(self.dupes)) if self.dupes is not None else "0"),
            ("Unique", str(_frame_height(self.unique)) if self.unique is not None else "0"),
        ]
        html = "<h3>GoldenMatch Dedupe Result</h3>"
        html += '<table style="border-collapse:collapse">'
        for label, val in rows:
            html += f'<tr><td style="padding:4px 12px;font-weight:bold">{label}</td>'
            html += f'<td style="padding:4px 12px">{val}</td></tr>'
        html += "</table>"
        if self.golden is not None and _frame_height(self.golden) > 0:
            html += "<h4>Golden Records (first 10)</h4>"
            display_cols = [c for c in _frame_columns(self.golden) if not c.startswith("__")][:6]
            html += '<table style="border-collapse:collapse;border:1px solid #ddd">'
            html += "<tr>" + "".join(
                f'<th style="padding:4px 8px;border:1px solid #ddd;background:#f5f5f5">{c}</th>'
                for c in display_cols
            ) + "</tr>"
            for row in _frame_head_dicts(self.golden, display_cols, 10):
                html += "<tr>" + "".join(
                    f'<td style="padding:4px 8px;border:1px solid #ddd">{row.get(c, "")}</td>'
                    for c in display_cols
                ) + "</tr>"
            html += "</table>"
        return html


@dataclass
class MatchResult:
    """Result of a list-match run.

    Attributes:
        matched: DataFrame of matched target records with scores.
        unmatched: DataFrame of unmatched target records.
        stats: Summary statistics.
    """
    matched: Any | None = None  # pa.Table (v3.0.0)
    unmatched: Any | None = None  # pa.Table (v3.0.0)
    stats: dict = field(default_factory=dict)
    review_pairs: list[tuple[int, int, float]] = field(default_factory=list)
    postflight_report: PostflightReport | None = None
    # See DedupeResult.memory_stats note — same intentional duplication.
    memory_stats: CorrectionStats | None = None
    # Pre-flight config-lint findings (see DedupeResult.lint_findings).
    lint_findings: list = field(default_factory=list)
    # Native-kernel dispatch summary for THIS run (see DedupeResult.native).
    native: NativeDispatchSummary | None = None
    # Run-summary contract (ADR 0071). `notices`: what the user should know about
    # this run, each a catalog entry {code, slug, level, message, fix}.
    # `confidence`: the auto-config verdict {level: green|amber|red, reason}, or
    # None when the run used an explicit config. `outputs`: files written,
    # [{kind, path, description}]. Read them together via `to_dict()`.
    notices: list = field(default_factory=list)
    confidence: dict | None = None
    outputs: list = field(default_factory=list)
    elapsed_ms: int | None = None

    def to_dict(self) -> dict:
        """The run summary (``goldenmatch.run-summary/v1``), JSON-safe."""
        from goldenmatch.output.contract.run import build_summary

        n_matched, n_unmatched = _match_counts(self.matched, self.unmatched)
        return build_summary(
            "match",
            records=n_matched + n_unmatched,
            matched_records=n_matched,
            unmatched_records=n_unmatched,
            confidence=self.confidence,
            notices=self.notices,
            outputs=self.outputs,
            elapsed_ms=self.elapsed_ms,
        )

    def summary(self, *, verbose: bool = False) -> str:
        """The run summary as text: what happened, how confident, what to know."""
        from goldenmatch.output.contract import render_summary_text

        return render_summary_text(self.to_dict(), verbose=verbose)

    def __str__(self) -> str:
        return self.summary()

    def to_csv(self, path: str) -> Path:
        """Write matched results to CSV."""
        p = Path(path)
        if self.matched is not None:
            _frame_write_csv(self.matched, p)
        return p

    def __repr__(self) -> str:
        n_matched = _frame_height(self.matched) if self.matched is not None else 0
        n_unmatched = _frame_height(self.unmatched) if self.unmatched is not None else 0
        return f"MatchResult(matched={n_matched}, unmatched={n_unmatched})"

    def _repr_html_(self) -> str:
        """Rich HTML display for Jupyter notebooks."""
        n_matched = _frame_height(self.matched) if self.matched is not None else 0
        n_unmatched = _frame_height(self.unmatched) if self.unmatched is not None else 0
        html = "<h3>GoldenMatch Match Result</h3>"
        html += f"<p>Matched: {n_matched} | Unmatched: {n_unmatched}</p>"
        if self.matched is not None and _frame_height(self.matched) > 0:
            display_cols = [c for c in _frame_columns(self.matched) if not c.startswith("__")][:6]
            html += '<table style="border-collapse:collapse;border:1px solid #ddd">'
            html += "<tr>" + "".join(
                f'<th style="padding:4px 8px;border:1px solid #ddd;background:#f5f5f5">{c}</th>'
                for c in display_cols
            ) + "</tr>"
            for row in _frame_head_dicts(self.matched, display_cols, 10):
                html += "<tr>" + "".join(
                    f'<td style="padding:4px 8px;border:1px solid #ddd">{row.get(c, "")}</td>'
                    for c in display_cols
                ) + "</tr>"
            html += "</table>"
        return html


def load_config(path: str) -> Any:
    """Load a GoldenMatch YAML config file.

    Args:
        path: Path to YAML config file.

    Returns:
        GoldenMatchConfig Pydantic model.
    """
    from goldenmatch.config.loader import load_config as _load
    return _load(path)


def from_splink(source: dict | str | Path, *, strict: bool = False) -> SplinkConversion:
    """Convert a Splink settings dict / JSON file into a GoldenMatch config.

    See :func:`goldenmatch.config.from_splink.from_splink` for the canonical
    docstring (input shapes, strict semantics, EMResult persistence contract).
    """
    from goldenmatch.config.from_splink import from_splink as _from_splink
    return _from_splink(source, strict=strict)


def upgrade_splink_conversion(
    conversion: SplinkConversion,
    data: pl.DataFrame | str | Path,
    *,
    sample_cap: int = 100_000,
    seed: int = 42,
    splink_clusters: pl.DataFrame | str | Path | None = None,
    labels: pl.DataFrame | str | Path | None = None,
    levers: set[str] | None = None,
    measure: bool = True,
    id_column: str | None = None,
) -> MigrationResult:
    """Run the data-aware upgrade pass over a converted Splink config.

    See :func:`goldenmatch.config.splink_upgrade.upgrade_splink_conversion`
    for the canonical docstring (levers, sampling, measurement contract).
    """
    from goldenmatch.config.splink_upgrade import (
        upgrade_splink_conversion as _upgrade_splink_conversion,
    )
    return _upgrade_splink_conversion(
        conversion,
        data,
        sample_cap=sample_cap,
        seed=seed,
        splink_clusters=splink_clusters,
        labels=labels,
        levers=levers,
        measure=measure,
        id_column=id_column,
    )


@_run_contract
def dedupe(
    *files: str,
    config: str | Any | None = None,
    exact: list[str] | None = None,
    fuzzy: dict[str, float] | None = None,
    blocking: list[str] | None = None,
    threshold: float | None = None,
    llm_scorer: bool = False,
    backend: str | None = None,
    keep_original_values: bool | None = None,
) -> DedupeResult:
    """Deduplicate one or more files.

    Args:
        *files: Paths to CSV/Excel/Parquet files.
        config: Path to YAML config, or a GoldenMatchConfig object, or None for auto-config.
        exact: List of column names for exact matching (e.g., ["email", "phone"]).
        fuzzy: Dict of column name -> threshold for fuzzy matching (e.g., {"name": 0.85}).
        blocking: List of column names for blocking (e.g., ["zip"]).
        threshold: Override fuzzy match threshold for all fields.
        llm_scorer: Enable LLM scoring for borderline pairs (requires OPENAI_API_KEY).
        backend: Processing backend: None (default Polars), "ray", "duckdb".
        keep_original_values: Return ``unique`` / ``dupes`` / ``deduplicated``
            records with the values as entered instead of standardized. ``None``
            (default) keeps them for input up to ``ORIGINAL_VALUES_MAX_ROWS`` rows.

    Returns:
        DedupeResult with golden records, clusters, dupes, unique, and stats.

    Examples:
        # Zero-config
        result = gm.dedupe("customers.csv")

        # Exact + fuzzy
        result = gm.dedupe("customers.csv", exact=["email"], fuzzy={"name": 0.85, "zip": 0.95})

        # With YAML config
        result = gm.dedupe("file1.csv", "file2.csv", config="match.yaml")

        # With LLM scorer
        result = gm.dedupe("products.csv", fuzzy={"title": 0.80}, llm_scorer=True)
    """
    from goldenmatch.core.pipeline import run_dedupe

    file_specs = [(str(f), Path(f).stem) for f in files]
    cfg = _file_dedupe_config(
        file_specs, config, exact, fuzzy, blocking, threshold, llm_scorer, backend
    )
    cfg = _with_keep_original_values(cfg, keep_original_values)

    # Run pipeline
    result = run_dedupe(file_specs, cfg)

    _mem = result.get("memory_stats")
    return DedupeResult(
        golden=_user_table(result.get("golden")),
        clusters=result.get("clusters", {}),
        dupes=_user_table(result.get("dupes"), result.get("original_input")),
        unique=_user_table(result.get("unique"), result.get("original_input")),
        stats=_extract_stats(result),
        # #2417: `scored_pairs` is None on the B2c FS path; the Arrow table
        # is the backing and the property materializes on first read.
        scored_pairs=result.get("scored_pairs"),
        _scored_pairs_table=result.get("scored_pairs_table"),
        review_pairs=result.get("review_pairs", []),
        config=cfg,
        postflight_report=_attach_memory_to_postflight(
            result.get("postflight_report"), _mem
        ),
        memory_stats=_mem,
        identity_summary=result.get("identity_summary"),
        golden_fused_used=bool(result.get("golden_fused_used", False)),
        match_fused_capacity_mode=bool(result.get("match_fused_capacity_mode", False)),
        scored_pairs_shed=bool(result.get("scored_pairs_shed", False)),
    )


def dedupe_to_parquet(
    *files: str,
    out_dir: str,
    config: str | Any | None = None,
    exact: list[str] | None = None,
    fuzzy: dict[str, float] | None = None,
    blocking: list[str] | None = None,
    threshold: float | None = None,
    backend: str | None = None,
    keep_original_values: bool | None = None,
) -> dict:
    """Deduplicate one or more files, writing unique/dupes/golden to parquet in
    ``out_dir`` and returning the paths + counts (never in-memory frames).

    The single-box SCALE entry point. When ``GOLDENMATCH_FS_OUT_OF_CORE=1`` and the
    resolved config is a single Fellegi-Sunter (``probabilistic``) matchkey over
    ``static``/``multi_pass`` blocking, the score → cluster → output back-half runs
    OUT-OF-CORE (the prepared frame is spilled to a DuckDB file, output streamed to
    parquet via ``COPY``), so peak RSS stays bounded and datasets past the ~40M
    in-memory wall complete where ``dedupe()`` OOMs. For any other config it runs
    the in-memory pipeline and writes the returned frames to the same parquet
    layout, so the call always produces the same files.

    Args:
        *files: Paths to CSV/Excel/Parquet files.
        out_dir: Directory for ``unique.parquet`` / ``dupes.parquet`` /
            ``golden.parquet`` (created if absent).
        config: Path to YAML config, a GoldenMatchConfig, or None for auto-config.
        exact/fuzzy/blocking/threshold/backend: same as ``dedupe()``.

    Returns:
        dict with ``output_dir``, ``unique_path`` / ``dupes_path`` /
        ``golden_path`` (``golden_path`` is None when no multi-member cluster
        exists), ``unique_count`` / ``dupes_count`` / ``golden_count``, and
        ``streaming`` (True when the out-of-core path ran).
    """
    import os as _os

    from goldenmatch.core.pipeline import run_dedupe

    file_specs = [(str(f), Path(f).stem) for f in files]
    cfg = _file_dedupe_config(
        file_specs, config, exact, fuzzy, blocking, threshold, False, backend
    )
    cfg = _with_keep_original_values(cfg, keep_original_values)
    result = run_dedupe(file_specs, cfg, output_dir=out_dir)

    if result.get("streaming"):
        # The streaming short-circuit already wrote the parquet files and returned
        # paths + counts.
        return result

    # Fallback: the in-memory pipeline ran (config not FS-eligible, or the opt-in
    # env flag was off). Write its frames to the same parquet layout so the caller
    # always gets the same files back.
    _os.makedirs(out_dir, exist_ok=True)
    unique_path = _os.path.join(out_dir, "unique.parquet")
    dupes_path = _os.path.join(out_dir, "dupes.parquet")
    golden_path = _os.path.join(out_dir, "golden.parquet")
    unique = _user_table(result.get("unique"), result.get("original_input"))
    dupes = _user_table(result.get("dupes"), result.get("original_input"))
    golden = _user_table(result.get("golden"))
    unique_count = _frame_write_parquet(unique, unique_path) if unique is not None else 0
    dupes_count = _frame_write_parquet(dupes, dupes_path) if dupes is not None else 0
    # Only write golden.parquet when it actually has rows (mirrors the streaming
    # path): a 0-row golden frame must not leave a stray empty file on disk while
    # the returned golden_path is None -- keep the file set and the paths consistent.
    _golden_rows = 0
    if golden is not None:
        _golden_rows = golden.num_rows if hasattr(golden, "num_rows") else golden.height
    golden_count = _frame_write_parquet(golden, golden_path) if _golden_rows else 0
    if not golden_count and _os.path.exists(golden_path):
        # Remove a golden.parquet left by a PRIOR run into the same out_dir so
        # the on-disk file set matches the returned golden_path=None (unique/
        # dupes are always rewritten; only golden is conditional).
        _os.unlink(golden_path)
    return {
        "output_dir": out_dir,
        "unique_path": unique_path if unique is not None else None,
        "dupes_path": dupes_path if dupes is not None else None,
        "golden_path": golden_path if golden_count else None,
        "unique_count": unique_count,
        "dupes_count": dupes_count,
        "golden_count": golden_count,
        "streaming": False,
    }


@guard_entrypoint("dedupe", "dedupe_df raised an unexpected error")
@_run_contract
def dedupe_df(
    df: Any,  # pl.DataFrame | pa.Table | Frame -- coerced via to_frame downstream (PR-6)
    *,
    config: Any | None = None,
    exact: list[str] | None = None,
    fuzzy: dict[str, float] | None = None,
    blocking: list[str] | None = None,
    threshold: float | None = None,
    llm_scorer: bool = False,
    llm_auto: bool = False,
    backend: str | None = None,
    source_name: str = "dataframe",
    confidence_required: bool = True,
    allow_red_config: bool = False,
    exclude_columns: list[str] | None = None,
    planning_effort: str | None = None,
    fs_model_path: str | None = None,
    certify: bool = False,
    semantic_blocking: bool = False,
    throughput: Any | None = None,
    suggest: bool = False,
    heal: bool = False,
    auto_refit: bool | str = False,
    keep_original_values: bool | None = None,
) -> DedupeResult:
    """Deduplicate a Polars DataFrame directly (no file I/O).

    Same as dedupe() but accepts a DataFrame instead of file paths.
    Designed for programmatic use and as the entry point for SQL extensions.

    Args:
        df: Polars DataFrame to deduplicate.
        config: GoldenMatchConfig object, or None for auto-config from kwargs.
        exact: List of column names for exact matching.
        fuzzy: Dict of column name -> threshold for fuzzy matching.
        blocking: List of column names for blocking.
        threshold: Override fuzzy match threshold for all fields.
        llm_scorer: Enable LLM scoring for borderline pairs.
        backend: Processing backend: None (default), "ray".
        source_name: Source label for the DataFrame (default: "dataframe").
        fs_model_path: Persisted Fellegi-Sunter model file. When set, every
            probabilistic matchkey without its own ``model_path`` loads the
            model from here (skipping EM) if it exists, or trains and saves it
            there on first run (Splink-style train-once -> reuse).
        semantic_blocking: When True, attach a default ``SemanticBlockingConfig``
            to the resolved config (opt-in semantic candidate generation /
            recall lever). An explicit ``config`` that already sets
            ``semantic_blocking`` wins. Config plumbing only today -- the config
            is carried but not yet consumed, so the run behaves like ``False``.
        certify: When True, also compute an unsupervised recall estimate
            (capture-recapture over the config's decorrelated matchkey/pass
            systems) and attach it to ``DedupeResult.recall_certificate``.
            Off by default — it re-runs the pipeline once per system, so it
            roughly K-times the cost. The audit-calibrated SAFE lower bound is
            NOT computed here (it needs a labelled sample; use the ``evaluate``
            CLI / ``audit_calibrated_bound`` for that).
        auto_refit: Close the loop from this run's confident adjudication
            verdicts (the LLM boost / review queue write them to the configured
            ``MemoryStore`` as ``approve`` corrections) back into a refined
            Fellegi-Sunter model. ``False`` (default) is off. ``True`` /
            ``"suggest"`` attaches a :class:`~goldenmatch.core.refit.RefitResult`
            to ``DedupeResult.refit_suggestion`` WITHOUT changing this run's
            output — inspect it, then apply via ``RefitResult.persist``.
            ``"apply"`` is the stronger opt-in: it persists the refined model and
            re-runs scoring + clustering ONCE with it, returning that second pass
            (with the suggestion still attached). Only meaningful with a
            probabilistic matchkey and an active corrections source; a no-op
            (``refit_suggestion=None``) when either is absent.

    Returns:
        DedupeResult with golden records, clusters, dupes, unique, and stats.

    Notes:
        Zero-config paths call ``auto_configure_df`` internally. If preflight
        finds an unrepairable issue, ``ConfigValidationError`` (from
        ``goldenmatch.core.autoconfig_verify``) propagates unchanged —
        callers that want a partial config can catch it and inspect
        ``err.report.findings``. The returned result's ``postflight_report``
        is populated when auto-config was used; ``None`` for hand-written
        configs.
    """
    import goldenmatch._api as _self_api
    from goldenmatch.core.autoconfig import _RUNTIME_EXCLUDE_COLUMNS
    from goldenmatch.core.pipeline import run_dedupe_df

    # Bind the kwarg-supplied exclude_columns to the runtime ContextVar
    # BEFORE any pipeline step that reads it (auto_configure_df,
    # GoldenFlow transforms). The pipeline downstream + the auto-config
    # exclusion resolver both read this var. config.exclude_columns is
    # OR'd in by the resolver itself; here we only propagate the kwarg
    # so it's visible even when the user passes a hand-written config.
    _kwarg_token = None
    # Native-dispatch baseline; set just before the full-data pipeline so the
    # summary reflects the real dedupe scoring, not auto-config sample runs.
    _native_baseline: dict[str, dict[str, int]] = {}
    if exclude_columns:
        _kwarg_token = _RUNTIME_EXCLUDE_COLUMNS.set(list(exclude_columns))

    try:
        _used_controller = False
        if isinstance(config, str):
            config = load_config(config)
        elif config is None:
            if exact or fuzzy:
                config = _build_config(exact, fuzzy, blocking, threshold, llm_scorer, backend)
            else:
                # Zero-config: call auto_configure_df *before* the pipeline so the
                # pipeline never re-invokes auto-config. This eliminates the
                # double-pipeline-run introduced by Task 5.1 (the controller loop
                # itself calls dedupe_df on samples; if the pipeline also ran
                # auto_configure_df we'd recurse). Task 5.2 fix.
                # Access via module attribute so tests can patch goldenmatch._api.auto_configure_df.
                _auto_config_provider = _detect_llm_provider() if llm_scorer else None
                from goldenmatch.core.bench import stage as _bench_stage
                with _bench_stage("auto_configure"):
                    config = _self_api.auto_configure_df(
                        df,
                        llm_provider=_auto_config_provider,
                        llm_auto=llm_auto,
                        _skip_finalize=True,
                        confidence_required=confidence_required,
                        allow_red_config=allow_red_config,
                        planning_effort=planning_effort,
                        throughput=throughput,
                        # dedupe_df has no lineage/review/explain/anomaly kwargs and
                        # passes no output dir to run_dedupe_df, so it can NEVER
                        # request one of THOSE caller-intent artifacts. BUT
                        # certify/suggest/heal DO consume the run's pairs/findings
                        # that bare-CC match_fused (capacity mode) empties -- suggest
                        # reads DedupeResult.scored_pairs directly; heal is a
                        # full-artifact repair loop; certify annotates the returned
                        # result with a recall certificate the user expects
                        # transparent. So deny the hint when any is requested. The
                        # config-driven divergence gate still hard-blocks in the
                        # controller regardless; file-based dedupe()/CLI/MCP paths
                        # don't thread this at all -> default-deny.
                        fused_match_allowed=not (certify or suggest or heal),
                    )
                _used_controller = True

        # All branches above bind config to GoldenMatchConfig (load_config returns
        # GoldenMatchConfig; _build_config returns GoldenMatchConfig;
        # auto_configure_df returns GoldenMatchConfig). The Optional in the type
        # signature is the public input contract, not a runtime state here.
        assert config is not None, "dedupe_df: config resolution above must bind config"

        # Apply overrides uniformly regardless of config source
        if backend:
            config.backend = backend
        if llm_scorer:
            from goldenmatch.config.schemas import LLMScorerConfig
            config.llm_scorer = LLMScorerConfig(enabled=True)
        if llm_auto:
            config.llm_auto = llm_auto
        # Opt-in semantic candidate generation (recall lever). Attach a default
        # SemanticBlockingConfig when the caller asks for it and the resolved
        # config doesn't already carry one (an explicit config wins). This is
        # config plumbing only -- the config is carried into the pipeline but
        # NOT consumed yet (Task 6 wires the actual candidate union), so
        # semantic_blocking=True behaves identically to today.
        if semantic_blocking and getattr(config, "semantic_blocking", None) is None:
            from goldenmatch.config.schemas import SemanticBlockingConfig
            config.semantic_blocking = SemanticBlockingConfig()
        # Splink-style train-once: point probabilistic matchkeys at a persisted
        # model file (load-or-train-and-save). Only fills matchkeys that don't
        # already carry their own model_path. No-op when there are none.
        if fs_model_path:
            for mk in getattr(config, "matchkeys", None) or []:
                if getattr(mk, "type", None) == "probabilistic" and not mk.model_path:
                    mk.model_path = fs_model_path

        # Merge kwarg-supplied exclude_columns into config.exclude_columns
        # so downstream pipeline steps that read off config (rather than
        # the ContextVar) see them too. Idempotent + order-preserving.
        if exclude_columns:
            merged = list(dict.fromkeys(
                list(getattr(config, "exclude_columns", None) or [])
                + list(exclude_columns)
            ))
            try:
                config.exclude_columns = merged
            except Exception:
                # Defensive: if the config object can't accept the field
                # (e.g. user passed a non-Pydantic shim), the ContextVar
                # still carries the kwarg list so behavior is preserved.
                pass

        # If the user passed a hand-written config with exclude_columns
        # set, propagate to the ContextVar too so GoldenFlow + the
        # auto-config exclusion resolver see it on every call path.
        cfg_excl = getattr(config, "exclude_columns", None) or []
        if cfg_excl and _kwarg_token is None:
            _kwarg_token = _RUNTIME_EXCLUDE_COLUMNS.set(list(cfg_excl))

        _lint_findings = _run_config_lint(df, config)
        from goldenmatch.core._native_loader import native_dispatch_report
        _native_baseline = native_dispatch_report()
        result = run_dedupe_df(
            df, _with_keep_original_values(config, keep_original_values),
            source_name=source_name,
            auto_config=False,
        )
    finally:
        if _kwarg_token is not None:
            _RUNTIME_EXCLUDE_COLUMNS.reset(_kwarg_token)

    _mem = result.get("memory_stats")
    pf = _attach_memory_to_postflight(result.get("postflight_report"), _mem)

    # Fix 1: Wire controller profile + history onto PostflightReport.
    # When the zero-config path ran the controller, stash sample_profile and
    # history so callers can inspect health verdicts, errors, and drift.
    # NOTE: full_vs_sample_drift is not set here because _skip_finalize=True
    # skips the controller's _finalize call. Task 6.1 will compute drift here
    # once pf.signals is a typed ComplexityProfile (currently PostflightSignals
    # TypedDict). For now, drift is left unset on this path.
    if _used_controller:
        from goldenmatch.core.autoconfig import (
            _LAST_AUTOCONFIG_EXCLUSIONS,
            _LAST_CONTROLLER_RUN,
        )
        _ctrl_state = _LAST_CONTROLLER_RUN.get()
        if _ctrl_state is not None:
            _sample_profile, _history = _ctrl_state
            if pf is None:
                pf = PostflightReport()
            pf.controller_profile = _sample_profile
            pf.controller_history = _history
        # #404: GoldenCheck auto-config exclusions surface in postflight.
        _exclusions = _LAST_AUTOCONFIG_EXCLUSIONS.get()
        if _exclusions:
            if pf is None:
                pf = PostflightReport()
            pf.autoconfig_exclusions = list(_exclusions)

    # Unsupervised recall certificate (opt-in). Runs each decorrelated
    # matchkey/pass system through the pipeline and applies the FP-aware
    # capture-recapture estimator. Reuses the resolved `config` so it does
    # NOT re-run auto-config; the per-system dedupe_df calls default
    # certify=False, so there is no recursion. Fail-open: a certify failure
    # never breaks the dedupe result it annotates.
    _recall_cert = None
    if certify:
        from goldenmatch.core.recall_certificate import certify_recall_df

        try:
            _recall_cert = certify_recall_df(df, config=config)
        except Exception:  # noqa: BLE001 - certify is additive; never break dedupe
            logger.warning("recall certify failed; returning result without certificate", exc_info=True)

    _capture_run("dedupe_run", df, config, had_reference=False)

    # Native-dispatch telemetry (#1048, #957): summarize whether scoring went
    # native this run and WARN if the kernel was importable but scoring fell back.
    from goldenmatch.core._native_loader import summarize_native_dispatch, warn_if_slow_path
    _native = summarize_native_dispatch(baseline=_native_baseline)
    warn_if_slow_path(_native, logger)

    dedupe_result = DedupeResult(
        golden=_user_table(result.get("golden")),
        clusters=result.get("clusters", {}),
        dupes=_user_table(result.get("dupes"), result.get("original_input")),
        unique=_user_table(result.get("unique"), result.get("original_input")),
        stats=_extract_stats(result),
        # #2417: `scored_pairs` is None on the B2c FS path; the Arrow table
        # is the backing and the property materializes on first read.
        scored_pairs=result.get("scored_pairs"),
        _scored_pairs_table=result.get("scored_pairs_table"),
        review_pairs=result.get("review_pairs", []),
        config=config,
        postflight_report=pf,
        memory_stats=_mem,
        recall_certificate=_recall_cert,
        lint_findings=_lint_findings,
        identity_summary=result.get("identity_summary"),
        native=_native,
        llm_cost=(
            {
                "llm_calls": _lc["total_calls"],
                "llm_tokens": _lc["total_input_tokens"] + _lc["total_output_tokens"],
                "llm_usd": _lc["total_cost_usd"],
            }
            if (_lc := result.get("llm_cost")) is not None
            else None
        ),
        throughput_posture=result.get("throughput_posture"),
        golden_fused_used=bool(result.get("golden_fused_used", False)),
        match_fused_capacity_mode=bool(result.get("match_fused_capacity_mode", False)),
        scored_pairs_shed=bool(result.get("scored_pairs_shed", False)),
    )

    # Config-suggestion (healer) surface. ADVISORY — wrapped so a healer failure
    # NEVER breaks a dedupe. The default path (no suggest=/heal=) is a no-op
    # guarantee: maybe_suggest returns [] without a kernel call unless the free
    # headroom trigger fires, so dedupe_result.suggestions stays [].
    #
    # Skip entirely on the throughput tier: it replaces fuzzy/FS scoring with
    # sketch-then-verify, so the quality signals the healer profiles are both
    # meaningless there AND catastrophic on corpus text — `_build_column_signals_batch`
    # runs goldencheck `cell_quality` (O(distinct^2) Levenshtein) over the full frame,
    # which never finishes on free-text documents (hangs past the bench timeout).
    if throughput is not None:
        return dedupe_result
    try:
        from goldenmatch.core.suggest import surface as _surface
        if heal:
            outcome = _surface.heal(df, dedupe_result.config)
            dedupe_result = outcome.result if outcome.result is not None else dedupe_result
            dedupe_result.config = outcome.config
            trail_dicts = _surface.serialize_suggestions(outcome.trail, verified=True)
            dedupe_result.heal_trail = trail_dicts
            dedupe_result.suggestions = trail_dicts
        elif suggest:
            from goldenmatch.core.suggest.adapter import suggest_from_result
            dedupe_result.suggestions = _surface.serialize_suggestions(
                suggest_from_result(dedupe_result, df, verify=True), verified=True)
        else:
            dedupe_result.suggestions = _surface.serialize_suggestions(
                _surface.maybe_suggest(dedupe_result, df, verify=False), verified=False)
    except Exception:  # noqa: BLE001 - healer is advisory; never break a dedupe
        logger.debug("config-suggestion surface skipped (error)", exc_info=True)

    # Closed-loop auto-refit (D2). Suggest-only by default; "apply" re-runs
    # scoring+clustering once with the refined model. Additive + fail-open — a
    # refit that isn't applicable (no probabilistic matchkey / memory / labels)
    # leaves refit_suggestion=None and the result otherwise unchanged.
    _refit_mode = _resolve_auto_refit_mode(auto_refit)
    if _refit_mode is not None:
        dedupe_result = _run_auto_refit(df, config, _refit_mode, dedupe_result, source_name)

    return dedupe_result


def _resolve_auto_refit_mode(auto_refit: bool | str) -> str | None:
    """Normalize the ``auto_refit`` kwarg to ``'suggest'``, ``'apply'``, or None.

    ``False``/``None`` -> off; ``True``/``'suggest'`` -> suggest-only (default
    posture); ``'apply'`` -> apply-in-run. Any other value is a caller error.
    """
    if auto_refit is False or auto_refit is None:
        return None
    if auto_refit is True or auto_refit == "suggest":
        return "suggest"
    if auto_refit == "apply":
        return "apply"
    raise ValueError(
        f"auto_refit must be False, True, 'suggest', or 'apply'; got {auto_refit!r}"
    )


def _frame_with_row_id(df: Any) -> Any:
    """Return a native frame carrying ``__row_id__`` (positional 0..n-1 if absent).

    The refit's ``estimate_m_from_labels`` needs the run's ``__row_id__`` — the
    same positional id the pipeline assigns via ``with_row_index`` before any row
    filtering, so a persisted correction's ``(id_a, id_b)`` line up with a bare
    positional index on the caller's frame. Arrow-native: coerces through
    ``core.frame.to_frame`` so a pa.Table stays polars-free (the ``goldenmatch``
    package carries no polars dep; a hard ``import polars`` here would break the
    arrow-only install the ``goldenmatch_nopolars`` lane guards).
    """
    from goldenmatch.core.frame import to_frame

    frame = to_frame(df)
    if "__row_id__" not in frame.columns:
        frame = frame.with_row_index_int64("__row_id__")
    return frame.native


def _compute_refit_suggestion(df: Any, config: Any) -> Any:
    """Read this run's persisted corrections and produce a suggested FS refit.

    Returns a ``RefitResult`` or None when a refit isn't applicable (memory
    disabled, no probabilistic matchkey, or no confident labels). Fail-open — a
    refit never breaks the dedupe it annotates.
    """
    from goldenmatch.core import refit as _refit
    from goldenmatch.core.pipeline import _open_memory_store

    store = _open_memory_store(config)
    if store is None:
        return None
    try:
        frame = _frame_with_row_id(df)
        dataset = config.memory.dataset if getattr(config, "memory", None) else None
        return _refit.refit_from_memory(frame, config, store, dataset=dataset)
    except _refit.RefitNotApplicableError:
        return None
    except Exception:  # noqa: BLE001 - refit is additive; never break a dedupe
        logger.debug("auto_refit: refit suggestion skipped (error)", exc_info=True)
        return None
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001 - close is best-effort
            pass


def _refit_model_path(config: Any, matchkey_name: str) -> str:
    """Pick a discoverable path to persist an applied refit's refined model.

    Co-locates the model with the memory store's learned state when the store is
    an on-disk sqlite file; otherwise falls back to a persistent temp file.
    """
    mem = getattr(config, "memory", None)
    mem_path = getattr(mem, "path", None) if mem else None
    if mem_path and mem_path not in (":memory:", "") and getattr(mem, "backend", "sqlite") == "sqlite":
        base = Path(mem_path).parent
        base.mkdir(parents=True, exist_ok=True)
        return str(base / f"refit-{matchkey_name}.json")
    import tempfile

    fd, tmp = tempfile.mkstemp(prefix=f"gm-refit-{matchkey_name}-", suffix=".json")
    os.close(fd)
    return tmp


def _run_auto_refit(
    df: Any, config: Any, mode: str, result: DedupeResult, source_name: str
) -> DedupeResult:
    """Attach a refit suggestion (both modes) and, for ``apply``, re-run once.

    Suggest mode returns ``result`` with ``refit_suggestion`` set. Apply mode
    additionally persists the refined model, points the probabilistic matchkey at
    it, and re-runs ``dedupe_df`` once (``auto_refit`` off to avoid recursion),
    returning that second pass with the suggestion carried over.
    """
    suggestion = _compute_refit_suggestion(df, config)
    if suggestion is None:
        result.refit_suggestion = None
        return result
    if mode == "suggest":
        result.refit_suggestion = suggestion
        return result

    # apply: persist the refined model, re-run scoring+clustering once with it.
    try:
        model_path = _refit_model_path(config, suggestion.matchkey_name)
        applied_config = suggestion.persist(config, model_path)
    except Exception:  # noqa: BLE001 - fall back to suggest-only on a persist failure
        logger.warning("auto_refit apply: model persist failed; returning suggestion only", exc_info=True)
        result.refit_suggestion = suggestion
        return result

    second = dedupe_df(df, config=applied_config, source_name=source_name, auto_refit=False)
    second.refit_suggestion = suggestion
    return second


@guard_entrypoint("match", "match_df raised an unexpected error")
@_run_contract
def match_df(
    target: pl.DataFrame,
    reference: pl.DataFrame,
    *,
    config: Any | None = None,
    exact: list[str] | None = None,
    fuzzy: dict[str, float] | None = None,
    blocking: list[str] | None = None,
    threshold: float | None = None,
    backend: str | None = None,
    confidence_required: bool = True,
    allow_red_config: bool = False,
    exclude_columns: list[str] | None = None,
    planning_effort: str | None = None,
) -> MatchResult:
    """Match a target DataFrame against a reference DataFrame (no file I/O).

    Same as match() but accepts DataFrames instead of file paths.

    Args:
        target: Polars DataFrame of target records.
        reference: Polars DataFrame of reference records.
        config: GoldenMatchConfig object, or None for auto-config from kwargs.
        exact: List of column names for exact matching.
        fuzzy: Dict of column name -> threshold for fuzzy matching.
        blocking: List of column names for blocking.
        threshold: Override fuzzy match threshold.
        backend: Processing backend: None, "ray".

    Returns:
        MatchResult with matched and unmatched DataFrames.

    Notes:
        Zero-config paths call ``auto_configure_df`` internally. If preflight
        finds an unrepairable issue, ``ConfigValidationError`` (from
        ``goldenmatch.core.autoconfig_verify``) propagates unchanged —
        callers that want a partial config can catch it and inspect
        ``err.report.findings``. The returned result's ``postflight_report``
        is populated when auto-config was used; ``None`` for hand-written
        configs.
    """
    import goldenmatch._api as _self_api
    from goldenmatch.core.autoconfig import _RUNTIME_EXCLUDE_COLUMNS
    from goldenmatch.core.pipeline import run_match_df

    # Same exclude_columns plumbing as dedupe_df -- ContextVar before any
    # pipeline step so auto-config + GoldenFlow transforms both see it.
    _kwarg_token = None
    _native_baseline: dict[str, dict[str, int]] = {}
    if exclude_columns:
        _kwarg_token = _RUNTIME_EXCLUDE_COLUMNS.set(list(exclude_columns))

    try:
        _used_controller = False
        if isinstance(config, str):
            config = load_config(config)
        elif config is None:
            if exact or fuzzy:
                config = _build_config(exact, fuzzy, blocking, threshold, backend=backend)
            else:
                # Zero-config: call auto_configure_df *before* the pipeline so the
                # pipeline never re-invokes auto-config. Eliminates double-pipeline-run
                # (Task 5.2 fix — mirrors dedupe_df zero-config refactor).
                # Pass reference= so auto-config sees both column sets and emits
                # matchkeys/blocking that apply uniformly across the join.
                # Access via module attribute so tests can patch goldenmatch._api.auto_configure_df.
                from goldenmatch.core.autoconfig import _match_mode_autoconfig
                # #858: match mode -- suppress the multi-source dedupe guard even
                # if `target` itself carries a user source-pattern column.
                with _match_mode_autoconfig():
                    config = _self_api.auto_configure_df(
                        target, reference=reference, _skip_finalize=True,
                        confidence_required=confidence_required,
                        allow_red_config=allow_red_config,
                        planning_effort=planning_effort,
                        # No lineage/review/explain/anomaly kwargs on match_df ->
                        # caller-intent artifacts can't be requested -> fused match
                        # allowed (config-driven gate still hard-blocks). Non-DF
                        # entry points default-deny (never route in v1).
                        fused_match_allowed=True,
                    )
                _used_controller = True

        assert config is not None, "match_df: config resolution above must bind config"

        if backend:
            config.backend = backend

        # Merge kwarg-supplied exclude_columns into config.exclude_columns
        # so downstream pipeline steps see them via config too.
        if exclude_columns:
            merged = list(dict.fromkeys(
                list(getattr(config, "exclude_columns", None) or [])
                + list(exclude_columns)
            ))
            try:
                config.exclude_columns = merged
            except Exception:
                pass

        # If user passed a hand-written config with exclude_columns set,
        # propagate to ContextVar so GoldenFlow + the auto-config exclusion
        # resolver see it on every call path.
        cfg_excl = getattr(config, "exclude_columns", None) or []
        if cfg_excl and _kwarg_token is None:
            _kwarg_token = _RUNTIME_EXCLUDE_COLUMNS.set(list(cfg_excl))

        _lint_findings = _run_config_lint(target, config)
        from goldenmatch.core._native_loader import native_dispatch_report
        _native_baseline = native_dispatch_report()
        result = run_match_df(target, reference, config, auto_config=False)
    finally:
        if _kwarg_token is not None:
            _RUNTIME_EXCLUDE_COLUMNS.reset(_kwarg_token)

    _mem = result.get("memory_stats")
    pf = _attach_memory_to_postflight(result.get("postflight_report"), _mem)

    # Fix 1: Wire controller profile + history onto PostflightReport (match path).
    # See dedupe_df for full commentary. Drift unset when _skip_finalize=True
    # (Task 6.1 deferred).
    if _used_controller:
        from goldenmatch.core.autoconfig import (
            _LAST_AUTOCONFIG_EXCLUSIONS,
            _LAST_CONTROLLER_RUN,
        )
        _ctrl_state = _LAST_CONTROLLER_RUN.get()
        if _ctrl_state is not None:
            _sample_profile, _history = _ctrl_state
            if pf is None:
                pf = PostflightReport()
            pf.controller_profile = _sample_profile
            pf.controller_history = _history
        # #404: GoldenCheck auto-config exclusions surface in postflight.
        _exclusions = _LAST_AUTOCONFIG_EXCLUSIONS.get()
        if _exclusions:
            if pf is None:
                pf = PostflightReport()
            pf.autoconfig_exclusions = list(_exclusions)

    _capture_run("match_run", target, config, had_reference=True)

    from goldenmatch.core._native_loader import summarize_native_dispatch, warn_if_slow_path
    _native = summarize_native_dispatch(baseline=_native_baseline)
    warn_if_slow_path(_native, logger)

    return MatchResult(
        matched=_to_result_table(result.get("matched")),
        unmatched=_to_result_table(result.get("unmatched")),
        stats=_extract_stats(result),
        review_pairs=result.get("review_pairs", []),
        postflight_report=pf,
        memory_stats=_mem,
        lint_findings=_lint_findings,
        native=_native,
    )


def score_strings(
    value_a: str,
    value_b: str,
    scorer: str = "jaro_winkler",
) -> float:
    """Score two strings using a named similarity scorer.

    Maps to the SQL function: SELECT goldenmatch_score('John', 'Jon', 'jaro_winkler');

    Args:
        value_a: First string.
        value_b: Second string.
        scorer: Scoring algorithm: "jaro_winkler", "levenshtein", "exact",
                "token_sort", "soundex_match".

    Returns:
        Similarity score between 0.0 and 1.0.
    """
    from goldenmatch.core.scorer import score_field
    result = score_field(value_a, value_b, scorer)
    return result if result is not None else 0.0


def score_pair_df(
    record_a: dict,
    record_b: dict,
    *,
    fuzzy: dict[str, float] | None = None,
    exact: list[str] | None = None,
    scorer: str = "jaro_winkler",
) -> float:
    """Score a pair of records.

    Args:
        record_a: First record as dict.
        record_b: Second record as dict.
        fuzzy: Dict of field -> weight for fuzzy scoring.
        exact: List of fields for exact matching.
        scorer: Default scorer for fuzzy fields.

    Returns:
        Overall match score between 0.0 and 1.0.
    """
    from goldenmatch.config.schemas import MatchkeyField
    from goldenmatch.core.scorer import score_pair

    fields = []
    if exact:
        for col in exact:
            fields.append(MatchkeyField(field=col, scorer="exact", weight=1.0,
                                        transforms=["lowercase", "strip"]))
    if fuzzy:
        for col, weight in fuzzy.items():
            fields.append(MatchkeyField(field=col, scorer=scorer, weight=weight,
                                        transforms=["lowercase", "strip"]))

    if not fields:
        common = set(record_a.keys()) & set(record_b.keys())
        for col in sorted(common):
            fields.append(MatchkeyField(field=col, scorer=scorer, weight=1.0,
                                        transforms=["lowercase", "strip"]))

    return score_pair(record_a, record_b, fields)


def explain_pair_df(
    record_a: dict,
    record_b: dict,
    *,
    fuzzy: dict[str, float] | None = None,
    exact: list[str] | None = None,
    scorer: str = "jaro_winkler",
) -> str:
    """Generate a natural language explanation for a record pair.

    Args:
        record_a: First record as dict.
        record_b: Second record as dict.
        fuzzy: Dict of field -> weight for fuzzy scoring.
        exact: List of fields for exact matching.
        scorer: Default scorer for fuzzy fields.

    Returns:
        Human-readable explanation string.
    """
    from goldenmatch.config.schemas import MatchkeyField
    from goldenmatch.core.explain import explain_pair_nl
    from goldenmatch.core.scorer import score_field
    from goldenmatch.utils.transforms import apply_transforms

    fields = []
    if exact:
        for col in exact:
            fields.append(MatchkeyField(field=col, scorer="exact", weight=1.0,
                                        transforms=["lowercase", "strip"]))
    if fuzzy:
        for col, weight in fuzzy.items():
            fields.append(MatchkeyField(field=col, scorer=scorer, weight=weight,
                                        transforms=["lowercase", "strip"]))

    field_scores = []
    weighted_sum = 0.0
    weight_sum = 0.0
    for f in fields:
        val_a = apply_transforms(record_a.get(f.field), f.transforms)
        val_b = apply_transforms(record_b.get(f.field), f.transforms)
        fs = score_field(val_a, val_b, f.scorer)
        if fs is not None:
            field_scores.append({
                "field": f.field,
                "scorer": f.scorer,
                "score": fs,
                "value_a": str(val_a) if val_a is not None else "",
                "value_b": str(val_b) if val_b is not None else "",
            })
            weighted_sum += fs * f.weight
            weight_sum += f.weight

    overall = weighted_sum / weight_sum if weight_sum > 0 else 0.0

    return explain_pair_nl(record_a, record_b, field_scores, overall)


@_run_contract
def match(
    target: str,
    reference: str,
    *,
    config: str | Any | None = None,
    exact: list[str] | None = None,
    fuzzy: dict[str, float] | None = None,
    blocking: list[str] | None = None,
    threshold: float | None = None,
    backend: str | None = None,
) -> MatchResult:
    """Match a target file against a reference file.

    Args:
        target: Path to target CSV/Excel/Parquet.
        reference: Path to reference CSV/Excel/Parquet.
        config: Path to YAML config, or a GoldenMatchConfig object.
        exact: List of column names for exact matching.
        fuzzy: Dict of column name -> threshold for fuzzy matching.
        blocking: List of column names for blocking.
        threshold: Override fuzzy match threshold.
        backend: Processing backend: None, "ray", "duckdb".

    Returns:
        MatchResult with matched and unmatched DataFrames.

    Examples:
        result = gm.match("new_customers.csv", "master.csv", fuzzy={"name": 0.85})
        result.matched.write_csv("matches.csv")
    """
    from goldenmatch.config.schemas import GoldenMatchConfig
    from goldenmatch.core.pipeline import run_match

    _auto_config = False

    if isinstance(config, str):
        cfg = load_config(config)
    elif config is not None:
        cfg = config
    elif exact or fuzzy:
        cfg = _build_config(exact, fuzzy, blocking, threshold, backend=backend)
    else:
        # Zero-config: defer to in-pipeline auto-config (mirrors match_df).
        # Without this, the file API previously fell through to _build_config
        # which emitted a stub matchkey on a non-existent ``__placeholder__``
        # column and crashed precompute_matchkey_transforms.
        cfg = GoldenMatchConfig()
        _auto_config = True

    if backend and hasattr(cfg, "backend"):
        cfg.backend = backend

    target_spec = (str(target), Path(target).stem)
    ref_specs = [(str(reference), Path(reference).stem)]

    result = run_match(target_spec, ref_specs, cfg, auto_config=_auto_config)

    _mem = result.get("memory_stats")
    return MatchResult(
        matched=_to_result_table(result.get("matched")),
        unmatched=_to_result_table(result.get("unmatched")),
        stats=_extract_stats(result),
        review_pairs=result.get("review_pairs", []),
        postflight_report=_attach_memory_to_postflight(
            result.get("postflight_report"), _mem
        ),
        memory_stats=_mem,
    )


def pprl_link(
    file_a: str,
    file_b: str,
    *,
    fields: list[str] | None = None,
    threshold: float | None = None,
    security_level: str = "high",
    protocol: str = "trusted_third_party",
    auto_config: bool = True,
) -> dict:
    """Privacy-preserving record linkage between two files.

    Args:
        file_a: Path to party A's CSV.
        file_b: Path to party B's CSV.
        fields: Field names to match on. If None and auto_config=True, auto-detected.
        threshold: Match threshold. If None and auto_config=True, auto-detected.
        security_level: "standard", "high", or "paranoid".
        protocol: "trusted_third_party" or "smc".
        auto_config: Auto-detect fields and threshold from data.

    Returns:
        Dict with clusters, match_count, total_comparisons.

    Examples:
        result = gm.pprl_link("hospital_a.csv", "hospital_b.csv", fields=["name", "dob", "zip"])
        print(f"Found {result['match_count']} matches across {len(result['clusters'])} clusters")
    """
    from goldenmatch.pprl.autoconfig import auto_configure_pprl
    from goldenmatch.pprl.protocol import PPRLConfig, run_pprl

    df_a = pl.read_csv(file_a, ignore_errors=True, encoding="utf8-lossy")
    df_b = pl.read_csv(file_b, ignore_errors=True, encoding="utf8-lossy")

    if fields is None and auto_config:
        auto_result = auto_configure_pprl(df_a, security_level=security_level)
        fields = auto_result.recommended_fields
        if threshold is None:
            threshold = auto_result.recommended_config.threshold

    if fields is None:
        raise ValueError("fields must be specified or auto_config must be True")
    if threshold is None:
        threshold = 0.85

    _LEVELS = {"standard": (2, 20, 512), "high": (2, 30, 1024), "paranoid": (3, 40, 2048)}
    ng, hf, bs = _LEVELS.get(security_level, (2, 30, 1024))

    config = PPRLConfig(
        fields=fields, threshold=threshold, security_level=security_level,
        ngram_size=ng, hash_functions=hf, bloom_filter_size=bs,
        protocol=protocol,
    )

    result = run_pprl(df_a, df_b, config)

    return {
        "clusters": result.clusters,
        "match_count": result.match_count,
        "total_comparisons": result.total_comparisons,
        "config": {
            "fields": fields,
            "threshold": threshold,
            "security_level": security_level,
        },
    }


def evaluate(
    *files: str,
    config: str | Any,
    ground_truth: str,
    col_a: str = "id_a",
    col_b: str = "id_b",
) -> dict:
    """Evaluate matching accuracy against ground truth.

    Args:
        *files: Input data files.
        config: Path to YAML config or GoldenMatchConfig object.
        ground_truth: Path to ground truth CSV with pair columns.
        col_a: Column name for ID A in ground truth.
        col_b: Column name for ID B in ground truth.

    Returns:
        Dict with precision, recall, f1, tp, fp, fn.

    Examples:
        metrics = gm.evaluate("data.csv", config="config.yaml", ground_truth="gt.csv")
        print(f"F1: {metrics['f1']:.1%}")
    """
    from goldenmatch.core.evaluate import evaluate_clusters, load_ground_truth_csv
    from goldenmatch.core.pipeline import run_dedupe

    if isinstance(config, str):
        cfg = load_config(config)
    else:
        cfg = config

    file_specs = [(str(f), Path(f).stem) for f in files]
    gt_pairs = load_ground_truth_csv(str(ground_truth), col_a, col_b)

    result = run_dedupe(file_specs, cfg)
    clusters = result.get("clusters", {})

    eval_result = evaluate_clusters(clusters, gt_pairs)
    return eval_result.summary()


# ── Internal helpers ──


_Cfg = TypeVar("_Cfg")


def _with_keep_original_values(cfg: _Cfg, keep_original_values: bool | None) -> _Cfg:
    """``cfg`` with ``output.keep_original_values`` set, without mutating the
    caller's config object (#3003). ``None`` leaves the config as it is."""
    if keep_original_values is None or cfg is None or not hasattr(cfg, "output"):
        return cfg
    return cfg.model_copy(update={  # pyright: ignore[reportAttributeAccessIssue]
        "output": cfg.output.model_copy(  # pyright: ignore[reportAttributeAccessIssue]
            update={"keep_original_values": keep_original_values}
        )
    })


def _file_dedupe_config(
    file_specs: list[tuple[str, str]],
    config: str | Any | None,
    exact: list[str] | None,
    fuzzy: dict[str, float] | None,
    blocking: list[str] | None,
    threshold: float | None,
    llm_scorer: bool,
    backend: str | None,
) -> Any:
    """Resolve the config for the file-based dedupe entry points.

    With no ``config`` and no ``exact`` / ``fuzzy``, this is zero-config: the
    files are auto-configured exactly as ``goldenmatch dedupe customers.csv``
    does. That path used to fall through to ``_build_config``, which emitted a
    stub matchkey on a non-existent ``__placeholder__`` column, so the
    documented ``gm.dedupe("customers.csv")`` raised
    ``KeyError: 'Field "__placeholder__" does not exist in schema'``.
    ``match()`` got the same fix earlier; ``dedupe()`` never did.
    """
    from goldenmatch.config.schemas import BlockingConfig, BlockingKeyConfig, LLMScorerConfig

    if isinstance(config, str):
        cfg = load_config(config)
    elif config is not None:
        cfg = config
    elif exact or fuzzy:
        cfg = _build_config(exact, fuzzy, blocking, threshold, llm_scorer, backend)
    else:
        from goldenmatch.core.autoconfig import auto_configure

        cfg = auto_configure(file_specs)
        if blocking:
            cfg.blocking = BlockingConfig(
                keys=[BlockingKeyConfig(fields=blocking, transforms=["lowercase"])],
            )
        if llm_scorer:
            cfg.llm_scorer = LLMScorerConfig(enabled=True)

    if backend and hasattr(cfg, "backend"):
        cfg.backend = backend
    return cfg


def _build_config(
    exact: list[str] | None = None,
    fuzzy: dict[str, float] | None = None,
    blocking: list[str] | None = None,
    threshold: float | None = None,
    llm_scorer: bool = False,
    backend: str | None = None,
) -> Any:
    """Build a GoldenMatchConfig from simple kwargs."""
    from goldenmatch.config.schemas import (
        BlockingConfig,
        BlockingKeyConfig,
        GoldenMatchConfig,
        LLMScorerConfig,
        MatchkeyConfig,
        MatchkeyField,
    )

    matchkeys = []

    if exact:
        for col in exact:
            matchkeys.append(MatchkeyConfig(
                name=f"exact_{col}",
                type="exact",
                fields=[MatchkeyField(field=col, transforms=["lowercase", "strip"])],
            ))

    if fuzzy:
        fields = []
        for col, weight in fuzzy.items():
            fields.append(MatchkeyField(
                field=col,
                scorer="jaro_winkler",
                weight=weight,
                transforms=["lowercase", "strip"],
            ))
        t = threshold or 0.85
        matchkeys.append(MatchkeyConfig(
            name="fuzzy",
            type="weighted",
            threshold=t,
            fields=fields,
        ))

    if not matchkeys:
        # Zero-config is resolved before this point (`_file_dedupe_config`,
        # `match`). The stub matchkey this used to emit named a column that
        # never exists, so any caller that reached it crashed in the pipeline.
        raise ValueError(
            "_build_config needs exact= or fuzzy=; with neither, auto-configure instead"
        )

    blocking_config = None
    if blocking:
        blocking_config = BlockingConfig(
            keys=[BlockingKeyConfig(fields=blocking, transforms=["lowercase"])],
        )
    elif fuzzy:
        # Auto-suggest blocking for fuzzy matchkeys
        blocking_config = BlockingConfig(keys=[], auto_suggest=True)

    llm_config = None
    if llm_scorer:
        llm_config = LLMScorerConfig(enabled=True)

    return GoldenMatchConfig(
        matchkeys=matchkeys,
        blocking=blocking_config,
        llm_scorer=llm_config,
        backend=backend,
    )


def _match_counts(matched: Any, unmatched: Any) -> tuple[int, int]:
    """(target records matched, target records unmatched). ``matched`` can hold
    several rows per target record (one per reference it matched), so count
    distinct target ``__row_id__`` values when the column is there."""
    n_unmatched = _frame_height(unmatched) if unmatched is not None else 0
    if matched is None:
        return 0, n_unmatched
    cols = _frame_columns(matched)
    if "__row_id__" in cols:
        if hasattr(matched, "num_rows"):  # pa.Table
            import pyarrow.compute as _pc

            return int(_pc.count_distinct(matched.column("__row_id__")).as_py()), n_unmatched
        return int(matched["__row_id__"].n_unique()), n_unmatched
    return _frame_height(matched), n_unmatched


def _extract_stats(result: dict) -> dict:
    """Compute stats from pipeline result."""
    clusters = result.get("clusters", {})
    golden = result.get("golden")
    dupes = result.get("dupes")
    unique = result.get("unique")

    # total_records counts *input* rows, not output tables. Every source
    # record lives in exactly one of:
    #   - dupes:  rows that are members of a 2+ cluster
    #   - unique: rows that did not match anything
    # golden is a derived rollup (one canonical record per multi-member
    # cluster), not another row population. Including it here double-counted
    # every cluster and made total_records > df.height whenever any
    # duplicates were found.
    total_records = 0
    if dupes is not None:
        total_records += _frame_height(dupes)
    if unique is not None:
        total_records += _frame_height(unique)

    # Defensive: if a pipeline path ever produces a golden-only result with
    # dupes/unique elided, total_records would silently be 0 and match_rate
    # a meaningless 0/0. The standard pipeline always materializes dupes
    # and unique when it materializes golden, so ANY golden-present /
    # dupes-absent / unique-absent shape is a contract violation and deserves
    # the warning — including an empty golden, since that still means a
    # refactor started producing golden without dupes/unique.
    if golden is not None and dupes is None and unique is None:
        logger.warning(
            "Stats aggregation received golden (%d rows) with no dupes/unique "
            "tables — total_records will be 0. This shape is not produced by "
            "the standard pipeline; if you hit this, the pipeline output "
            "contract has changed and _extract_stats needs updating.",
            _frame_height(golden),
        )

    # Prefer the pipeline's frame-derived aggregates (`cluster_stats`) when
    # present -- reading them avoids walking `clusters.values()`, which on the
    # frames-out path would force the lazy cluster-dict build (~3.6s at 1M) that
    # the SP-C path exists to defer. Byte-identical to the dict walk (both count
    # multi-member clusters + sum their sizes); the fallback stays for callers
    # whose result predates `cluster_stats` (columnar/gate-off already bind a
    # real dict, so their walk is cheap anyway).
    _cluster_stats = result.get("cluster_stats")
    if _cluster_stats is not None:
        total_clusters = _cluster_stats["multi_member_cluster_count"]
        matched_records = _cluster_stats["matched_record_count"]
    else:
        total_clusters = sum(1 for c in clusters.values() if c.get("size", 0) > 1)
        matched_records = sum(
            c.get("size", 0) for c in clusters.values() if c.get("size", 0) > 1
        )
    match_rate = matched_records / total_records if total_records > 0 else 0.0

    stats = {
        "total_records": total_records,
        "total_clusters": total_clusters,
        # #2989: every unmatched record is one entity, every duplicate group one
        # more. `total_clusters` counts only the groups, which is why it read 4
        # where the CLI said 7 on the same 12-record run.
        "total_entities": total_records - matched_records + total_clusters,
        "matched_records": matched_records,
        "match_rate": match_rate,
    }

    # #2483: surface the FS link cutoff that was actually applied, and warn when
    # a fallback cutoff -- one nothing about this dataset chose -- linked an
    # implausible share of the records.
    _fs_thresholds = result.get("fs_link_thresholds") or {}
    if _fs_thresholds:
        stats["fs_link_thresholds"] = _fs_thresholds
        _warn_on_implausible_fallback_match_rate(_fs_thresholds, match_rate)
    return stats


#: A dedupe run that puts more than this share of records into a multi-member
#: cluster is reported when the cutoff behind it was a fallback (#2483). The
#: reporter there saw 94.4%. Deliberately generous -- 0.5 is already very high
#: for a dedupe workload, and the point is to catch a collapse, not to police a
#: legitimately duplicate-heavy frame.
_IMPLAUSIBLE_FALLBACK_MATCH_RATE = 0.5


def _warn_on_implausible_fallback_match_rate(
    fs_thresholds: dict, match_rate: float
) -> None:
    """Name `link_threshold` when a fallback cutoff produced a runaway match rate.

    The failure this addresses is silent by construction: the fixed default is a
    plausible-looking number, the run completes, and the only symptom is a match
    rate the caller has no baseline for. Nothing in the config or the result says
    that no decision was ever made about where to cut -- so #2483's reporter swept
    unrelated knobs across a 16-cell matrix before finding it.

    Only fires for `source == "fallback"`. A configured or EM-calibrated cutoff
    that happens to link a lot is the caller's call, not a defect.
    """
    if match_rate <= _IMPLAUSIBLE_FALLBACK_MATCH_RATE:
        return
    fallback = [
        name for name, info in fs_thresholds.items()
        if info.get("source") == "fallback"
    ]
    if not fallback:
        return
    cut = fs_thresholds[fallback[0]].get("link_threshold")
    logger.warning(
        "Probabilistic matchkey(s) %s linked %.1f%% of records into multi-member "
        "clusters using a FALLBACK link cutoff of %.4f -- a fixed default, not a "
        "value chosen from this data (no 'link_threshold' was set and EM produced "
        "no calibrated cutoff). A match rate above %.0f%% is implausible for most "
        "dedupe workloads and usually means the cut is too permissive. Set "
        "'link_threshold' on the matchkey to choose it explicitly. See #2483.",
        ", ".join(repr(n) for n in fallback),
        100.0 * match_rate,
        cut if cut is not None else float("nan"),
        100.0 * _IMPLAUSIBLE_FALLBACK_MATCH_RATE,
    )
    from goldenmatch.output.contract.run import notice

    notice("GM-W006", match_rate=float(match_rate), matchkeys=", ".join(fallback))


# ── Learning Memory API ──


def get_memory(path: str | None = None) -> Any:
    """Open (or create) a Learning Memory store.

    Args:
        path: Path to the SQLite DB file. Defaults to ``.goldenmatch/memory.db``.

    Returns:
        A ``MemoryStore`` instance. Caller is responsible for ``close()``.
    """
    from goldenmatch.core.memory.store import MemoryStore
    return MemoryStore(backend="sqlite", path=path or ".goldenmatch/memory.db")


def add_correction(
    id_a: int,
    id_b: int,
    decision: str,
    *,
    source: str = "api",
    reason: str | None = None,
    dataset: str | None = None,
    matchkey_name: str | None = None,
    path: str | None = None,
) -> None:
    """Add a correction to the Learning Memory store.

    Trust is derived from ``source``: 1.0 for ``steward``/``boost``/``unmerge``,
    0.5 otherwise. Default ``source="api"`` is treated as a programmatic
    (agent-tier) actor; pass ``source="steward"`` explicitly for human trust.

    Hashes are written empty — apply_corrections handles empty-hash entries
    via the row-ID-presence path.
    """
    import uuid
    from datetime import datetime

    from goldenmatch.core.memory.store import Correction, trust_for_source
    trust = trust_for_source(source)
    store = get_memory(path)
    try:
        store.add_correction(Correction(
            id=str(uuid.uuid4()),
            id_a=id_a, id_b=id_b,
            decision=decision, source=source, trust=trust,
            field_hash="", record_hash="",
            original_score=0.0,
            matchkey_name=matchkey_name,
            reason=reason,
            dataset=dataset,
            created_at=datetime.now(),
        ))
    finally:
        store.close()


def learn(
    matchkey_name: str | None = None,
    path: str | None = None,
) -> list:
    """Force a learning pass over stored corrections.

    Args:
        matchkey_name: Optional filter; only learn for this matchkey.
        path: Path to the memory DB file.

    Returns:
        List of ``LearnedAdjustment`` objects produced this pass.
    """
    from goldenmatch.core.memory.learner import MemoryLearner
    store = get_memory(path)
    try:
        learner = MemoryLearner(store)
        return learner.learn(matchkey_name=matchkey_name)
    finally:
        store.close()


def memory_stats(path: str | None = None) -> dict:
    """Return summary stats about the memory store.

    Returns a dict with ``count``, ``last_learn_time``, and ``adjustments``.
    """
    store = get_memory(path)
    try:
        return {
            "count": store.count_corrections(),
            "last_learn_time": store.last_learn_time(),
            "adjustments": [a.__dict__ for a in store.get_all_adjustments()],
        }
    finally:
        store.close()
