"""Golden record builder with per-field merge strategies."""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any

from goldenmatch._polars_lazy import pl
from goldenmatch.config.schemas import GoldenFieldRule, GoldenRulesConfig


@dataclass
class FieldProvenance:
    value: Any
    source_row_id: int
    strategy: str
    confidence: float
    candidates: list[dict] = dataclass_field(default_factory=list)
    condition: str | None = None
    validator: str | None = None
    dropped_invalid: int = 0


@dataclass
class GroupProvenance:
    name: str
    columns: list[str]
    strategy: str
    winner_row_id: int
    winner_source: str | None
    values: dict[str, Any]
    tie: bool
    confidence: float
    filled: dict[str, int] = dataclass_field(default_factory=dict)


@dataclass
class ClusterProvenance:
    cluster_id: int
    cluster_quality: str
    cluster_confidence: float
    fields: dict[str, FieldProvenance] = dataclass_field(default_factory=dict)
    groups: list[GroupProvenance] = dataclass_field(default_factory=list)


@dataclass
class GoldenRecordResult:
    df: pl.DataFrame
    provenance: list[ClusterProvenance] = dataclass_field(default_factory=list)

# Columns to skip when building golden records
_INTERNAL_PREFIXES = ("__row_id__", "__source__", "__block_key__", "__mk_")


def _is_internal(col: str) -> bool:
    return any(col.startswith(p) for p in _INTERNAL_PREFIXES) or col == "__mk_"


def most_complete_value(values: list) -> object:
    """The ``most_complete`` survivor for a column's candidate values.

    Picks the longest non-null string representation, ties broken by input
    order; returns ``None`` when every candidate is null. This is the SINGLE
    authoritative implementation of the "most complete" rollup rule (T1: one
    authoritative semantic owner). The Identity Graph golden-record helpers
    (``identity/resolve.py::_golden_record_from_members`` /
    ``_from_payloads``) delegate here instead of hand-rolling the same
    longest-non-null loop, so the rule cannot drift from the config-driven
    pipeline path (``build_golden_record*``) or the provenance layer
    (``identity/survivorship.py``, which already routes through
    ``merge_field``).

    Only the winning VALUE is returned; ``merge_field``'s confidence + source
    index are dropped (the identity rollup tracks neither). Behaviourally
    identical to ``merge_field(values, GoldenFieldRule("most_complete"))[0]``.
    """
    value, _confidence, _idx = merge_field(values, _MOST_COMPLETE_RULE)
    return value


# Built once: the identity rollup calls ``most_complete_value`` once per field per
# cluster, and validating a fresh pydantic model each time was a measurable share
# of the identity write loop. ``merge_field`` only reads ``rule.strategy`` on the
# ``most_complete`` route, so sharing one instance cannot change a result.
_MOST_COMPLETE_RULE = GoldenFieldRule(strategy="most_complete")


def merge_field(
    values: list,
    rule: GoldenFieldRule,
    sources: list[str] | None = None,
    dates: list | None = None,
    quality_weights: list[float] | None = None,
    pair_scores: dict[tuple[int, int], float] | None = None,
    cluster: pl.DataFrame | None = None,
) -> tuple[object, float, int | None]:
    """Merge a list of values using the given rule's strategy.

    Returns (value, confidence, source_index) where source_index is the
    index into the values list that the winning value came from.
    """
    # survivorship-core answers the two early-outs below itself (the corpus pins
    # them), so a field it can take goes straight there. The missing-input
    # checks are why source_priority / most_recent with no sources / dates stay
    # here: Python early-outs first, then raises. The gate is inline because
    # every field now passes it: with no kernel it is one tuple read, with the
    # kernel switched off one env read.
    native = _NATIVE_SURVIVORSHIP or _native_survivorship()
    if native[1] is not None:
        mode = os.environ.get("GOLDENMATCH_NATIVE", "auto")
        on = _NATIVE_ON.get(mode)
        if on is None:
            on = _NATIVE_ON[mode] = native[0]("survivorship")
        if on:
            decided = _merge_field_native(
                native, values, rule, sources, dates, quality_weights, pair_scores,
            )
            if decided is not None:
                return decided

    non_null = [(i, v) for i, v in enumerate(values) if v is not None]

    if not non_null:
        return (None, 0.0, None)

    # If all non-null values are identical, return with confidence 1.0
    unique_vals = set(v for _, v in non_null)
    if len(unique_vals) == 1:
        return (non_null[0][1], 1.0, non_null[0][0])

    strategy = rule.strategy

    # The decision itself is owned by survivorship-core (Rust); the strategies
    # below are its conformance-tested fallback, held to the same corpus. The
    # missing-input errors stay here so both routes raise identically.
    if strategy == "source_priority" and sources is None:
        raise ValueError("source_priority strategy requires sources list")
    if strategy == "most_recent" and dates is None:
        raise ValueError("most_recent strategy requires dates list")
    # v1.18.1: custom plugin strategy. Dispatch + fallback on missing
    # plugin / plugin exception. See spec
    # docs/superpowers/specs/2026-05-22-golden-strategy-plugin-slot-design.md
    if strategy.startswith("custom:"):
        return _dispatch_custom_strategy(
            strategy.removeprefix("custom:"),
            values=values,
            non_null=non_null,
            rule=rule,
            sources=sources,
            dates=dates,
            quality_weights=quality_weights,
            pair_scores=pair_scores,
            cluster=cluster,
        )

    if strategy == "most_complete":
        return _most_complete(non_null, quality_weights)
    elif strategy == "majority_vote":
        return _majority_vote(non_null, quality_weights)
    elif strategy == "source_priority":
        return _source_priority(values, rule, sources)
    elif strategy == "most_recent":
        return _most_recent(values, dates)
    elif strategy == "first_non_null":
        return _first_non_null(non_null, quality_weights)
    # v1.18 strategies (#golden-strategies, 2026-05-22 spec).
    elif strategy == "longest_value":
        return _longest_value(non_null, quality_weights)
    elif strategy == "unanimous_or_null":
        return _unanimous_or_null(non_null)
    elif strategy == "confidence_majority":
        return _confidence_majority(non_null, pair_scores, quality_weights)
    else:
        raise ValueError(f"Unknown strategy: {strategy}")


def _intern(items: list, codes: dict) -> list[int]:
    """Equality codes for ``items`` (``None`` -> -1), as ``set`` / ``Counter`` /
    ``==`` group them in ``merge_field``. Raises ``TypeError`` on an unhashable
    item, which sends the caller to the Python path."""
    out = []
    for v in items:
        if v is None:
            out.append(-1)
        else:
            out.append(codes.setdefault(v, len(codes)))
    return out


# (native_enabled, survivorship_decide or None, survivorship_decide_values or
# None, strategy ids), bound on first use.
_NATIVE_SURVIVORSHIP: tuple[Any, Any, Any, dict[str, int]] | None = None
# native_enabled("survivorship") per GOLDENMATCH_NATIVE value. Asking it on every
# call cost 0.59 us, more than the kernel call and its encoding together, and
# its answer only changes with the env var, which is still read on every call.
_NATIVE_ON: dict[str, bool] = {}


def _native_survivorship() -> tuple[Any, Any, Any, dict[str, int]]:
    global _NATIVE_SURVIVORSHIP
    if _NATIVE_SURVIVORSHIP is None:
        from goldenmatch.core._native_loader import native_enabled, native_module
        from goldenmatch.core.golden_fused import _GOLDEN_STRATEGY_IDS

        mod = native_module()
        _NATIVE_SURVIVORSHIP = (
            native_enabled,
            getattr(mod, "survivorship_decide", None) if mod is not None else None,
            getattr(mod, "survivorship_decide_values", None) if mod is not None else None,
            _GOLDEN_STRATEGY_IDS,
        )
    return _NATIVE_SURVIVORSHIP


