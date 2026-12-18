"""Route the auto-config blocking builder through ``autoconfig-core``.

Migration M7 of ``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``:
which blocking keys, passes and strategy ``build_blocking`` emits, and the
adaptive / learned-blocking promotions ``_legacy_auto_configure_v0`` applies
after it, are owned by the Rust core (``autoconfig-core/src/blocking.rs``,
``decide_blocking`` and ``decide_blocking_promotion``).

Boundary (design doc section 3): JSON in, JSON out, nothing bulk. Two phases,
like the strong-ID union. The first call carries the column profiles,
``n_rows_full``, the native-scoring flag and the resolved knobs; the core
answers ``need`` with the candidate keys to measure. The host measures each on
the frame (null rate, max group size and distinct groups, source overlap,
``n_unique`` ...) and calls again; the core either asks for the next step's
measurements or returns ``decided``. Apart from one null-rate scan per column
up front (cheap, and the pure builder reads most of them anyway), it asks for
the group-bys the pre-M7 builder took and no others, lazily, in the same order.
The LLM key suggestion and the text-embedder probe stay host-side and cross as
answers.

The pre-M7 builder stays as ``autoconfig._build_blocking_pure``: the
``GOLDENMATCH_NATIVE=0`` path, and the reference the golden vectors are emitted
from (``scripts/emit_blocking_core_vectors.py``).
``tests/test_autoconfig_blocking_core_parity.py`` holds the two equal.
"""
from __future__ import annotations

import json
import logging
import math
import os
from typing import Any

_SYMBOL = "autoconfig_decide_blocking"
_PROMOTION_SYMBOL = "autoconfig_decide_blocking_promotion"
# Null rates, candidate measurements, then at most a few dependent steps (the
# compound search, the name-path gate). The deepest chain measured is 8.
_MAX_ROUNDS = 24

logger = logging.getLogger("goldenmatch.core.autoconfig")


def _kernel(symbol: str) -> Any | None:
    from goldenmatch.core._native_loader import native_enabled, native_module

    if not native_enabled("autoconfig", symbol):
        return None
    return getattr(native_module(), symbol, None)


def blocking_core_enabled() -> bool:
    """True when ``build_blocking`` should run through the core: the wheel has
    the symbol and the strong-ID union runs through the core too (the core
    reproduces the core-union branch only)."""
    from goldenmatch.core.blocking_union_core import union_via_core_enabled

    return _kernel(_SYMBOL) is not None and union_via_core_enabled()


def promotion_core_enabled() -> bool:
    return _kernel(_PROMOTION_SYMBOL) is not None


# ── Inputs ──────────────────────────────────────────────────────────────────

def blocking_knobs() -> dict[str, Any]:
    """The ``GOLDENMATCH_*`` blocking knobs, resolved on the host (rule 3)."""
    from goldenmatch.core.autoconfig import (
        _blocking_pairs_per_row_budget,
        _cost_aware_blocking_enabled,
    )
    from goldenmatch.core.blocking_candidates import _blocking_max_ratio, _blocking_min_ratio

    return {
        "blocking_max_ratio": float(_blocking_max_ratio()),
        "blocking_min_ratio": float(_blocking_min_ratio()),
        "pairs_per_row_budget": int(_blocking_pairs_per_row_budget()),
        "cardinality_scaler_observed": (
            os.environ.get("GOLDENMATCH_BLOCKING_CARDINALITY_SCALER", "").lower() == "observed"
        ),
        "cost_aware": bool(_cost_aware_blocking_enabled()),
    }


def column_inputs(profiles: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "name": p.name,
            "col_type": p.col_type,
            "cardinality_ratio": float(p.cardinality_ratio or 0.0),
            "full_cardinality_ratio": (
                None if p.full_cardinality_ratio is None else float(p.full_cardinality_ratio)
            ),
            "avg_len": float(p.avg_len or 0.0),
        }
        for p in profiles
    ]


# ── Host measurement ────────────────────────────────────────────────────────

class _Measurer:
    """Answers the core's requests on the frame, exactly as the pre-M7 builder
    measured each one."""

    def __init__(self, profiles: list[Any], df: Any, llm_provider: str | None,
                 max_safe_block: int) -> None:
        from goldenmatch.core.frame import to_frame

        self.profiles = profiles
        self.df = df
        self.frame = to_frame(df)
        self.height = self.frame.height
        self.llm_provider = llm_provider
        self.max_safe_block = max_safe_block
        self.llm_config: Any = None
        self._values: dict[str, list[Any]] = {}

    def _group(self, frame: Any, fields: list[str]) -> dict[str, Any]:
        g = frame.group_len(fields)
        mx = g.column("len").max()
        return {"max": None if mx is None else int(mx), "distinct": int(g.height)}

    def measure(self, req: dict[str, Any]) -> Any:
        from goldenmatch.core.autoconfig import (
            _check_source_overlap,
            _embedder_available,
            _is_bibliographic_dataset,
            _llm_suggest_blocking_keys,
            _union_coverage,
        )

        kind, fields = req["kind"], req.get("fields") or []
        frame = self.frame
        if kind == "null_rate":
            col = frame.column(fields[0])
            return col.null_count() / self.height if self.height > 0 else 0.0
        if kind == "overlap":
            return float(_check_source_overlap(self.df, fields[0]))
        if kind == "n_unique":
            return int(frame.column(fields[0]).n_unique())
        if kind == "group":
            try:
                return self._group(frame, fields)
            except Exception:  # noqa: BLE001 -- the builder's fail-safe reads this as null
                return None
        if kind == "valid_group":
            sub = frame.filter_valid_key(fields[0])
            if sub.height == 0:
                return {"rows": 0, "max": 0, "distinct": 0}
            g = self._group(sub, fields)
            return {"rows": int(sub.height), "max": g["max"] or 0, "distinct": g["distinct"]}
        if kind == "nonnull_ratio":
            nn = frame.column(fields[0]).drop_nulls()
            n = len(nn)
            return (nn.n_unique() / n) if n > 0 else 1.0
        if kind == "coverage":
            return float(_union_coverage(self.df, [list(p) for p in req["passes"]]))
        if kind == "joint":
            # `find_composite_blocking_keys`: each column materialized once,
            # joint cardinality as `len(set(zip(c1, c2)))`.
            try:
                for f in fields:
                    if f not in self._values:
                        self._values[f] = frame.column(f).to_list()
                return len(set(zip(self._values[fields[0]], self._values[fields[1]])))
            except Exception:  # noqa: BLE001 -- the composite search skips the pair
                return None
        if kind == "bibliographic":
            return bool(_is_bibliographic_dataset(self.profiles))
        if kind == "embedder":
            return bool(_embedder_available(None))
        if kind == "llm":
            self.llm_config = _llm_suggest_blocking_keys(
                self.profiles, self.df, self.llm_provider or "", self.max_safe_block,
            )
            return self.llm_config is not None
        raise ValueError(f"unknown blocking measurement {kind!r}")


