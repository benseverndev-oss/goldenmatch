"""Agent-level MCP tools for autonomous entity resolution.

Each tool creates its own AgentSession (no shared global state),
delegates to the appropriate AgentSession method, and returns
results as JSON in TextContent.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from mcp.types import TextContent, Tool

from goldenmatch._exclusions_schema import (
    EXCLUDE_COLUMNS_SCHEMA as _EXCLUDE_COLUMNS_SCHEMA,
)
from goldenmatch.core._logging import sanitize_for_log


def _to_frame(df):
    """Coerce to the frame seam. These tools read via pyarrow now, so the
    polars attribute style (`df.height`, `df.columns`) is not available."""
    from goldenmatch.core.frame import to_frame

    return to_frame(df)


def _h(df) -> int:
    """Row count, backend-agnostic. `df.height` is polars-only; a pa.Table
    spells it `num_rows`, so the attribute read was a hard failure rather
    than a wrong answer -- but only once a tool actually ran."""
    return _to_frame(df).height

if TYPE_CHECKING:
    from goldenmatch.core.memory.store import MemoryStore

logger = logging.getLogger(__name__)


def _write_agent_correction(
    *,
    memory_store: MemoryStore,
    session: Any,
    id_a: int,
    id_b: int,
    decision: str,
    reason: str | None,
    dataset: str | None,
) -> None:
    """Write a Correction with source='agent', trust=0.5.

    Hashes are computed from `session.data` when present; otherwise empty.
    """
    try:
        import uuid
        from datetime import datetime

        from goldenmatch.core.memory.store import Correction, _canon_pair

        ca, cb = _canon_pair(id_a, id_b)
        field_hash = ""
        record_hash = ""
        df = getattr(session, "data", None)
        if df is not None:
            try:
                from goldenmatch.core.frame import to_frame
                from goldenmatch.core.memory.corrections import (
                    build_row_lookup,
                    compute_field_hash,
                    compute_record_hash,
                )

                # df is arrow-native (pyarrow.Table) on the agent path; take
                # column NAMES via the frame abstraction (pa.Table.columns is
                # the arrays, not names). build_row_lookup/compute_record_hash
                # already accept a Table via to_frame.
                cols = [c for c in to_frame(df).columns if not c.startswith("__")]
                if cols:
                    lookup = build_row_lookup(df, cols)
                    if ca in lookup and cb in lookup:
                        field_hash = compute_field_hash(lookup[ca], lookup[cb])
                ra = compute_record_hash(df, ca)
                rb = compute_record_hash(df, cb)
                if ra and rb:
                    record_hash = f"{ra}:{rb}"
            except Exception as e:
                logger.warning(
                    "agent correction hash computation failed for pair (%s,%s); "
                    "writing empty hashes - staleness detection degraded: %s",
                    ca, cb, e,
                )
                field_hash, record_hash = "", ""

        memory_store.add_correction(Correction(
            id=str(uuid.uuid4()),
            id_a=id_a,
            id_b=id_b,
            decision=decision,
            source="agent",
            trust=0.5,
            field_hash=field_hash,
            record_hash=record_hash,
            original_score=0.0,
            matchkey_name=None,
            reason=reason,
            dataset=dataset,
            created_at=datetime.now(),
        ))
    except Exception as e:
        logger.warning("agent_approve_reject memory write failed: %s", e)


AGENT_TOOLS = [
    Tool(
        name="analyze_data",
        description=(
            "Profile a dataset (read-only, runs no matching and writes nothing): "
            "column stats, the detected domain/entity type, data-quality signals, "
            "and a recommended entity-resolution strategy. Takes a file path or an "
            "uploaded dataset. Use it before deduplicating to understand the data "
            "and preview the strategy the auto-config would pick."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="auto_configure",
        description=(
            "Run AutoConfigController on a CSV; return the committed "
            "GoldenMatchConfig (incl. negative_evidence / Path Y when chosen) "
            "plus telemetry — stop_reason, health, decision trace, indicator "
            "column priors. Programmatic equivalent of `goldenmatch autoconfig`."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "constraints": {"type": "object"},
                "exclude_columns": _EXCLUDE_COLUMNS_SCHEMA,
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="controller_telemetry",
        description=(
            "Return the AutoConfigController telemetry from the most recent "
            "`auto_configure` or `agent_deduplicate` call in this MCP session. "
            "Same JSON shape as the web /api/v1/controller/telemetry endpoint."
        ),
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
    Tool(
        name="agent_deduplicate",
        description=(
            "Deduplicate ONE dataset: auto-configures matching, runs the full "
            "entity-resolution pipeline, and returns the duplicate clusters with "
            "confidence gating (auto-merge / needs-review / reject) plus "
            "per-decision reasoning. Takes a file path or an uploaded dataset; "
            "pass output_path to also write the golden (deduplicated) records to "
            "CSV. Operates on a single source -- to link records across TWO "
            "datasets use agent_match_sources instead."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "config": {"type": "object"},
                "exclude_columns": _EXCLUDE_COLUMNS_SCHEMA,
                "output_path": {"type": "string", "description": "Optional. If given, write the golden (deduplicated) records to this CSV path and return golden_path + golden_records. Omit to get the summary only."},
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="agent_match_sources",
        description=(
            "Link records across TWO datasets (not dedupe one): auto-selects a "
            "matching strategy, scores cross-source pairs, and returns the matched "
            "pairs with confidence. Takes two file paths or uploaded datasets "
            "(file_a / file_b); pass output_path to also write the matched pairs "
            "to CSV. To find duplicates WITHIN a single dataset use "
            "agent_deduplicate instead."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_a": {"type": "string"},
                "file_b": {"type": "string"},
                "config": {"type": "object"},
                "exclude_columns": _EXCLUDE_COLUMNS_SCHEMA,
                "output_path": {"type": "string", "description": "Optional. If given, write the linked/matched pairs to this CSV path and return matches_path + matched_pairs. Omit to get the summary only."},
                "file_a_content": {"type": "string", "description": "Alternative to file_a: base64/text bytes"},
                "file_a_name": {"type": "string"},
                "file_b_content": {"type": "string", "description": "Alternative to file_b: base64/text bytes"},
                "file_b_name": {"type": "string"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="agent_explain_pair",
        description="Natural language explanation for a record pair",
        inputSchema={
            "type": "object",
            "properties": {
                "record_a": {"type": "object"},
                "record_b": {"type": "object"},
                "fuzzy": {"type": "object"},
                "exact": {"type": "array"},
            },
            "required": ["record_a", "record_b"],
        },
    ),
    Tool(
        name="agent_explain_cluster",
        description="Explain why records are in the same cluster",
        inputSchema={
            "type": "object",
            "properties": {
                "cluster_id": {"type": "integer"},
            },
            "required": ["cluster_id"],
        },
    ),
    Tool(
        name="agent_review_queue",
        description="Get borderline pairs awaiting approval",
        inputSchema={
            "type": "object",
            "properties": {
                "job_name": {"type": "string"},
            },
            "required": ["job_name"],
        },
    ),
    Tool(
        name="agent_approve_reject",
        description="Approve or reject a review queue pair",
        inputSchema={
            "type": "object",
            "properties": {
                "job_name": {"type": "string"},
                "id_a": {"type": "integer"},
                "id_b": {"type": "integer"},
                "decision": {"type": "string"},
                "decided_by": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["job_name", "id_a", "id_b", "decision", "decided_by"],
        },
    ),
    Tool(
        name="agent_compare_strategies",
        description="Compare ER strategies on your data",
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "ground_truth": {"type": "string"},
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "ground_truth_content": {"type": "string", "description": "Alternative to ground_truth: base64/text bytes"},
                "ground_truth_name": {"type": "string"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="suggest_pprl",
        description="Check if data needs privacy-preserving matching",
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="scan_quality",
        description=(
            "Run GoldenCheck data quality scan on a CSV file. "
            "Returns issues found (encoding errors, Unicode problems, format violations) "
            "without applying fixes. Requires goldencheck: pip install goldenmatch[quality]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to the CSV file to scan",
                },
                "domain": {
                    "type": "string",
                    "description": "Optional domain hint (healthcare, finance, ecommerce)",
                },
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="fix_quality",
        description=(
            "Run GoldenCheck scan and apply fixes to a CSV file. "
            "Returns the fixed data summary and a manifest of all fixes applied. "
            "Requires goldencheck: pip install goldenmatch[quality]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to the CSV file to fix",
                },
                "fix_mode": {
                    "type": "string",
                    "enum": ["safe", "moderate"],
                    "description": "Fix aggressiveness: safe (conservative) or moderate (balanced). Default: safe",
                    "default": "safe",
                },
                "domain": {
                    "type": "string",
                    "description": "Optional domain hint (healthcare, finance, ecommerce)",
                },
                "output_path": {
                    "type": "string",
                    "description": "Optional path to save the fixed CSV. If omitted, returns summary only.",
                },
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="run_transforms",
        description=(
            "Run GoldenFlow data transforms on a CSV file. "
            "Normalizes phone numbers (E.164), dates (ISO), categorical spelling, "
            "and Unicode issues. Returns a manifest of transforms applied. "
            "Requires goldenflow: pip install goldenmatch[transform]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to the CSV file to transform",
                },
                "output_path": {
                    "type": "string",
                    "description": "Optional path to save the transformed CSV. If omitted, returns summary only.",
                },
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="sensitivity",
        description=(
            "Parameter-sensitivity analysis: sweep one or more config "
            "parameters across a range and report how stable the clustering "
            "is at each value (CCMS unchanged %). Use it to find robust "
            "thresholds. Auto-configures the file if no config is given."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "CSV/Parquet to analyze"},
                "sweep": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Sweep specs as 'field:start:stop:step', e.g. "
                        "'threshold:0.70:0.95:0.05'. One or more."
                    ),
                },
                "config": {"type": "string", "description": "Optional config YAML path"},
                "sample_size": {
                    "type": "integer",
                    "description": "Optional: randomly sample N records before sweeping",
                },
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": ["sweep"],
        },
    ),
    Tool(
        name="incremental",
        description=(
            "Match a batch of new records against an existing base dataset "
            "(without re-running the whole base). Returns matched "
            "(new_row_id, base_row_id, score) pairs plus counts. "
            "Auto-configures from the base file if no config is given."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "base_file": {"type": "string", "description": "Existing base dataset path"},
                "new_records": {"type": "string", "description": "New records file to match in"},
                "config": {"type": "string", "description": "Optional config YAML path"},
                "threshold": {"type": "number", "description": "Optional threshold override"},
                "base_file_content": {"type": "string", "description": "Alternative to base_file: base64/text bytes"},
                "base_file_name": {"type": "string"},
                "new_records_content": {"type": "string", "description": "Alternative to new_records: base64/text bytes"},
                "new_records_name": {"type": "string"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="certify_recall",
        description=(
            "Estimate match RECALL without ground truth (unsupervised). Treats "
            "each auto-configured matchkey/pass as a decorrelated system and uses "
            "capture-recapture over their overlaps to estimate how many true "
            "matches were missed. Returns a point estimate (a safe lower bound "
            "additionally needs a small labelled audit; see `goldenmatch evaluate "
            "--certify --audit-out`). Needs >=3 decorrelated systems."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Dataset to dedupe + certify"},
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="retrieve_similar",
        description=(
            "Semantic retrieval (#1089): return the records in a CSV most "
            "similar to a free-text query, ranked by cosine similarity. Embeds "
            "the chosen column and the query with the zero-config in-house "
            "embedder (no cloud/torch by default) and runs ANN search. The read "
            "side of the RAG entity-canonicalization epic -- fetch candidate "
            "records by query without running a full dedupe."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "CSV/Parquet corpus to search"},
                "query": {"type": "string", "description": "Free-text query to search for"},
                "column": {"type": "string", "description": "Column of the corpus to embed + search"},
                "k": {"type": "integer", "description": "Max records to return (default 20)"},
                "threshold": {
                    "type": "number",
                    "description": "Minimum cosine similarity in [-1, 1] (default 0.0)",
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Embedder id (default 'inhouse' -- local, deterministic, "
                        "no cloud/torch). Also 'all-MiniLM-L6-v2', a Vertex/OpenAI model, etc."
                    ),
                },
                "filters": {
                    "type": "object",
                    "description": "Optional {column: value} equality pre-filter applied before embedding",
                },
                "file_content": {
                    "type": "string",
                    "description": "Alternative to file_path: file bytes (base64 default, or raw with encoding='text')",
                },
                "filename": {"type": "string", "description": "Original filename when using file_content"},
                "encoding": {"type": "string", "enum": ["base64", "text"], "description": "Encoding of *_content (default base64)"},
            },
            "required": ["query", "column"],
        },
    ),
    Tool(
        name="upload_dataset",
        description=(
            "Upload a local file's bytes to the server and get back a "
            "server-side path to reuse across other tools (analyze_data, "
            "auto_configure, agent_deduplicate, ...). No hosting needed. "
            "Send base64 (default) or raw text via `encoding`. Uploaded "
            "files are ephemeral scratch, reaped after "
            "GOLDENMATCH_MCP_UPLOAD_TTL (default 24h); re-upload if you "
            "need a path older than that. Max size "
            "GOLDENMATCH_MCP_MAX_UPLOAD_BYTES (default 64MB) -- above it, "
            "pass a public http(s) URL as file_path instead."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_content": {
                    "type": "string",
                    "description": "File bytes, base64-encoded (or raw text with encoding='text')",
                },
                "filename": {
                    "type": "string",
                    "description": "Original filename (extension preserved for format sniffing)",
                },
                "encoding": {
                    "type": "string",
                    "enum": ["base64", "text"],
                    "description": "Encoding of file_content (default base64)",
                },
            },
            "required": ["file_content", "filename"],
        },
    ),
]

_AGENT_TOOL_NAMES = frozenset(t.name for t in AGENT_TOOLS)


def _run_summary(result: Any) -> dict | None:
    """The run summary (``goldenmatch.run-summary/v1``, ADR 0071): counts,
    confidence, notices and next steps, the same object the CLI's ``--json``
    prints. ``None`` when the result carries none."""
    to_dict = getattr(result, "to_dict", None)
    return to_dict() if callable(to_dict) else None


def _serialize_result(result: Any) -> dict:
    """Convert pipeline result objects to JSON-safe dicts."""
    if hasattr(result, "clusters") and hasattr(result, "stats"):
        # DedupeResult / MatchResult
        clusters = result.clusters or {}
        multi = sum(1 for c in clusters.values() if c.get("size", 0) > 1)
        total_matched = sum(
            c.get("size", 0) for c in clusters.values() if c.get("size", 0) > 1
        )
        stats = result.stats if isinstance(result.stats, dict) else {}
        return {
            "total_records": stats.get("total_records", 0),
            "total_clusters": multi,
            "total_matched_records": total_matched,
            "match_rate": stats.get("match_rate", 0.0),
            "scored_pairs": len(result.scored_pairs) if result.scored_pairs else 0,
        }
    if isinstance(result, dict):
        return result
    return {"value": str(result)}


def _write_frame_csv(
    output_path: str,
    frame: Any,
    label: str,
    *,
    count_key: str | None = None,
) -> dict:
    """Validate *output_path* and write *frame* to CSV, stripping `__` columns.

    Reuses the same ``safe_path`` guard the other file-writing MCP tools use
    (via ``server._safe_path_or_error``). Returns a dict to merge into the
    tool response: ``{"<label>_path": str, "<count_key>": height}`` on success,
    or ``{"<label>_path": None, "<label>_error": ...}`` when no frame exists /
    the path is rejected.
    """
    from goldenmatch.mcp.server import _safe_path_or_error

    path_key = f"{label}_path"
    error_key = f"{label}_error"
    records_key = count_key or f"{label}_records"

    if frame is None:
        return {path_key: None, error_key: f"no {label} frame produced"}

    validated = _safe_path_or_error(output_path)
    if isinstance(validated, dict):  # {"error": ...} from the guard
        # Path REJECTION (outside GOLDENMATCH_ALLOWED_ROOT / NUL byte) — set a
        # top-level `error` too, the convention handle_agent_tool uses for
        # failure, so an agent that asked to write a file cannot mistake the
        # buried namespaced error for success. (The benign no-frame case above
        # stays informational-only: nothing was asked-for-but-refused.)
        return {
            path_key: None,
            error_key: validated["error"],
            "error": f"output_path rejected: {validated['error']}",
        }

    # Results are Arrow-native post-3.0.0 (the W5 pa.Table flip); write via
    # pyarrow's CSV writer, mirroring server.py's export_results path. Do NOT
    # reintroduce polars here (the eviction program removed it from this seam).
    from pyarrow import csv as _pacsv

    cols = [c for c in frame.column_names if not c.startswith("__")]
    _pacsv.write_csv(frame.select(cols), str(validated))
    return {path_key: str(validated), records_key: frame.num_rows}


def handle_agent_tool(name: str, arguments: dict) -> list[TextContent]:
    """Route an agent-level MCP tool call to the appropriate handler.

    Creates a fresh AgentSession per call (stateless).
    Returns results as JSON in TextContent.
    """
    from goldenmatch.core.agent import AgentSession

    try:
        result = _dispatch(name, arguments, AgentSession)
        return [TextContent(
            type="text",
            text=json.dumps(result, default=str, indent=2),
        )]
    except Exception as exc:
        logger.exception("Agent tool %s failed", name)
        return [TextContent(
            type="text",
            text=json.dumps({"error": str(exc)}),
        )]


def _persist_session(session) -> None:
    """Store the live AgentSession under the current MCP session id (if any),
    so the stateful server tools can read this run on later calls. No-op when
    there's no session id (stdio / standalone global path) or when the session
    has no result yet (never clobber a usable run with a result-less one)."""
    if getattr(session, "result", None) is None:
        return
    from goldenmatch.mcp._session_ctx import current_session_id
    from goldenmatch.mcp._session_store import _STORE
    sid = current_session_id()
    if sid is not None:
        _STORE.put(sid, session)


def _dispatch(
    name: str,
    args: dict,
    session_cls: type,
    *,
    memory_store: MemoryStore | None = None,
    dataset: str | None = None,
) -> dict:
    """Dispatch to the appropriate handler by tool name."""

    from goldenmatch.mcp import _ingest

    if name == "upload_dataset":
        path = _ingest.resolve_input_source(
            file_path=None,
            file_content=args["file_content"],
            filename=args.get("filename"),
            encoding=args.get("encoding", "base64"),
        )
        import os as _os
        return {
            "path": path,
            "bytes": _os.path.getsize(path),
            "filename": _ingest._safe_filename(args.get("filename")),
        }

    _ingest_err = _ingest.resolve_ingest_args(name, args)
    if _ingest_err is not None:
        return _ingest_err

    if name == "analyze_data":
        session = session_cls()
        return session.analyze(args["file_path"])

    if name == "auto_configure":
        # v1.7-v1.12: route through AgentSession.autoconfigure which calls
        # auto_configure_df and captures controller telemetry. The legacy
        # `select_strategy` heuristic path is still reachable via
        # `analyze_data` if a caller wants the lighter profile-only view.
        session = session_cls()
        excl = args.get("exclude_columns") or None
        _excl_token = None
        if excl:
            from goldenmatch.core.autoconfig import _RUNTIME_EXCLUDE_COLUMNS
            _excl_token = _RUNTIME_EXCLUDE_COLUMNS.set(list(excl))
        try:
            return session.autoconfigure(args["file_path"])
        finally:
            if _excl_token is not None:
                from goldenmatch.core.autoconfig import _RUNTIME_EXCLUDE_COLUMNS
                _RUNTIME_EXCLUDE_COLUMNS.reset(_excl_token)

    if name == "controller_telemetry":
        # Stateless MCP — each tool call instantiates a fresh AgentSession,
        # so we can't read telemetry from a prior call. Surface that clearly
        # rather than silently returning the unavailable sentinel.
        return {
            "available": False,
            "note": (
                "controller_telemetry is per-session, but MCP tool calls are "
                "stateless. Call auto_configure or agent_deduplicate in the "
                "same tool invocation chain to get telemetry alongside the "
                "result; that tool already returns telemetry inline."
            ),
        }

    if name == "agent_deduplicate":
        session = session_cls()
        config_arg = args.get("config")
        excl = args.get("exclude_columns") or None
        _excl_token = None
        if excl:
            from goldenmatch.core.autoconfig import _RUNTIME_EXCLUDE_COLUMNS
            _excl_token = _RUNTIME_EXCLUDE_COLUMNS.set(list(excl))
        try:
            raw = session.deduplicate(args["file_path"], config=config_arg)
        finally:
            if _excl_token is not None:
                from goldenmatch.core.autoconfig import _RUNTIME_EXCLUDE_COLUMNS
                _RUNTIME_EXCLUDE_COLUMNS.reset(_excl_token)
        out = {
            "reasoning": raw.get("reasoning", {}),
            "confidence_distribution": raw.get("confidence_distribution", {}),
            "storage": raw.get("storage", "memory"),
            "telemetry": session.last_telemetry
                or {"available": False, "source": None},
            "results": _serialize_result(raw.get("results")),
            "summary": _run_summary(raw.get("results")),
        }
        output_path = args.get("output_path")
        if output_path:
            golden = getattr(raw.get("results"), "golden", None)
            out.update(_write_frame_csv(output_path, golden, "golden"))
        _persist_session(session)
        return out

    if name == "agent_match_sources":
        session = session_cls()
        config_arg = args.get("config")
        excl = args.get("exclude_columns") or None
        _excl_token = None
        if excl:
            from goldenmatch.core.autoconfig import _RUNTIME_EXCLUDE_COLUMNS
            _excl_token = _RUNTIME_EXCLUDE_COLUMNS.set(list(excl))
        try:
            raw = session.match_sources(args["file_a"], args["file_b"], config=config_arg)
        finally:
            if _excl_token is not None:
                from goldenmatch.core.autoconfig import _RUNTIME_EXCLUDE_COLUMNS
                _RUNTIME_EXCLUDE_COLUMNS.reset(_excl_token)
        out = {
            "reasoning": raw.get("reasoning", {}),
            "telemetry": session.last_telemetry
                or {"available": False, "source": None},
            "results": _serialize_result(raw.get("results")),
            "summary": _run_summary(raw.get("results")),
        }
        output_path = args.get("output_path")
        if output_path:
            matched = getattr(raw.get("results"), "matched", None)
            out.update(
                _write_frame_csv(
                    output_path, matched, "matches", count_key="matched_pairs"
                )
            )
        _persist_session(session)
        return out

    if name == "agent_explain_pair":
        from goldenmatch._api import explain_pair_df
        fuzzy = args.get("fuzzy")
        exact = args.get("exact")
        explanation = explain_pair_df(
            args["record_a"],
            args["record_b"],
            fuzzy=fuzzy,
            exact=exact,
        )
        return {"explanation": explanation}

    if name == "agent_explain_cluster":
        cluster_id = args["cluster_id"]
        # With no global state, return a descriptive message
        return {
            "cluster_id": cluster_id,
            "note": (
                "agent_explain_cluster requires a prior agent_deduplicate call. "
                "Each MCP tool call is stateless; run agent_deduplicate first, "
                "then inspect the clusters dict directly."
            ),
        }

    if name == "agent_review_queue":
        session = session_cls()
        job_name = args["job_name"]
        pending = session.review_queue.list_pending(job_name)
        return {
            "job_name": job_name,
            "pending": [
                {
                    "id_a": item.id_a,
                    "id_b": item.id_b,
                    "score": item.score,
                    "explanation": item.explanation,
                }
                for item in pending
            ],
            "count": len(pending),
        }

    if name == "agent_approve_reject":
        session = session_cls()
        job_name = args["job_name"]
        decision = args["decision"]
        decided_by = args["decided_by"]
        reason = args.get("reason", "")

        if decision == "approve":
            session.review_queue.approve(
                job_name, args["id_a"], args["id_b"], decided_by,
            )
        elif decision == "reject":
            session.review_queue.reject(
                job_name, args["id_a"], args["id_b"], decided_by, reason,
            )
        else:
            return {"error": f"Invalid decision: {decision!r}. Use 'approve' or 'reject'."}

        if memory_store is not None:
            _write_agent_correction(
                memory_store=memory_store,
                session=session,
                id_a=int(args["id_a"]),
                id_b=int(args["id_b"]),
                decision=decision,
                reason=reason or None,
                dataset=dataset,
            )

        return {
            "status": "ok",
            "decision": decision,
            "job_name": job_name,
            "id_a": args["id_a"],
            "id_b": args["id_b"],
            "decided_by": decided_by,
        }

    if name == "agent_compare_strategies":
        session = session_cls()
        ground_truth = args.get("ground_truth")
        return session.compare_strategies(args["file_path"], ground_truth)

    if name == "suggest_pprl":
        session = session_cls()
        analysis = session.analyze(args["file_path"])
        needs_pprl = analysis.get("strategy") == "pprl"
        return {
            "needs_pprl": needs_pprl,
            "strategy": analysis.get("strategy"),
            "why": analysis.get("why"),
            "has_sensitive": analysis.get("profile", {}).get("has_sensitive", False),
            "recommendation": (
                "Use PPRL (privacy-preserving record linkage) for this data."
                if needs_pprl
                else "Standard matching is safe for this data. PPRL is optional."
            ),
        }

    if name == "scan_quality":

        from goldenmatch.config.schemas import QualityConfig
        from goldenmatch.core.quality import _goldencheck_available, run_quality_check

        if not _goldencheck_available():
            return {
                "error": "goldencheck is not installed. Install with: pip install goldenmatch[quality]",
            }

        file_path = args.get("file_path")
        if not file_path:
            return {"error": "Missing required parameter: file_path"}

        try:
            # Arrow ingest. This was `pl.read_csv`, which made five MCP tools
            # raise a bare ImportError at an agent on a default install --
            # polars has been an optional extra since v3.1.0.
            from goldenmatch.core.io_arrow import read_table_arrow

            df = read_table_arrow(file_path, encoding="utf8-lossy")
        except FileNotFoundError:
            return {"error": f"File not found: {file_path}"}
        except Exception as exc:
            return {"error": f"Could not read CSV '{file_path}': {exc}"}

        logger.info("scan_quality: scanning %s (%d records)", sanitize_for_log(file_path), _h(df))
        qc = QualityConfig(mode="silent", fix_mode="none", domain=args.get("domain"))
        _, issues = run_quality_check(df, qc)
        logger.info("scan_quality: found %d issues", len(issues))

        return {
            "file": file_path,
            "total_records": _h(df),
            "issues_found": len(issues),
            "issues": issues,
        }

    if name == "fix_quality":

        from goldenmatch.config.schemas import QualityConfig
        from goldenmatch.core.quality import _goldencheck_available, run_quality_check

        if not _goldencheck_available():
            return {
                "error": "goldencheck is not installed. Install with: pip install goldenmatch[quality]",
            }

        file_path = args.get("file_path")
        if not file_path:
            return {"error": "Missing required parameter: file_path"}

        try:
            from goldenmatch.core.io_arrow import read_table_arrow

            df = read_table_arrow(file_path, encoding="utf8-lossy")
        except FileNotFoundError:
            return {"error": f"File not found: {file_path}"}
        except Exception as exc:
            return {"error": f"Could not read CSV '{file_path}': {exc}"}

        fix_mode = args.get("fix_mode", "safe")
        domain = args.get("domain")
        logger.info("fix_quality: fixing %s (mode=%s)", sanitize_for_log(file_path), sanitize_for_log(fix_mode))
        qc = QualityConfig(mode="silent", fix_mode=fix_mode, domain=domain)
        fixed_df, fixes = run_quality_check(df, qc)
        logger.info("fix_quality: %d fixes applied", len(fixes))

        output_path = args.get("output_path")
        write_error = None
        if output_path:
            try:
                fixed_df.write_csv(output_path)
            except Exception as exc:
                write_error = f"Results computed but failed to write to '{output_path}': {exc}"
                output_path = None

        result = {
            "file": file_path,
            "fix_mode": fix_mode,
            "total_records": _h(fixed_df),
            "fixes_applied": len(fixes),
            "fixes": fixes,
            "output_path": output_path,
        }
        if write_error:
            result["write_error"] = write_error
        return result

    if name == "run_transforms":

        from goldenmatch.config.schemas import TransformConfig
        from goldenmatch.core.transform import _goldenflow_available, run_transform

        if not _goldenflow_available():
            return {
                "error": "goldenflow is not installed. Install with: pip install goldenmatch[transform]",
            }

        file_path = args.get("file_path")
        if not file_path:
            return {"error": "Missing required parameter: file_path"}

        try:
            from goldenmatch.core.io_arrow import read_table_arrow

            df = read_table_arrow(file_path, encoding="utf8-lossy")
        except FileNotFoundError:
            return {"error": f"File not found: {file_path}"}
        except Exception as exc:
            return {"error": f"Could not read CSV '{file_path}': {exc}"}

        logger.info("run_transforms: transforming %s (%d records)", sanitize_for_log(file_path), _h(df))
        tc = TransformConfig(mode="silent")
        transformed_df, fixes = run_transform(df, tc, strict=True)
        logger.info("run_transforms: %d transforms applied", len(fixes))

        output_path = args.get("output_path")
        write_error = None
        if output_path:
            try:
                transformed_df.write_csv(output_path)
            except Exception as exc:
                write_error = f"Results computed but failed to write to '{output_path}': {exc}"
                output_path = None

        result = {
            "file": file_path,
            "total_records": _h(transformed_df),
            "transforms_applied": len(fixes),
            "transforms": fixes,
            "output_path": output_path,
        }
        if write_error:
            result["write_error"] = write_error
        return result

    if name == "sensitivity":
        from pathlib import Path as _Path

        from goldenmatch.core.sensitivity import SweepParam, run_sensitivity

        file_path = args["file_path"]
        specs = [(file_path, _Path(file_path).stem)]
        cfg_path = args.get("config")
        if cfg_path:
            from goldenmatch.config.loader import load_config
            cfg = load_config(cfg_path)
        else:
            from goldenmatch.core.autoconfig import auto_configure
            cfg = auto_configure(specs)

        sweeps = []
        for spec in args.get("sweep", []):
            parts = str(spec).split(":")
            if len(parts) != 4:
                return {"error": f"Bad sweep spec '{spec}'; expected 'field:start:stop:step'"}
            sweeps.append(SweepParam(
                field=parts[0],
                start=float(parts[1]),
                stop=float(parts[2]),
                step=float(parts[3]),
            ))
        if not sweeps:
            return {"error": "Provide at least one sweep spec, e.g. 'threshold:0.70:0.95:0.05'"}

        results = run_sensitivity(specs, cfg, sweeps, sample_size=args.get("sample_size"))
        return {"results": [r.stability_report() for r in results]}

    if name == "incremental":
        from pathlib import Path as _Path

        from goldenmatch.core.incremental import run_incremental

        base_file = args["base_file"]
        cfg_path = args.get("config")
        if cfg_path:
            from goldenmatch.config.loader import load_config
            cfg = load_config(cfg_path)
        else:
            from goldenmatch.core.autoconfig import auto_configure
            cfg = auto_configure([(base_file, _Path(base_file).stem)])

        return run_incremental(
            base_file,
            args["new_records"],
            cfg,
            threshold=args.get("threshold"),
        )

    if name == "certify_recall":

        from goldenmatch.core.recall_certificate import certify_recall_df

        file_path = args["file_path"]
        try:
            from goldenmatch.core.io_arrow import read_table_arrow

            df = read_table_arrow(file_path, encoding="utf8-lossy")
        except FileNotFoundError:
            return {"error": f"File not found: {file_path}"}
        except Exception as exc:
            return {"error": f"Could not read CSV '{file_path}': {exc}"}
        est = certify_recall_df(df)
        return {
            "estimated_recall": est.recall,
            "n_systems": est.n_systems,
            "found_pairs": est.found_pairs,
            "system_overlap": round(est.mean_overlap, 3),
            "estimable": est.estimable,
            "note": est.note,
        }

    if name == "retrieve_similar":

        from goldenmatch.core.retrieval import retrieve_similar_records

        file_path = args.get("file_path")
        if not file_path:
            return {"error": "Missing required parameter: file_path"}
        query = args.get("query")
        if not query:
            return {"error": "Missing required parameter: query"}
        column = args.get("column")
        if not column:
            return {"error": "Missing required parameter: column"}

        try:
            from goldenmatch.core.io_arrow import read_table_arrow

            df = read_table_arrow(file_path, encoding="utf8-lossy")
        except FileNotFoundError:
            return {"error": f"File not found: {file_path}"}
        except Exception as exc:
            return {"error": f"Could not read CSV '{file_path}': {exc}"}
        _cols = list(_to_frame(df).columns)
        if column not in _cols:
            return {"error": f"Column {column!r} not in {file_path} (have {_cols})"}

        results = retrieve_similar_records(
            df,
            str(query),
            column,
            k=int(args.get("k", 20)),
            threshold=float(args.get("threshold", 0.0)),
            model=args.get("model") or "inhouse",
            filters=args.get("filters") or None,
        )
        return {
            "file": file_path,
            "query": query,
            "column": column,
            "count": len(results),
            "results": [r.as_dict() for r in results],
        }

    return {"error": f"Unknown agent tool: {name}"}