def _merge_field_native(
    native: tuple[Any, Any, Any, dict[str, int]],
    values: list,
    rule: GoldenFieldRule,
    sources: list | None,
    dates: list | None,
    quality_weights: list[float] | None,
    pair_scores: dict[tuple[int, int], float] | None,
) -> tuple[object, float, int | None] | None:
    """``merge_field``'s answer from survivorship-core (``native`` is
    ``_native_survivorship()``, its kernel present and enabled), or ``None`` to
    use the Python strategies (a ``custom:`` strategy, or inputs the
    core cannot take as given, such as unhashable values or dates that do not
    order). The core compares equality codes and ``len(str(v))``, exactly what
    the Python strategies compare, and the survivorship conformance corpus pins
    the two to the same value, confidence and winning member.

    A wheel with ``survivorship_decide_values`` interns the values and measures
    their lengths in Rust (the same dict semantics as ``_intern``), so this
    function only encodes the inputs a strategy reads beyond the values; an
    older wheel gets the codes and lengths from Python, as before."""
    _, decide, decide_values, ids = native
    strategy_id = ids.get(rule.strategy)
    if strategy_id is None:
        return None
    if (strategy_id == ids["source_priority"] and sources is None) or (
        strategy_id == ids["most_recent"] and dates is None
    ):
        return None
    n = len(values)
    try:
        source_codes: list[int] = []
        priority: list[int] = []
        if strategy_id == ids["source_priority"]:
            if rule.source_priority is None:
                return None
            vocab: dict = {}
            source_codes = _intern(list(sources or [])[:n], vocab)
            priority = [vocab.get(src, -1) for src in rule.source_priority]
        date_rank: list[int] = []
        date_null: list[int] = []
        if strategy_id == ids["most_recent"]:
            ds = list(dates or [])[:n]
            ds += [None] * (n - len(ds))
            rank = {d: r for r, d in enumerate(sorted({d for d in ds if d is not None}))}
            date_rank = [0 if d is None else rank[d] for d in ds]
            date_null = [1 if d is None else 0 for d in ds]
        edges: list[tuple[int, int, float]] = []
        if pair_scores:
            for (a, b), s in pair_scores.items():
                # merge_field skips an edge whose end is not a member index.
                if type(a) is int and type(b) is int and 0 <= a < n and 0 <= b < n:
                    edges.append((a, b, float(s)))
        weights = None if quality_weights is None else [float(w) for w in quality_weights]
        # Trailing inputs a strategy does not read are left to their defaults:
        # each converted empty list is a measurable share of a call this small.
        if date_rank:
            args = (weights, source_codes, priority, date_rank, date_null, edges)
        elif edges:
            args = (weights, source_codes, priority, [], [], edges)
        elif source_codes:
            args = (weights, source_codes, priority)
        elif weights is not None:
            args = (weights,)
        else:
            args = ()
        if decide_values is not None:
            idx, conf = decide_values(
                strategy_id, values if type(values) is list else list(values), *args,
            )
        else:
            codes = _intern(values, {})
            char_lens = [0 if v is None else len(str(v)) for v in values]
            idx, conf = decide(strategy_id, codes, char_lens, *args)
    except (TypeError, ValueError):
        return None
    if idx < 0:
        return (None, conf, None)
    return (values[idx], conf, idx)


def _most_complete(non_null: list[tuple[int, object]], quality_weights: list[float] | None = None) -> tuple:
    str_vals = [(i, str(v), v) for i, v in non_null]
    max_len = max(len(s) for _, s, _ in str_vals)
    longest = [(i, s, v) for i, s, v in str_vals if len(s) == max_len]
    if len(longest) == 1:
        return (longest[0][2], 1.0, longest[0][0])
    # Tie-break by quality weight if available
    if quality_weights is not None:
        best = max(longest, key=lambda x: quality_weights[x[0]] if x[0] < len(quality_weights) else 1.0)
        conf = min(1.0, 0.7 * quality_weights[best[0]]) if best[0] < len(quality_weights) else 0.7
        return (best[2], conf, best[0])
    return (longest[0][2], 0.7, longest[0][0])


def _majority_vote(non_null: list[tuple[int, object]], quality_weights: list[float] | None = None) -> tuple:
    if quality_weights is not None:
        # Weighted vote: sum quality weights per value
        value_weights: dict[object, float] = {}
        value_idx: dict[object, int] = {}
        for i, v in non_null:
            w = quality_weights[i] if i < len(quality_weights) else 1.0
            value_weights[v] = value_weights.get(v, 0.0) + w
            if v not in value_idx:
                value_idx[v] = i
        winner = max(value_weights, key=value_weights.__getitem__)
        total_weight = sum(value_weights.values())
        conf = value_weights[winner] / total_weight if total_weight > 0 else 0.0
        return (winner, conf, value_idx[winner])
    counts = Counter(v for _, v in non_null)
    winner, count = counts.most_common(1)[0]
    total = len(non_null)
    # The winner's first member, matched the way Counter grouped it (identity,
    # then ==): a NaN winner is never == itself, so == alone found no member.
    winner_idx = next(i for i, v in non_null if v is winner or v == winner)
    return (winner, count / total, winner_idx)


def _source_priority(
    values: list,
    rule: GoldenFieldRule,
    sources: list[str] | None,
) -> tuple:
    if sources is None:
        raise ValueError("source_priority strategy requires sources list")
    source_val = {}
    source_idx = {}
    for i, (src, val) in enumerate(zip(sources, values)):
        if src not in source_val:
            source_val[src] = val
            source_idx[src] = i

    for idx, src in enumerate(rule.source_priority):
        val = source_val.get(src)
        if val is not None:
            conf = max(0.1, 1.0 - idx * 0.1)
            return (val, conf, source_idx[src])

    # Fallback: no match found in priority list
    return (None, 0.0, None)


def _most_recent(values: list, dates: list | None) -> tuple:
    if dates is None:
        raise ValueError("most_recent strategy requires dates list")
    indexed_pairs = [(i, d, v) for i, (d, v) in enumerate(zip(dates, values)) if v is not None and d is not None]
    if not indexed_pairs:
        return (None, 0.0, None)
    indexed_pairs.sort(key=lambda x: x[1], reverse=True)
    top_date = indexed_pairs[0][1]
    tied = [p for p in indexed_pairs if p[1] == top_date]
    conf = 1.0 if len(tied) == 1 else 0.5
    return (indexed_pairs[0][2], conf, indexed_pairs[0][0])


def _first_non_null(non_null: list[tuple[int, object]], quality_weights: list[float] | None = None) -> tuple:
    if quality_weights is not None:
        # Pick the non-null value with the highest quality weight
        best = max(non_null, key=lambda x: quality_weights[x[0]] if x[0] < len(quality_weights) else 1.0)
        return (best[1], 0.6, best[0])
    return (non_null[0][1], 0.6, non_null[0][0])


# ─── v1.18 strategies (#golden-strategies, 2026-05-22 spec) ──────────────────


def _longest_value(
    non_null: list[tuple[int, object]],
    quality_weights: list[float] | None = None,
) -> tuple:
    """Pick the longest non-null string value. Quality-weighted tie-break.

    Picks length over completeness — useful for free-text columns where
    a longer value typically carries more information (full address vs
    abbreviation, full company name vs ticker).

    Confidence: 1.0 when there's a unique longest value, 0.7 when ties
    are broken by quality weight, 0.5 when ties are broken by order.
    """
    str_vals = [(i, str(v) if v is not None else "", v) for i, v in non_null]
    max_len = max(len(s) for _, s, _ in str_vals)
    longest = [(i, s, v) for i, s, v in str_vals if len(s) == max_len]
    if len(longest) == 1:
        return (longest[0][2], 1.0, longest[0][0])
    # Tied on length -- prefer the value with highest quality weight.
    if quality_weights is not None:
        best = max(
            longest,
            key=lambda x: quality_weights[x[0]] if x[0] < len(quality_weights) else 1.0,
        )
        return (best[2], 0.7, best[0])
    return (longest[0][2], 0.5, longest[0][0])


def _unanimous_or_null(non_null: list[tuple[int, object]]) -> tuple:
    """If every non-null member agrees, emit that value. If any disagrees,
    emit None. NULL members are ignored (absence is not contradiction).

    Use case: compliance-grade fields where a heuristic-chosen value is
    worse than a missing value (medical IDs, license numbers, etc).

    Confidence: 1.0 when unanimous, 0.0 when null is emitted.
    """
    unique = {v for _, v in non_null}
    if len(unique) == 1:
        return (non_null[0][1], 1.0, non_null[0][0])
    return (None, 0.0, None)


def _confidence_majority(
    non_null: list[tuple[int, object]],
    pair_scores: dict[tuple[int, int], float] | None,
    quality_weights: list[float] | None = None,
) -> tuple:
    """Majority vote weighted by per-pair confidence inside the cluster.

    For each candidate value, sum the pair_scores of edges where both
    endpoints have that value; pick the highest-sum value. Falls back
    to vanilla count-majority when pair_scores is None / empty.

    Better than `majority_vote` on heterogeneous clusters where some
    edges are weak: a 3-member majority on weak edges (0.55) loses to
    a 2-member minority on strong edges (0.91).

    Args:
        non_null: ``[(member_idx, value)]`` from the consolidator.
            ``member_idx`` indexes into the cluster's member list.
        pair_scores: ``{(min_member_idx, max_member_idx): score}``
            for edges within the cluster. ``None`` -> count-majority
            fallback.
        quality_weights: per-member weights for the count-majority
            fallback only.

    Confidence: winner's edge-sum / total edge-sum across all values.
    """
    if not pair_scores:
        # Fallback: count majority.
        return _majority_vote(non_null, quality_weights)

    # Bucket pair_scores by value: for each pair (a, b), if values agree
    # on the same candidate, contribute the pair score to that value's
    # weight.
    idx_to_value: dict[int, object] = {i: v for i, v in non_null}
    value_weights: dict[object, float] = {}
    value_idx: dict[object, int] = {}
    for (a, b), s in pair_scores.items():
        if a in idx_to_value and b in idx_to_value:
            va = idx_to_value[a]
            vb = idx_to_value[b]
            if va == vb:
                value_weights[va] = value_weights.get(va, 0.0) + float(s)
                if va not in value_idx:
                    value_idx[va] = a

    if not value_weights:
        # No agreeing pairs (every pair disagrees on this field) — fall
        # back to count-majority.
        return _majority_vote(non_null, quality_weights)

    winner = max(value_weights, key=value_weights.__getitem__)
    total = sum(value_weights.values())
    conf = value_weights[winner] / total if total > 0 else 0.5
    return (winner, conf, value_idx[winner])