# ── Router ──────────────────────────────────────────────────────────────────

def _payload(inp: dict[str, Any]) -> str | None:
    try:
        return json.dumps(inp, allow_nan=False)
    except ValueError:
        return None


def decide_blocking(inp: dict[str, Any]) -> dict[str, Any]:
    """One ``decide_blocking`` call on the core."""
    kernel = _kernel(_SYMBOL)
    payload = _payload(inp)
    if kernel is None or payload is None:
        raise RuntimeError("autoconfig decide_blocking is not available")
    return json.loads(kernel(payload))


def _emit_logs(logs: list[dict[str, str]], df: Any) -> None:
    # ``to_frame`` so the ``__source__`` membership test reads column NAMES on
    # both engines (a bare ``pa.Table.columns`` holds arrays and answers False).
    from goldenmatch.core.frame import to_frame

    frame = to_frame(df)
    for entry in logs:
        level = entry["level"]
        if level == "source_overlap_zero":
            sources = (
                frame.column("__source__").unique().to_list()
                if "__source__" in frame.columns else []
            )
            logger.warning(
                "Blocking key '%s' has 0%% overlap between sources %s -- skipping",
                entry["msg"], ", ".join(str(s) for s in sources),
            )
        else:
            logger.log(logging.WARNING if level == "warning" else logging.INFO, entry["msg"])


def resolve_blocking(
    profiles: list[Any],
    df: Any,
    llm_provider: str | None = None,
    *,
    n_rows_full: int | None = None,
    record: list[dict[str, Any]] | None = None,
) -> Any:
    """Run ``decide_blocking`` to a decision, measuring what the core asks for.
    Returns the ``BlockingConfig``. ``record`` (vector emission) receives the
    final input and output."""
    from goldenmatch.config.schemas import BlockingConfig
    from goldenmatch.core._native_loader import native_enabled
    from goldenmatch.core.autoconfig import _compute_max_safe_block

    native_scoring = bool(native_enabled("block_scoring"))
    measurer = _Measurer(profiles, df, llm_provider, 0)
    # The same budget the core derives; the host's LLM validation reads it.
    measurer.max_safe_block = _compute_max_safe_block(int(measurer.height), native_scoring)
    inp: dict[str, Any] = {
        "columns": column_inputs(profiles),
        "sample_n": int(measurer.height),
        "n_rows_full": None if n_rows_full is None else int(n_rows_full),
        "native_scoring": native_scoring,
        "llm": bool(llm_provider),
        "knobs": blocking_knobs(),
        "measured": {},
    }
    for _ in range(_MAX_ROUNDS):
        out = decide_blocking(inp)
        if out["kind"] == "decided":
            if record is not None:
                record.append({"input": inp, "expected": out})
            _emit_logs(out["logs"], measurer.frame)
            if out["from_llm"]:
                return measurer.llm_config
            return BlockingConfig(**out["config"])
        for req in out["measure"]:
            value = measurer.measure(req)
            if isinstance(value, float) and not math.isfinite(value):
                raise RuntimeError(f"non-finite blocking measurement {req['key']!r}")
            inp["measured"][req["key"]] = value
    raise RuntimeError("autoconfig decide_blocking did not settle")


def decide_promotion(
    blocking: Any, profiles: list[Any], *, n_rows: int, total_rows: int,
) -> dict[str, Any]:
    """``decide_blocking_promotion`` on the core: the adaptive (>= 1M frame rows)
    and learned-blocking (>= 50K rows) upgrades."""
    from goldenmatch.core._native_loader import native_enabled

    kernel = _kernel(_PROMOTION_SYMBOL)
    if kernel is None:
        raise RuntimeError("autoconfig decide_blocking_promotion is not available")
    inp = {
        "strategy": blocking.strategy,
        "has_keys": bool(blocking.keys),
        "passes": [{"fields": list(p.fields)} for p in (blocking.passes or [])],
        "max_block_size": int(blocking.max_block_size),
        "n_rows": int(n_rows),
        "total_rows": int(total_rows),
        "native_scoring": bool(native_enabled("block_scoring")),
        "col_types": {p.name: p.col_type for p in profiles},
    }
    return json.loads(kernel(json.dumps(inp)))