# ─── v1.18.1 custom plugin dispatch (#golden-strategy-plugins) ───────────────


def _dispatch_custom_strategy(
    plugin_name: str,
    *,
    values: list,
    non_null: list[tuple[int, object]],
    rule: GoldenFieldRule,
    sources: list[str] | None,
    dates: list | None,
    quality_weights: list[float] | None,
    pair_scores: dict[tuple[int, int], float] | None,
    cluster: pl.DataFrame | None = None,
) -> tuple:
    """Look up and invoke a custom golden-strategy plugin.

    Defensive default: missing plugin OR plugin-raised exception ->
    WARNING log + fall back to ``most_complete``. Opt into strict
    mode via env var ``GOLDENMATCH_GOLDEN_STRATEGY_STRICT=1``.

    Result handling: accept both ``(value, confidence)`` and
    ``(value, confidence, idx)``. Two-tuple results get ``idx=0``
    synthesized.

    Spec: docs/superpowers/specs/2026-05-22-golden-strategy-plugin-slot-design.md
    """
    import logging as _logging
    import os as _os

    _logger = _logging.getLogger(__name__)
    _strict = _os.environ.get("GOLDENMATCH_GOLDEN_STRATEGY_STRICT") == "1"

    from goldenmatch.plugins.registry import PluginRegistry

    registry = PluginRegistry.instance()
    registry.discover()  # idempotent; only the first call scans entry points
    plugin = registry.get_golden_strategy(plugin_name)

    if plugin is None:
        msg = (
            f"custom golden strategy 'custom:{plugin_name}' not found in registry; "
            f"falling back to most_complete"
        )
        if _strict:
            raise ValueError(msg)
        _logger.warning(msg)
        return _most_complete(non_null, quality_weights)

    # Rich kwargs per spec. Plugins ignore what they don't need.
    # Exclude framework fields that are not plugin config: strategy (routing
    # key), when (conditional predicate), validate_with (candidate filter).
    rule_kwargs = rule.model_dump(exclude={"strategy", "when", "validate_with"})
    try:
        import inspect as _inspect
        merge_params = _inspect.signature(plugin.merge).parameters  # type: ignore[attr-defined]
        extra = {"cluster": cluster} if "cluster" in merge_params else {}
        result = plugin.merge(  # type: ignore[attr-defined]
            values,
            sources=sources,
            dates=dates,
            quality_weights=quality_weights,
            pair_scores=pair_scores,
            rule_kwargs=rule_kwargs,
            **extra,
        )
    except Exception as exc:
        msg = (
            f"custom golden strategy 'custom:{plugin_name}' raised "
            f"{type(exc).__name__}: {exc}; falling back to most_complete"
        )
        if _strict:
            raise
        _logger.warning(msg)
        return _most_complete(non_null, quality_weights)

    # Normalize 2-tuple -> 3-tuple by synthesizing idx=0.
    if isinstance(result, tuple) and len(result) == 2:
        value, confidence = result
        return (value, float(confidence), 0)
    if isinstance(result, tuple) and len(result) == 3:
        value, confidence, idx = result
        return (value, float(confidence), idx)
    # Bad return shape -> warning + fallback.
    msg = (
        f"custom golden strategy 'custom:{plugin_name}' returned "
        f"unexpected shape {type(result).__name__}; falling back to most_complete"
    )
    if _strict:
        raise TypeError(msg)
    _logger.warning(msg)
    return _most_complete(non_null, quality_weights)


def _stable_value_expr(
    col: str, len_alias: str | None, strategy: str, has_row_id: bool
) -> pl.Expr:
    """Survivor-value expr for ``col`` with a deterministic tie-break (#870).

    Survivorship resolved value ties by input row order (``sort_by(len).first()``
    / ``drop_nulls().first()``), but the ``multi_df`` row order is not itself
    stable run-to-run, so equally-valid tied survivors (e.g. same-length
    ``name`` vs ``n@me``) were picked arbitrarily and the golden frame came out
    byte-different across reruns of an identical input + config. Break ties by
    the lowest ``__row_id__`` (the stable per-input-row id) so the pick is
    reproducible regardless of upstream ordering. Falls back to the legacy
    order-dependent pick when the frame carries no ``__row_id__``.
    """
    mask = pl.col(col).is_not_null()
    nn = pl.col(col).filter(mask)
    if strategy == "most_complete":
        # ONE composite sort key, not two separately-filtered keys: a list of
        # filtered keys trips Polars' "expressions in 'sort_by' must have matching
        # group lengths" inside group_by().agg() on some shapes. The struct
        # ``(len, -__row_id__)`` sorted descending == (len desc, __row_id__ asc),
        # and is a single filtered expression aligned with ``nn``.
        key = (
            pl.struct([pl.col(len_alias), -pl.col("__row_id__").cast(pl.Int64)]).filter(mask)
            if has_row_id
            else pl.col(len_alias).filter(mask)
        )
        return nn.sort_by(key, descending=True).first()
    # first_non_null: "first" becomes the lowest-__row_id__ non-null value.
    if has_row_id:
        return nn.sort_by(pl.col("__row_id__").filter(mask)).first()
    return pl.col(col).drop_nulls().first()


def _stable_rid_expr(
    col: str, len_alias: str | None, strategy: str, has_row_id: bool
) -> pl.Expr:
    """``__row_id__`` of the survivor chosen by :func:`_stable_value_expr`.

    Uses the IDENTICAL filter + sort key as the value expr so the same physical
    row wins both and ``source_row_id`` provenance stays aligned. Only invoked
    on the ``provenance=True`` branch, where ``__row_id__`` is guaranteed.
    """
    mask = pl.col(col).is_not_null()
    rid = pl.col("__row_id__").filter(mask)
    if strategy == "most_complete":
        # IDENTICAL single composite key as _stable_value_expr, so the same row
        # wins both (row-aligned provenance). See that helper for why one struct
        # key, not a list of filtered keys.
        key = (
            pl.struct([pl.col(len_alias), -pl.col("__row_id__").cast(pl.Int64)]).filter(mask)
            if has_row_id
            else pl.col(len_alias).filter(mask)
        )
        return rid.sort_by(key, descending=True).first()
    # first_non_null
    if has_row_id:
        return rid.sort_by(rid).first()
    return rid.first()


def _unique_longest_expr(len_alias: str) -> pl.Expr:
    """True when exactly one non-null member holds the cluster's longest value
    (merge_field's ``_most_complete`` scores that 1.0, a length tie 0.7). Null
    values have a null length, which the comparison leaves out of the count.
    Of the forms measured (count of ``len == max``, ``top_k(2)``, a per-group
    sort of the lengths) this one added the least peak RSS."""
    return (pl.col(len_alias) == pl.col(len_alias).max()).sum() == 1


def _build_golden_records_polars_native(
    multi_df: pl.DataFrame,
    rules: GoldenRulesConfig,
    user_cols: list[str],
    provenance: bool = False,
) -> list[dict]:
    """Polars-native fast path for the common simple-strategy case.

    Eligible when ``default_strategy`` is ``most_complete`` or
    ``first_non_null``, no per-field rules, and no quality_scores. Computes
    every cluster's winner value + confidence via Polars group_by aggregates
    -- no per-cluster Python merge_field call.

    Confidence, exactly as ``merge_field`` (pinned by the survivorship
    conformance corpus):
      - all non-null values identical: 1.0
      - most_complete: 1.0 when exactly one non-null member holds the
        longest value, else 0.7 (a length tie)
      - first_non_null: 0.6 (``_first_non_null`` with no quality weights)
      - all values null: 0.0
    """
    strategy = rules.default_strategy
    # #870: break survivorship value ties by the stable __row_id__ so the
    # golden frame is reproducible regardless of upstream multi_df row order.
    has_row_id = "__row_id__" in multi_df.columns
    if strategy == "most_complete":
        # For each user col compute (winner_value, all_same_flag) per cluster.
        # winner is the non-null value with the longest string length;
        # ties broken by lowest __row_id__ (was: by row order).
        len_col_aliases = {col: f"__len_{col}__" for col in user_cols}
        prepped = multi_df.with_columns([
            pl.col(col).cast(pl.Utf8).str.len_chars().alias(alias)
            for col, alias in len_col_aliases.items()
        ])
        agg_exprs: list = []
        for col in user_cols:
            agg_exprs.append(
                _stable_value_expr(col, len_col_aliases[col], "most_complete", has_row_id)
                .alias(f"__val_{col}__")
            )
            agg_exprs.append(
                pl.col(col).drop_nulls().n_unique().alias(f"__nuniq_{col}__")
            )
            agg_exprs.append(
                _unique_longest_expr(len_col_aliases[col]).alias(f"__ulong_{col}__")
            )
            if provenance:
                # __row_id__ of the winning value -- IDENTICAL sort key, so the
                # same physical row wins both (row-aligned provenance).
                agg_exprs.append(
                    _stable_rid_expr(col, len_col_aliases[col], "most_complete", has_row_id)
                    .alias(f"__rid_{col}__")
                )
        agg = (
            prepped.group_by("__cluster_id__", maintain_order=True)
            .agg(agg_exprs)
        )
    elif strategy == "first_non_null":
        agg_exprs = []
        for col in user_cols:
            agg_exprs.append(
                _stable_value_expr(col, None, "first_non_null", has_row_id)
                .alias(f"__val_{col}__")
            )
            agg_exprs.append(
                pl.col(col).drop_nulls().n_unique().alias(f"__nuniq_{col}__")
            )
            if provenance:
                # __row_id__ of the chosen (lowest-__row_id__) non-null value.
                agg_exprs.append(
                    _stable_rid_expr(col, None, "first_non_null", has_row_id)
                    .alias(f"__rid_{col}__")
                )
        agg = (
            multi_df.group_by("__cluster_id__", maintain_order=True)
            .agg(agg_exprs)
        )
    else:
        raise ValueError(f"polars-native path does not handle strategy {strategy!r}")

    # Stream the agg in 500K-cluster batches so peak Python-list footprint
    # caps regardless of cluster count. At 25M with 16.6M clusters the
    # non-streamed path materialised ~10 GB of Python strings + dicts
    # simultaneously, pushing combined RSS (cluster dict + golden) past
    # the 64 GB ceiling. With streaming, per-batch peak is
    # BATCH_SIZE * n_user_cols * mean_string_size which is bounded.
    BATCH_SIZE = 500_000
    same_strategy_conf = 1.0  # when all same
    diff_strategy_conf = 0.7 if strategy == "most_complete" else 0.6
    n_clusters = agg.height

    results: list[dict] = []
    for batch_start in range(0, n_clusters, BATCH_SIZE):
        batch = agg.slice(batch_start, BATCH_SIZE)
        cluster_ids = batch["__cluster_id__"].to_list()
        val_arrays = {col: batch[f"__val_{col}__"].to_list() for col in user_cols}
        nuniq_arrays = {col: batch[f"__nuniq_{col}__"].to_list() for col in user_cols}
        ulong_arrays = (
            {col: batch[f"__ulong_{col}__"].to_list() for col in user_cols}
            if strategy == "most_complete" else None
        )
        rid_arrays = (
            {col: batch[f"__rid_{col}__"].to_list() for col in user_cols}
            if provenance else None
        )
        for i, cid in enumerate(cluster_ids):
            result: dict = {}
            confidences: list[float] = []
            for col in user_cols:
                val = val_arrays[col][i]
                nuniq = nuniq_arrays[col][i] or 0
                if val is None:
                    conf = 0.0
                elif nuniq <= 1:
                    conf = same_strategy_conf
                elif ulong_arrays is not None and ulong_arrays[col][i]:
                    # merge_field's _most_complete: a unique longest is 1.0.
                    conf = same_strategy_conf
                else:
                    conf = diff_strategy_conf
                field: dict = {"value": val, "confidence": conf}
                if rid_arrays is not None:
                    # None when val is None (filter on an all-null col is empty).
                    field["source_row_id"] = rid_arrays[col][i]
                result[col] = field
                confidences.append(conf)
            result["__golden_confidence__"] = (
                sum(confidences) / len(confidences) if confidences else 0.0
            )
            result["__cluster_id__"] = cid
            results.append(result)
    return results


def build_golden_records_df(
    multi_df: pl.DataFrame,
    rules: GoldenRulesConfig,
) -> pl.DataFrame:
    """Fast columnar path: returns golden records as a Polars DataFrame directly.

    Same semantics as the polars-native fast path inside
    ``build_golden_records_batch`` (drop_nulls().first() aggregation,
    nuniq-driven per-field confidence, mean overall confidence) but the
    output is a single Polars DataFrame instead of a ``list[dict]`` walked
    by the caller to produce a DataFrame anyway.

    At 10M rows / ~2M multi-member clusters the list[dict] intermediate
    allocates ~232 B of CPython dict overhead per cluster × 8 fields nested:
    ~14 GB peak in goldenmatch's QIS bench (see PR #548 RSS instrumentation).
    The columnar path stores the same data in Polars at ~50 B/cell: ~0.8 GB
    peak. **~17x peak RSS reduction on the golden stage alone.**

    Constraints (same gates as ``_polars_native_eligible``):
    - quality_scores must be None (slow path handles overrides).
    - rules.default_strategy in {most_complete, first_non_null}.
    - rules.field_rules must be empty.
    - rules.cluster_overrides must be empty.
    - No provenance metadata (slow path emits source_row_id per field).

    Output columns:
    - ``__cluster_id__``: cluster id.
    - ``__golden_confidence__``: mean of per-field confidences in [0, 1].
    - one column per user column with the chosen value (drop_nulls().first()).
    """
    strategy = rules.default_strategy or "most_complete"
    if strategy not in ("most_complete", "first_non_null"):
        raise ValueError(
            f"build_golden_records_df does not handle strategy {strategy!r}; "
            "call build_golden_records_batch for slow-path strategies."
        )
    user_cols = [c for c in multi_df.columns if not c.startswith("__")]
    # #870: deterministic tie-break by stable __row_id__ (see _stable_value_expr).
    has_row_id = "__row_id__" in multi_df.columns

    same_strategy_conf = 1.0
    diff_strategy_conf = 0.7 if strategy == "most_complete" else 0.6

    if not user_cols:
        # Edge case: no user columns. Return cluster_ids with zero confidence.
        return (
            multi_df.group_by("__cluster_id__", maintain_order=True)
            .agg(pl.lit(0.0).alias("__golden_confidence__"))
        )

    # Aggregation. Two strategies, matching the existing
    # _build_golden_records_polars_native semantics exactly:
    #   - most_complete: pick the LONGEST non-null value, ties broken by lowest
    #     __row_id__ (#870). "Caroline" wins over "Carol" because it's more
    #     complete; "name" vs "n@me" (same length) deterministically picks the
    #     lower-__row_id__ row instead of input order.
    #   - first_non_null: pick the lowest-__row_id__ non-null value (was: first
    #     in input row order, which is not stable run-to-run).
    # Both record n_unique so the confidence assignment can branch on whether
    # the cluster agreed.
    agg_exprs: list[pl.Expr] = []
    if strategy == "most_complete":
        # Precompute per-cell string lengths so sort_by can rank within the
        # cluster. Same shape as _build_golden_records_polars_native.
        len_col_aliases = {col: f"__len_{col}__" for col in user_cols}
        agg_input = multi_df.with_columns([
            pl.col(col).cast(pl.Utf8).str.len_chars().alias(alias)
            for col, alias in len_col_aliases.items()
        ])
        for col in user_cols:
            agg_exprs.append(
                _stable_value_expr(col, len_col_aliases[col], "most_complete", has_row_id)
                .alias(col)
            )
            agg_exprs.append(
                pl.col(col).drop_nulls().n_unique().alias(f"__nuniq_{col}__")
            )
            agg_exprs.append(
                _unique_longest_expr(len_col_aliases[col]).alias(f"__ulong_{col}__")
            )
    else:  # first_non_null
        agg_input = multi_df
        for col in user_cols:
            agg_exprs.append(
                _stable_value_expr(col, None, "first_non_null", has_row_id).alias(col)
            )
            agg_exprs.append(
                pl.col(col).drop_nulls().n_unique().alias(f"__nuniq_{col}__")
            )
    agg = (
        agg_input.group_by("__cluster_id__", maintain_order=True)
        .agg(agg_exprs)
    )

    # Per-field confidence: 0 when the chosen value is null; same_strategy_conf
    # when every non-null value in the cluster agreed (nuniq<=1); otherwise
    # diff_strategy_conf. Vectorized as Polars when/then/otherwise -- no
    # Python loop over clusters.
    # most_complete adds merge_field's unique-longest rule: exactly one member
    # holding the longest value is 1.0, a length tie is 0.7.
    def _conf_expr(col: str) -> pl.Expr:
        e = (
            pl.when(pl.col(col).is_null()).then(pl.lit(0.0))
            .when(pl.col(f"__nuniq_{col}__") <= 1).then(pl.lit(same_strategy_conf))
        )
        if strategy == "most_complete":
            e = e.when(pl.col(f"__ulong_{col}__")).then(pl.lit(same_strategy_conf))
        return e.otherwise(pl.lit(diff_strategy_conf)).alias(f"__conf_{col}__")

    agg = agg.with_columns([_conf_expr(col) for col in user_cols])

    # Overall confidence = mean of per-field confidences. Polars handles the
    # division so 2M clusters never enter a Python loop.
    n = len(user_cols)
    overall_expr = (
        sum(pl.col(f"__conf_{col}__") for col in user_cols) / pl.lit(float(n))
    ).alias("__golden_confidence__")
    agg = agg.with_columns(overall_expr)

    # Drop helper columns; keep cluster_id + confidence + user_cols.
    drop_cols = (
        [f"__nuniq_{col}__" for col in user_cols]
        + [f"__conf_{col}__" for col in user_cols]
        + ([f"__ulong_{col}__" for col in user_cols] if strategy == "most_complete" else [])
    )
    agg = agg.drop(drop_cols)

    # Reorder so __cluster_id__ + __golden_confidence__ come first, matching
    # the shape pipeline.py used to build via golden_rows construction.
    return agg.select(
        ["__cluster_id__", "__golden_confidence__", *user_cols]
    )


def _survivorship_active(rules: GoldenRulesConfig) -> bool:
    """Return True when any survivorship feature is enabled on these rules.

    Covers three cases:
    - ``field_groups`` present (group-based resolution, Phase E5)
    - A ``field_rules`` entry is a list (conditional branches, Phase B)
    - A ``field_rules`` entry carries ``when`` or ``validate_with``

    Used by ``_polars_native_eligible`` to force the slow path when any
    survivorship lever is active, guaranteeing the fast columnar path is
    only used for plain configs where it is byte-identical.
    """
    if getattr(rules, "field_groups", None):
        return True
    for rule in rules.field_rules.values():
        if isinstance(rule, list):
            return True
        if getattr(rule, "when", None) or getattr(rule, "validate_with", None):
            return True
    return False


def assert_in_memory_survivorship(rules: GoldenRulesConfig | None, where: str) -> None:
    """Refuse correlated survivorship on a code path that cannot honor it.

    Field-group / conditional / validated survivorship resolves on the driver via
    the in-memory builder. The distributed streaming pipeline and the Sail backend
    cannot run the staged per-cluster pass, so they must REFUSE rather than silently
    apply a plain most_complete merge (which would produce wrong golden records).
    Spec 4.4. No-op when `rules` is None or survivorship is not active.
    """
    if rules is not None and _survivorship_active(rules):
        raise NotImplementedError(
            f"Field-group / conditional / validated survivorship is not supported on "
            f"the {where}. Use the in-memory golden builder (non-distributed pipeline "
            f"or build_golden_records_smart) for configs with field_groups, conditional "
            f"field_rules (when:), or validate:."
        )


def _polars_native_eligible(
    rules: GoldenRulesConfig,
    quality_scores: dict[tuple[int, str], float] | None,
) -> bool:
    """Gate the polars-native fast path. See docstring on
    ``_build_golden_records_polars_native`` for the confidence
    approximation.
    """
    if quality_scores is not None:
        return False
    if rules.default_strategy not in ("most_complete", "first_non_null"):
        return False
    if rules.field_rules:
        return False
    # v1.18.2 (#429): per-cluster overrides force the slow path that
    # calls merge_field per cluster. The fast path applies one
    # strategy to all clusters and can't honor overrides.
    if getattr(rules, "cluster_overrides", None):
        return False
    # Phase E: survivorship features (field_groups, conditional rules,
    # validate_with) require the slow path; fast path can't honor them.
    if _survivorship_active(rules):
        return False
    return True


def _config_uses_confidence_majority(rules: GoldenRulesConfig) -> bool:
    """True iff any effective survivorship strategy is ``confidence_majority``.

    ``confidence_majority`` is the ONLY strategy that consumes per-cluster pair
    scores (``merge_field`` -> ``_confidence_majority``; the fused kernel's
    Stage-4 pair-edge build is likewise guarded on it). When no rule uses it,
    building the ``{cluster: {(row_a, row_b): score}}`` pair-score dict is pure
    waste -- it is passed to the builder and never read. On the default
    ``most_complete`` config at 5M that dict cost 32.8s / 71% of the golden
    stage, so callers gate the build on this. Checks every rule surface: the
    default strategy, each field_rule (incl. list-form conditional clauses),
    field_groups, and cluster_overrides.
    """
    if rules.default_strategy == "confidence_majority":
        return True
    for entry in rules.field_rules.values():
        clauses = entry if isinstance(entry, list) else [entry]
        if any(getattr(c, "strategy", None) == "confidence_majority" for c in clauses):
            return True
    if any(getattr(g, "strategy", None) == "confidence_majority" for g in rules.field_groups):
        return True
    if rules.cluster_overrides:
        for overrides in rules.cluster_overrides.values():
            if any(
                getattr(r, "strategy", None) == "confidence_majority"
                for r in overrides.values()
            ):
                return True
    return False


def _polars_importable() -> bool:
    """True when polars is actually installed (D6 fallback gate: the fast
    columnar + vectorized survivorship routes are polars-present WALL
    optimizations; without polars the seam-native oracle/default routes
    carry the load -- the spec's correct-but-slower Arrow+Python lane)."""
    try:
        import polars  # noqa: F401

        return True
    except ImportError:
        return False


def build_golden_records_batch(
    multi_df: Any,  # pl.DataFrame | ray.data.Dataset (Phase 4)
    rules: GoldenRulesConfig,
    quality_scores: dict[tuple[int, str], float] | None = None,
    provenance: bool = False,
    cluster_pair_scores: dict[int, dict[tuple[int, int], float]] | None = None,
) -> list[dict]:
    """Vectorized batch builder for many golden records sharing a parent df.

    Same per-record output as ``build_golden_record`` but the parent df is
    sorted by ``__cluster_id__`` once and each user column is pulled to a
    Python list ONCE for the whole frame. At 5M scale with 1.67M clusters,
    this collapses ~6.7M per-cluster ``cluster_df[col].to_list()`` round-
    trips into ~4 (one per user column). Measured drop: golden stage went
    from 307s to ~30s on the 5M Linux bench.

    Fast path: when ``rules`` uses a simple uniform strategy (no field
    rules, no quality_scores, default_strategy in {most_complete,
    first_non_null}) the entire compute is one Polars group_by per
    column -- 6.7M merge_field calls collapse to 4. Confidence is
    approximated (see _build_golden_records_polars_native docstring).

    Phase 4: when multi_df is a Ray Dataset, dispatch to the distributed
    golden path via build_golden_records_smart. If quality_scores are also
    set, collect to driver first (quality_scores dict cannot round-trip
    across Ray workers).

    Args:
        multi_df: DataFrame containing rows from every multi-member cluster,
            with a ``__cluster_id__`` column. Will be sorted by that column.
            May also be a ray.data.Dataset (Phase 4 distributed path).
        rules: golden rules configuration.
        quality_scores: optional per-(row_id, col) quality weights.
        cluster_pair_scores: optional ``{cluster_id: {(row_id_a, row_id_b):
            score}}`` -- the per-cluster scored edges, keyed by the SAME
            ``__row_id__`` values that appear in ``multi_df``. Required for
            the ``confidence_majority`` strategy to actually weight by edge
            confidence; ``None`` (the default) preserves today's behavior
            where ``confidence_majority`` silently falls back to
            count-majority (#678). Only consumed on the slow per-cluster
            path; the polars-native fast path never uses confidence_majority.
            The edge keys (row ids) are remapped per cluster to the positional
            member indices that ``merge_field`` / ``_confidence_majority``
            expect.
        provenance: when True, each field dict additionally carries
            ``source_row_id`` -- the ``__row_id__`` of the record whose value
            won survivorship for that field (``None`` when the field is
            all-null). Requires a ``__row_id__`` column. Preserves the
            single-group_by-per-column vectorization (one extra agg expr per
            column on the fast path; the slow path maps ``merge_field``'s
            winning index).

    Returns:
        List of golden records (same dict shape as ``build_golden_record``),
        in ascending ``__cluster_id__`` order. Each result has its
        ``__cluster_id__`` field set. With ``provenance=True`` every field
        dict gains ``source_row_id`` alongside ``value`` and ``confidence``.
    """
    # Phase 4: distributed path when multi_df is a Ray Dataset.
    from goldenmatch.distributed import is_ray_dataset
    if is_ray_dataset(multi_df):
        # provenance (like quality_scores) needs per-row __row_id__ alignment
        # that the distributed smart path doesn't carry; collect to driver and
        # run the in-memory build.
        if quality_scores or provenance:
            import logging

            import pyarrow as pa
            logging.getLogger(__name__).info(
                "build_golden_records_batch: quality_scores/provenance set on "
                "Ray Dataset input; collecting to driver for in-memory build.",
            )
            tables = list(multi_df.iter_batches(batch_format="pyarrow"))
            multi_df = pl.from_arrow(pa.concat_tables(tables)) if tables else pl.DataFrame()
        else:
            from goldenmatch.distributed.golden import build_golden_records_smart
            user_columns = [
                c for c in multi_df.schema().names
                if not c.startswith("__")
            ]
            return build_golden_records_smart(
                multi_df, rules, user_columns=user_columns,
            )

    # A9: dual-rep entry. The default slow route below is seam-native; the
    # specialized routes (polars-native columnar, survivorship native/oracle)
    # bridge internally -- their compute ports are the remainder of A9.
    from goldenmatch.core.frame import to_frame as _tf_a9

    _mf = _tf_a9(multi_df)
    if "__cluster_id__" not in _mf.columns:
        raise ValueError("multi_df must contain __cluster_id__ column")
    if provenance and "__row_id__" not in _mf.columns:
        raise ValueError("provenance=True requires a __row_id__ column")
    if _mf.height == 0:
        return []

    def _mdf_pl():
        from goldenmatch.core.frame import is_polars_dataframe as _ipd_m

        return (
            multi_df
            if _ipd_m(multi_df)
            else pl.from_arrow(multi_df)
        )

    if _polars_native_eligible(rules, quality_scores) and _polars_importable():
        # Polars-present WALL optimization (approximates most_complete
        # confidence -- the historical contract when polars is installed).
        # Without polars, fall through to the seam-native routes below
        # (the spec's correct-but-slower Arrow+Python fallback lane).
        user_cols = [
            c for c in _mf.columns
            if not _is_internal(c) and c != "__cluster_id__"
        ]
        if user_cols:
            return _build_golden_records_polars_native(
                _mdf_pl(), rules, user_cols, provenance=provenance,
            )

    if _survivorship_active(rules):
        # Vectorized survivorship fast path: byte-identical to the slow
        # per-cluster oracle below for provenance=False, no quality_scores, and
        # only native-expressible levers (see survivorship_native_eligible).
        # Anything outside that envelope falls through to the slow branch.
        from goldenmatch.core.survivorship.native import (
            survivorship_native_eligible,
        )
        if (
            provenance is False
            and quality_scores is None
            and survivorship_native_eligible(rules, provenance)
            and _polars_importable()
        ):
            from goldenmatch.core.survivorship.native import (
                _golden_df_to_rows,
                build_survivorship_native,
            )
            golden_df = build_survivorship_native(_mdf_pl(), rules)
            return _golden_df_to_rows(golden_df)

        from goldenmatch.core.survivorship.conditions import build_resolution_order
        from goldenmatch.core.survivorship.resolve import resolve_cluster
        # A9: seam-native oracle -- seam sort (stable; the D5d-accepted
        # delta) + run_lengths adjacent-run slices == the old
        # partition_by(maintain_order=True) on key-sorted input.
        s_sorted = (
            _mf.sort(["__cluster_id__", "__row_id__"])
            if "__row_id__" in _mf.columns
            else _mf.sort(["__cluster_id__"])
        )
        s_user_cols = [c for c in s_sorted.columns if not _is_internal(c) and c != "__cluster_id__"]
        order = build_resolution_order(rules.field_rules, rules.field_groups, s_user_cols)
        s_results = []
        _s_sizes = s_sorted.run_lengths("__cluster_id__")
        _s_cids = s_sorted.column("__cluster_id__").to_list()
        _s_off = 0
        for _s_sz in _s_sizes:
            cdf = s_sorted.slice(_s_off, _s_sz)
            cid = _s_cids[_s_off]
            _s_off += _s_sz
            per_scores = (cluster_pair_scores or {}).get(int(cid))
            rec, prov = resolve_cluster(cdf, rules, order, quality_scores=quality_scores,
                                        pair_scores=per_scores, provenance=provenance,
                                        cluster_id=int(cid))
            rec["__cluster_id__"] = cid
            if provenance and prov is not None:
                rec["__survivorship_prov__"] = prov
            s_results.append(rec)
        return s_results

    # A9: seam-native (the D5d shape). Seam sort is stable maintain_order
    # (a deterministic refinement of the old plain sort -- the D5d-accepted
    # delta); run_lengths on the key-sorted frame == the old maintain_order
    # agg; per-run cluster ids come from the run offsets.
    # Step 4 D3: sort members by __row_id__ within a cluster, as the polars
    # columnar path (#870) and golden_fused (spec 4.3) do. Sorting on the cluster
    # alone left merge_field's first-occurrence tie-breaks to the input order,
    # which on the arrow lane comes from a multi-threaded join: measured at 1M /
    # 5M, a polars-free run picked different length-tied winners on every run.
    sorted_frame = (
        _mf.sort(["__cluster_id__", "__row_id__"])
        if "__row_id__" in _mf.columns
        else _mf.sort(["__cluster_id__"])
    )
    size_list = sorted_frame.run_lengths("__cluster_id__")
    _cid_all = sorted_frame.column("__cluster_id__").to_list()
    cluster_ids = []
    _off = 0
    for _sz in size_list:
        cluster_ids.append(_cid_all[_off])
        _off += _sz

    user_cols = [c for c in sorted_frame.columns if not _is_internal(c) and c != "__cluster_id__"]
    col_arrays: dict[str, list] = {
        col: sorted_frame.column(col).to_list() for col in user_cols
    }
    has_source = "__source__" in sorted_frame.columns
    source_array = sorted_frame.column("__source__").to_list() if has_source else None
    has_row_id = "__row_id__" in sorted_frame.columns
    row_id_array = sorted_frame.column("__row_id__").to_list() if has_row_id else None

    # Lazy-load date columns when actually needed by a rule. Most workloads
    # use the default ``most_complete`` strategy and never reach this branch.
    date_arrays: dict[str, list] = {}

    default_rule = GoldenFieldRule(strategy=rules.default_strategy)

    results: list[dict] = []
    offset = 0
    # v1.18.2 (#429): cache per-cluster override lookup.
    cluster_overrides = getattr(rules, "cluster_overrides", None)
    for cid, size in zip(cluster_ids, size_list):
        result: dict = {}
        confidences: list[float] = []
        # Per-cluster override map for this cluster_id; falls through
        # to rules.field_rules when no override defined.
        per_cluster = (
            cluster_overrides.get(int(cid)) if cluster_overrides else None
        )
        # #678: remap this cluster's pair_scores from row-id keys to the
        # positional member indices merge_field/_confidence_majority use.
        # The cluster dict keys edges by __row_id__ (e.g. (10, 11)); the
        # merge functions key non_null by slice position (0..size-1). Build
        # a row_id -> position map from this cluster's row-id slice and
        # rewrite the edge keys. None (default) leaves pair_scores unset,
        # preserving the count-majority fallback.
        positional_pair_scores: dict[tuple[int, int], float] | None = None
        if cluster_pair_scores is not None and row_id_array is not None:
            cluster_scores = cluster_pair_scores.get(int(cid))
            if cluster_scores:
                row_slice = row_id_array[offset:offset + size]
                rid_to_pos = {rid: pos for pos, rid in enumerate(row_slice)}
                positional_pair_scores = {}
                for (rid_a, rid_b), score in cluster_scores.items():
                    pa = rid_to_pos.get(rid_a)
                    pb = rid_to_pos.get(rid_b)
                    if pa is not None and pb is not None:
                        positional_pair_scores[(pa, pb)] = score
        for col in user_cols:
            values = col_arrays[col][offset:offset + size]
            if per_cluster and col in per_cluster:
                field_rule = per_cluster[col]
            else:
                field_rule = rules.field_rules.get(col, default_rule)

            sources = None
            dates = None
            weights = None
            if field_rule.strategy == "source_priority" and source_array is not None:
                sources = source_array[offset:offset + size]
            elif field_rule.strategy == "most_recent" and field_rule.date_column:
                date_col = field_rule.date_column
                if date_col in sorted_frame.columns:
                    if date_col not in date_arrays:
                        date_arrays[date_col] = sorted_frame.column(date_col).to_list()
                    dates = date_arrays[date_col][offset:offset + size]
            if quality_scores is not None and row_id_array is not None:
                weights = [
                    quality_scores.get((rid, col), 1.0)
                    for rid in row_id_array[offset:offset + size]
                ]

            val, conf, idx = merge_field(
                values, field_rule, sources=sources, dates=dates, quality_weights=weights,
                pair_scores=positional_pair_scores,
            )
            field: dict = {"value": val, "confidence": conf}
            if provenance:
                # row_id_array is guaranteed non-None here (guarded above).
                field["source_row_id"] = (
                    row_id_array[offset + idx] if idx is not None else None
                )
            result[col] = field
            confidences.append(conf)

        result["__golden_confidence__"] = (
            sum(confidences) / len(confidences) if confidences else 0.0
        )
        result["__cluster_id__"] = cid
        results.append(result)
        offset += size

    return results


def golden_records_to_provenance(
    golden_records: list[dict],
    clusters: dict[int, dict],
    rules: GoldenRulesConfig,
) -> list[ClusterProvenance]:
    """Adapt ``build_golden_records_batch(..., provenance=True)`` output to the
    ``ClusterProvenance`` shape that lineage's ``golden_provenance`` consumes.

    Each enriched record dict ({col: {value, confidence, source_row_id}, plus
    ``__cluster_id__`` / ``__golden_confidence__``) becomes a
    ``ClusterProvenance``. ``cluster_quality`` / ``cluster_confidence`` come
    from ``clusters``; per-field ``strategy`` is re-derived from the rules
    (cluster override -> field rule -> default). ``candidates`` is always ``[]``
    -- the batch builder deliberately doesn't compute the per-row candidate
    list (that's the per-cluster work the vectorized path avoids), so this
    provenance is value + source_row_id, not the full slow-path candidate set.

    Requires the records to carry ``source_row_id`` (i.e. built with
    ``provenance=True``); missing keys degrade to ``None`` rather than raising.
    """
    cluster_overrides = getattr(rules, "cluster_overrides", None)

    def _strategy_for(cid: int, col: str) -> str:
        if cluster_overrides:
            per_cluster = cluster_overrides.get(int(cid))
            if per_cluster and col in per_cluster:
                return per_cluster[col].strategy
        rule = rules.field_rules.get(col)
        return rule.strategy if rule is not None else rules.default_strategy

    out: list[ClusterProvenance] = []
    for rec in golden_records:
        cid = rec["__cluster_id__"]
        cinfo = clusters.get(cid, {})
        carried = rec.get("__survivorship_prov__")
        if carried is not None:
            carried.cluster_id = cid
            carried.cluster_quality = cinfo.get("cluster_quality", "strong")
            carried.cluster_confidence = cinfo.get("confidence", 0.0)
            out.append(carried)
            continue
        fields: dict[str, FieldProvenance] = {}
        for col, info in rec.items():
            if col in ("__cluster_id__", "__golden_confidence__"):
                continue
            if not (isinstance(info, dict) and "value" in info):
                continue
            fields[col] = FieldProvenance(
                value=info["value"],
                source_row_id=info.get("source_row_id"),
                strategy=_strategy_for(cid, col),
                confidence=info.get("confidence", 0.0),
                candidates=[],
            )
        out.append(ClusterProvenance(
            cluster_id=cid,
            cluster_quality=cinfo.get("cluster_quality", "strong"),
            cluster_confidence=cinfo.get("confidence", 0.0),
            fields=fields,
        ))
    return out


def build_golden_record(
    cluster_df: pl.DataFrame,
    rules: GoldenRulesConfig,
    quality_scores: dict[tuple[int, str], float] | None = None,
) -> dict:
    """Build a golden record from a cluster DataFrame.

    Returns dict of {col: {"value": v, "confidence": c}, ...,
    "__golden_confidence__": mean_of_confidences}.
    """
    if _survivorship_active(rules):
        from goldenmatch.core.survivorship.conditions import build_resolution_order
        from goldenmatch.core.survivorship.resolve import resolve_cluster
        user_cols = [c for c in cluster_df.columns if not _is_internal(c) and c != "__cluster_id__"]
        order = build_resolution_order(rules.field_rules, rules.field_groups, user_cols)
        result, _prov = resolve_cluster(cluster_df, rules, order, quality_scores=quality_scores)
        return result

    result = {}
    confidences = []
    row_ids = cluster_df["__row_id__"].to_list() if "__row_id__" in cluster_df.columns else None

    for col in cluster_df.columns:
        if _is_internal(col):
            continue

        values = cluster_df[col].to_list()

        # Look up field rule or build default
        if col in rules.field_rules:
            field_rule = rules.field_rules[col]
        else:
            field_rule = GoldenFieldRule(strategy=rules.default_strategy)

        # Gather optional lists
        sources = None
        dates = None
        weights = None
        if field_rule.strategy == "source_priority" and "__source__" in cluster_df.columns:
            sources = cluster_df["__source__"].to_list()
        if field_rule.strategy == "most_recent" and field_rule.date_column:
            if field_rule.date_column in cluster_df.columns:
                dates = cluster_df[field_rule.date_column].to_list()
        if quality_scores is not None and row_ids is not None:
            weights = [quality_scores.get((rid, col), 1.0) for rid in row_ids]

        val, conf, _idx = merge_field(values, field_rule, sources=sources, dates=dates, quality_weights=weights)
        result[col] = {"value": val, "confidence": conf}
        confidences.append(conf)

    if confidences:
        result["__golden_confidence__"] = sum(confidences) / len(confidences)
    else:
        result["__golden_confidence__"] = 0.0

    return result


def build_golden_record_with_provenance(
    df: pl.DataFrame,
    rules: GoldenRulesConfig,
    clusters: dict[int, dict],
    quality_scores: dict[tuple[int, str], float] | None = None,
) -> GoldenRecordResult:
    """Build golden records with field-level provenance tracking."""
    golden_rows = []
    provenance_list = []

    cluster_col = "__cluster_id__"
    if cluster_col not in df.columns:
        # Single cluster case
        cluster_ids = [1]
        cluster_dfs = {1: df}
    else:
        cluster_ids = sorted(df[cluster_col].unique().to_list())
        cluster_dfs = {cid: df.filter(pl.col(cluster_col) == cid) for cid in cluster_ids}

    if _survivorship_active(rules):
        rows = build_golden_records_batch(df, rules, provenance=True)
        provenance_list = golden_records_to_provenance(rows, clusters, rules)
        golden_rows = []
        for rec in rows:
            row = {"__cluster_id__": rec["__cluster_id__"]}
            for col, val_info in rec.items():
                if col in ("__cluster_id__", "__golden_confidence__", "__survivorship_prov__"):
                    continue
                if isinstance(val_info, dict) and "value" in val_info:
                    row[col] = val_info["value"]
            golden_rows.append(row)
        golden_df = pl.DataFrame(golden_rows) if golden_rows else pl.DataFrame()
        return GoldenRecordResult(df=golden_df, provenance=provenance_list)

    for cid in cluster_ids:
        cluster_df = cluster_dfs[cid]
        cinfo = clusters.get(cid, {})
        row_ids = cluster_df["__row_id__"].to_list() if "__row_id__" in cluster_df.columns else list(range(len(cluster_df)))

        # Build golden record + provenance in a single pass (no double merge_field call)
        field_provenance = {}
        golden_row = {"__cluster_id__": cid}
        confidences = []

        for col in cluster_df.columns:
            if _is_internal(col):
                continue
            values = cluster_df[col].to_list()
            if col in rules.field_rules:
                field_rule = rules.field_rules[col]
            else:
                field_rule = GoldenFieldRule(strategy=rules.default_strategy)

            sources = None
            dates = None
            weights = None
            if field_rule.strategy == "source_priority" and "__source__" in cluster_df.columns:
                sources = cluster_df["__source__"].to_list()
            if field_rule.strategy == "most_recent" and field_rule.date_column:
                if field_rule.date_column in cluster_df.columns:
                    dates = cluster_df[field_rule.date_column].to_list()
            if quality_scores is not None and row_ids:
                weights = [quality_scores.get((rid, col), 1.0) for rid in row_ids]

            val, conf, src_idx = merge_field(values, field_rule, sources=sources, dates=dates, quality_weights=weights)
            confidences.append(conf)

            source_row_id = row_ids[src_idx] if src_idx is not None and src_idx < len(row_ids) else row_ids[0]

            candidates = []
            for rid, v in zip(row_ids, values):
                q = quality_scores.get((rid, col), 1.0) if quality_scores else 1.0
                candidates.append({"row_id": rid, "value": v, "quality": q})

            field_provenance[col] = FieldProvenance(
                value=val,
                source_row_id=source_row_id,
                strategy=field_rule.strategy,
                confidence=conf,
                candidates=candidates,
            )
            golden_row[col] = val

        golden_row["__golden_confidence__"] = sum(confidences) / len(confidences) if confidences else 0.0
        golden_rows.append(golden_row)

        provenance_list.append(ClusterProvenance(
            cluster_id=cid,
            cluster_quality=cinfo.get("cluster_quality", "strong"),
            cluster_confidence=cinfo.get("confidence", 0.0),
            fields=field_provenance,
        ))

    golden_df = pl.DataFrame(golden_rows) if golden_rows else pl.DataFrame()
    return GoldenRecordResult(df=golden_df, provenance=provenance_list)


# ---------------------------------------------------------------------------
# Arrow-native roadmap Phase 4 (#626): golden consumes columnar input
# ---------------------------------------------------------------------------
#
# Sibling function to ``build_golden_records_batch`` that accepts the
# Phase 2 two-frame cluster representation (``ClusterFrames``)
# directly, instead of requiring the caller to pre-build a
# ``multi_df`` with a ``__cluster_id__`` column. Today's
# implementation joins ``cluster_assignments`` against the source
# frame via a vectorized Polars expression and delegates to
# ``build_golden_records_batch`` -- same correctness contract, no perf
# regression (the join replaces a manual loop the caller would
# otherwise write).
#
# Why this phase exists: the existing ``build_golden_records_batch``
# requires its caller to materialize the per-cluster row assignment
# as a ``__cluster_id__`` column on the multi-member source slice. In
# the distributed identity / Splink-Spark Phase 5 path that means the
# driver must collect the cluster assignments via
# ``materialize_cluster_dict`` (the ~3 GB / 25M cheat-line). Phase 4
# gives the caller a single function: hand it the ``ClusterFrames``
# and the source df, get golden records out -- no manual cluster_id
# attachment, ready to consume directly from Phase 2's columnar
# shape.
#
# Spec: docs/superpowers/specs/2026-05-31-arrow-native-roadmap.md
# (gitignored).


def _multi_df_from_frames(
    source_df: pl.DataFrame,
    frames,  # cluster.ClusterFrames
) -> pl.DataFrame:
    """Join the assignments frame onto the source df, keeping only
    rows that belong to a multi-member, NON-oversized cluster.

    Returns a ``multi_df`` with a ``__cluster_id__`` column, the same
    shape the per-column golden aggregation runs on. Returns an empty
    frame (height 0) when there are no eligible clusters/rows.

    The cluster selection mirrors the dict pipeline's golden filter in
    ``pipeline.py`` (``info["size"] > 1 and not info["oversized"]``):
    oversized clusters are EXCLUDED, exactly like the legacy path.
    """
    # Singleton + oversized drop via the metadata frame. NOTE the
    # parentheses: Polars ``&`` binds tighter than ``>``, so the
    # unparenthesized ``pl.col("size") > 1 & ~pl.col("oversized")``
    # is a different (wrong) predicate.
    # W2c: routed through the Frame seam (select_eligible_clusters carries
    # the load-bearing parenthesization; joins are the W2b named variants).
    from goldenmatch.core.frame import ArrowFrame, to_frame

    src_frame = to_frame(source_df)
    meta = to_frame(frames.metadata)
    assign = to_frame(frames.assignments)
    # Deep-D2b/D6: joins are single-backend; normalize the (small) cluster
    # frames to the SOURCE lane in EITHER direction (zero-copy each way).
    if isinstance(src_frame, ArrowFrame) and not isinstance(meta, ArrowFrame):
        meta = ArrowFrame(frames.metadata.to_arrow())
        assign = ArrowFrame(frames.assignments.to_arrow())
    elif not isinstance(src_frame, ArrowFrame) and isinstance(meta, ArrowFrame):
        import polars as _pl_norm

        meta = to_frame(_pl_norm.from_arrow(frames.metadata))
        assign = to_frame(_pl_norm.from_arrow(frames.assignments))

    multi_cluster_ids = meta.select_eligible_clusters()

    # Vectorized join: attach __cluster_id__ to each source row whose
    # __row_id__ appears in the assignments frame. ``inner`` join
    # drops rows that aren't members of any eligible cluster.
    assignments_multi = (
        assign
        .join_inner(multi_cluster_ids, on="cluster_id")
        .rename({"cluster_id": "__cluster_id__"})
    )

    return (
        src_frame
        .join_inner(assignments_multi, left_on="__row_id__", right_on="member_id")
        .native
    )


def build_golden_records_from_frames(
    source_df: pl.DataFrame,
    frames,  # cluster.ClusterFrames; imported lazily to keep golden.py independent
    rules: GoldenRulesConfig,
    quality_scores: dict[tuple[int, str], float] | None = None,
    provenance: bool = False,
    cluster_pair_scores: dict[int, dict[tuple[int, int], float]] | None = None,
) -> tuple[pl.DataFrame | None, list[dict]]:
    """Phase 4 entry point: build golden records from a Phase-2
    ``ClusterFrames`` plus the source DataFrame.

    Args:
        source_df: Original source data with a ``__row_id__`` column.
            Rows NOT referenced by ``frames.assignments.member_id`` are
            silently dropped (they're singletons; golden only operates
            on multi-member clusters).
        frames: ``ClusterFrames`` from
            ``cluster.build_clusters_v2_columnar`` (or equivalent). The
            ``assignments`` frame must have ``cluster_id`` (i64) and
            ``member_id`` (i64) columns. The ``metadata`` frame is read
            to filter singletons (``size``) AND oversized clusters
            (``oversized``) -- matching the dict pipeline's golden
            selection ``size > 1 and not oversized``.
        rules: forwarded to the golden builder unchanged.
        quality_scores, provenance: forwarded unchanged.
        cluster_pair_scores: optional ``{cluster_id: {(row_a, row_b): score}}``
            forwarded to the slow batch builder so the ``confidence_majority``
            strategy can weight survivorship by edge confidence. The frames-out
            cluster dict carries no pair_scores, so the caller sources these from
            the ``ClusterPairScores`` view. Dropped on the fast path (which never
            consults pair scores).

    Returns:
        A ``(golden_df, golden_records)`` tuple. Exactly one slot is
        populated, mirroring the dict pipeline's fast/slow decision:

        - FAST path (``not provenance`` AND
          ``_polars_native_eligible(rules, quality_scores=quality_scores)``,
          i.e. no quality_scores -- they'd be dropped by the columnar
          builder): returns ``(golden_df, [])`` where ``golden_df`` is the
          columnar ``pl.DataFrame`` from ``build_golden_records_df``.
        - SLOW path (provenance requested OR quality_scores present OR
          custom field rules): returns ``(None, golden_records)`` where
          ``golden_records`` is the ``list[dict]`` from
          ``build_golden_records_batch``.

        The fast path DROPS quality_scores/provenance, so it fires ONLY
        when both are absent (same gate as ``pipeline.py``).

    Empty cases (both slots empty):
        - empty ``source_df`` -> ``(None, [])``.
        - empty ``assignments`` -> ``(None, [])``.
        - assignments contains only member_ids absent from
          ``source_df`` -> ``(None, [])`` (those clusters are silently
          dropped, consistent with the existing pipeline).
    """
    from goldenmatch.core.frame import to_frame as _tf_frames

    _src = _tf_frames(source_df)
    if _src.height == 0 or _tf_frames(frames.assignments).height == 0:
        return None, []

    if "__row_id__" not in _src.columns:
        raise ValueError(
            "build_golden_records_from_frames: source_df must contain a "
            "__row_id__ column. Use "
            "source_df.with_row_index(name='__row_id__') if your input "
            "frame doesn't have one.",
        )

    # Deep-D2b: on a non-polars source this builder is the KERNEL-DECLINE
    # path (the pipeline tried the fused kernel first) -- recompute multi_df
    # on the POLARS lane from a bridged source rather than bridging the
    # Acero join output: join ROW ORDER differs between engines, and the
    # batch builder's tie-breaks (first-occurrence) are order-sensitive.
    # Recomputing via the polars join is byte-identical to the classic lane
    # by construction.
    from goldenmatch.core.frame import is_polars_dataframe as _is_pl_df_g

    if not _is_pl_df_g(source_df) and _polars_importable():
        from goldenmatch.core.frame import Frame

        _native = source_df.native if isinstance(source_df, Frame) else source_df
        source_df = pl.from_arrow(_native)  # type: ignore[assignment]
    # Zero-polars env: proceed on the arrow join directly -- there is no
    # polars parity target to match; the arrow join order is deterministic
    # and the builders' winners remain valid (correct-but-different
    # tie-breaks, the spec's fallback-lane contract).

    multi_df = _multi_df_from_frames(source_df, frames)

    if _tf_frames(multi_df).height == 0:
        return None, []

    # Preserve the dict pipeline's fast/slow decision (pipeline.py
    # ~:1598). The fast columnar path drops quality_scores + provenance,
    # so it's only valid when BOTH are absent.
    fast_eligible = (
        not provenance
        and _polars_native_eligible(rules, quality_scores=quality_scores)
        and _polars_importable()  # WALL optimization; seam batch otherwise
    )
    if fast_eligible:
        golden_df = build_golden_records_df(multi_df, rules)
        return golden_df, []

    golden_records = build_golden_records_batch(
        multi_df,
        rules,
        quality_scores=quality_scores,
        provenance=provenance,
        cluster_pair_scores=cluster_pair_scores,
    )
    return None, golden_records

