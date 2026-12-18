"""v1.11: eager promotion of identity-prior columns to negative evidence.

Spec: docs/superpowers/specs/2026-05-08-autoconfig-negative-evidence-and-clustered-identity-design.md §Architecture #2.

Pure function — no controller state, no I/O. Called from auto_configure_df
between config-v0 build and the iteration loop.
"""
from __future__ import annotations

import logging

from goldenmatch._polars_lazy import pl
from goldenmatch.config.schemas import (
    BlockingConfig,
    GoldenMatchConfig,
    MatchkeyConfig,
    NegativeEvidenceField,
)
from goldenmatch.core.complexity_profile import ColumnPrior

logger = logging.getLogger(__name__)

_IDENTITY_SCORE_THRESHOLD = 0.75
_CARDINALITY_THRESHOLD = 0.5
_DEFAULT_NE_THRESHOLD = 0.4
_DEFAULT_NE_PENALTY = 0.3
# FD-driven NE (GoldenCheck door #3): a column that functionally determines
# another at >= this confidence is admitted as a data-driven identity anchor,
# even when the name-based identity_score misses it. OFF by default; enable with
# GOLDENMATCH_FD_NEGATIVE_EVIDENCE=1 (the #662 kill-switch pattern). Spec:
# docs/design/2026-06-07-fd-negative-evidence-design.md.
_FD_ANCHOR_THRESHOLD = 0.95


def _fd_negative_evidence_enabled() -> bool:
    import os

    val = os.environ.get("GOLDENMATCH_FD_NEGATIVE_EVIDENCE")
    return val is not None and val.lower() in ("1", "true", "yes", "on")


def _pick_scorer_for_column(col_name: str, col_type: str) -> tuple[list[str], str]:
    """Pick (transforms, scorer) tuple for negative-evidence on a column.

    Scoring is name-keyed (col_name substring match) because the Polars
    dtype class name passed as col_type (e.g. "utf8", "int64") does NOT
    match the ColumnType vocabulary this function expects ("email", "phone",
    etc.) — see Phase 1 review fix S3-4.  The col_type branches are kept
    for future callers that pass a ColumnType-vocabulary string.

    Always returns a scorer from VALID_SCORERS.  Defaults to ([], 'ensemble')
    for unknown column types.
    """
    name_lower = col_name.lower()
    type_lower = (col_type or "").lower()

    if "phone" in name_lower or type_lower == "phone":
        return (["digits_only"], "exact")
    if "email" in name_lower or type_lower == "email":
        return ([], "token_sort")
    if "address" in name_lower or "addr" in name_lower or type_lower == "address":
        return ([], "token_sort")
    if type_lower in {"date", "datetime"}:
        return ([], "exact")
    return ([], "ensemble")


def _is_row_key(cardinality_ratio: float, transforms: list[str], scorer: str) -> bool:
    """True when disagreement on this column says nothing about identity.

    A column with a distinct value on every row of the FULL frame never agrees
    on any pair, so an NE penalty on it fires on every pair, true duplicates
    included. That is the row-primary-key shape (`id`, `row_id`), the same
    "perfectly-unique surrogate" that `autoconfig._is_perfect_surrogate` already
    keeps out of exact matchkeys. Promoting it cost a zero-config dedupe of 12
    obvious customer records every duplicate but one.

    Limited to GENERIC columns, compared raw ([] transforms, the fallback
    `ensemble` scorer). A recognised contact field can be raw-unique yet agree
    after normalisation ("555-201-3344" vs "(555) 201-3344" under digits_only),
    so its disagreement still carries signal and its NE is kept.
    """
    return cardinality_ratio >= 1.0 and not transforms and scorer == "ensemble"


_NUMERIC_ID_SAMPLE = 1000


def _looks_like_numeric_id(frame: object, col: str) -> bool:
    """True when the column's values are whole numbers or digit strings.

    Checked on the head of the column only, so it stays O(1) at scale. Floats
    are excluded: a fractional column is an amount or a measurement, not an id.
    """
    try:
        values = frame.slice(0, _NUMERIC_ID_SAMPLE).column(col).to_list()  # type: ignore[attr-defined]
    except Exception:
        return False
    seen = False
    for v in values:
        if v is None:
            continue
        if isinstance(v, bool):
            return False
        if isinstance(v, int) or (isinstance(v, str) and v.strip().isdigit()):
            seen = True
            continue
        return False
    return seen


def _is_in_matchkey_fields(col: str, mk: MatchkeyConfig) -> bool:
    """Return True if col appears in the positive fields of this matchkey."""
    return any(f.field == col for f in mk.fields)


def _is_exact_matchkey_field(col: str, all_matchkeys: list[MatchkeyConfig]) -> bool:
    """Return True if col is used as a field in any exact matchkey.

    NE promotion is gated on this check (Phase 7 fix): auto-promoted NE is
    only safe when the column already has an exact-matchkey counterpart.
    Without an exact matchkey, a disagreeing phone/email in a pair captured
    by the weighted matchkey is ambiguous (could be corruption, not an FP),
    and the NE penalty will cause recall regression on noisy ER datasets.
    """
    return any(
        mk.type == "exact" and any(f.field == col for f in mk.fields)
        for mk in all_matchkeys
    )


def _is_in_blocking(col: str, blocking: BlockingConfig | None) -> bool:
    """Return True if col appears in any blocking key's fields list."""
    if blocking is None:
        return False
    for key in blocking.keys or []:
        if col in (key.fields or []):
            return True
    return False


def promote_negative_evidence(
    config: GoldenMatchConfig,
    df: pl.DataFrame,
    column_priors: dict[str, ColumnPrior],
    *,
    full_frame: bool = True,
) -> GoldenMatchConfig:
    """Add NE fields to weighted and exact matchkeys from column priors.

    M8 (``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``):
    the gate is decided by ``autoconfig-core`` (``decide_negative_evidence``)
    through the native kernel; this host measures what reads the frame
    (``autoconfig_negative_evidence_core``). With the kernel off,
    :func:`_promote_negative_evidence_pure` (the reference, documented below)
    runs instead. The two are held equal by
    ``tests/test_autoconfig_negative_evidence_core_parity.py``.
    """
    from goldenmatch.core.autoconfig_negative_evidence_core import (
        NOT_ROUTED,
        core_promote_negative_evidence,
    )

    routed = core_promote_negative_evidence(
        config, df, column_priors, full_frame=full_frame
    )
    if routed is not NOT_ROUTED:
        return routed
    return _promote_negative_evidence_pure(
        config, df, column_priors, full_frame=full_frame
    )


def _promote_negative_evidence_pure(
    config: GoldenMatchConfig,
    df: pl.DataFrame,
    column_priors: dict[str, ColumnPrior],
    *,
    full_frame: bool = True,
) -> GoldenMatchConfig:
    """Pure-Python reference of the gate. Add NE fields to weighted AND exact matchkeys based on column priors.

    v1.12: walks all matchkey types (was weighted-only in v1.11).
    Probabilistic matchkeys are still skipped (see §Non-goals in spec).

    Eligibility per column (weighted matchkey branch):
        column_priors[col].identity_score >= _IDENTITY_SCORE_THRESHOLD (0.75)
        AND col is used as a field in at least one exact matchkey
          (prevents recall regression on noisy ER data — Phase 7 fix)
        AND cardinality_ratio (n_unique / n_rows) >= _CARDINALITY_THRESHOLD (0.5)
        AND col NOT in this weighted matchkey's fields
        AND col NOT in blocking.keys

    Eligibility per column (exact matchkey branch — v1.12):
        Same identity_score + cardinality gates apply.
        The _is_exact_matchkey_field gate is SKIPPED — its rationale
        (anchor safety) doesn't apply when iterating the exact matchkey itself.
        When NE is added to an exact matchkey with threshold=None, the
        threshold is set to 0.5 to activate score-and-threshold filtering.

    Row-key gate (both branches): a generic column unique on every row of
    `df` is skipped (`_is_row_key`). Applied only when `full_frame` is True:
    uniqueness over a SAMPLE rises toward 1.0 for every real identifier as the
    frame grows, so a sample cannot tell a row key from an identifier. The
    distributed path passes a sample and `full_frame=False`.

    Idempotent: skips columns already in the NE list for each matchkey.

    Returns a new GoldenMatchConfig (via model_copy); does not mutate input.
    Empty df or empty column_priors → returns config unchanged.
    """
    from goldenmatch.core.frame import to_frame

    _f = to_frame(df)  # arrow-port: seam is_empty/columns/column
    _f_height = _f.height
    if _f_height == 0 or not column_priors:
        return config

    all_matchkeys = list(config.matchkeys or [])

    # FD-driven identity anchors (door #3): d[col] = strongest FD col supports as
    # a determinant. Empty unless the env flag is on -> byte-identical to before.
    fd_scores: dict[str, float] = {}
    if _fd_negative_evidence_enabled():
        from goldenmatch.core.quality import fd_identity_scores

        fd_scores = fd_identity_scores(df) or {}

    new_matchkeys: list[MatchkeyConfig] = []
    for mk in (config.matchkeys or []):
        # v1.12: walk weighted AND exact matchkeys; skip probabilistic + others
        if mk.type not in ("weighted", "exact"):
            new_matchkeys.append(mk)
            continue

        existing_ne_fields: set[str] = {n.field for n in (mk.negative_evidence or [])}
        new_ne: list[NegativeEvidenceField] = list(mk.negative_evidence) if mk.negative_evidence else []

        for col, prior in column_priors.items():
            # Already in NE list (idempotency guard)
            if col in existing_ne_fields:
                continue
            # Identity gate: the name/heuristic identity_score (>= 0.75) OR a
            # data-driven FD anchor (col determines other cols at >= 0.95). The
            # FD path admits high-cardinality identity anchors the name heuristic
            # misses (oddly-named keys); fd_conf is 0 when the flag is off, so
            # this reduces to the original gate.
            fd_conf = fd_scores.get(col, 0.0)
            admitted_via_fd = (
                prior.identity_score < _IDENTITY_SCORE_THRESHOLD
                and fd_conf >= _FD_ANCHOR_THRESHOLD
            )
            if prior.identity_score < _IDENTITY_SCORE_THRESHOLD and not admitted_via_fd:
                continue
            # v1.12: apply _is_exact_matchkey_field gate ONLY on weighted branch.
            # The gate's rationale (anchor safety for NE-on-weighted) doesn't apply
            # when iterating an exact matchkey for itself — skip gate on exact branch.
            if mk.type == "weighted":
                if not _is_exact_matchkey_field(col, all_matchkeys):
                    continue
            # Positive matchkey fields gate (this matchkey)
            if _is_in_matchkey_fields(col, mk):
                continue
            # Blocking gate
            if _is_in_blocking(col, config.blocking):
                continue
            # Column must exist in df for cardinality check
            if col not in _f.columns:
                continue
            # Cardinality gate
            try:
                cardinality_ratio = _f.column(col).n_unique() / max(1, _f_height)
            except Exception:
                continue
            if cardinality_ratio < _CARDINALITY_THRESHOLD:
                continue

            # NOTE: col_type_hint is intentionally empty ("") here.
            # df.schema.get(col).__class__.__name__.lower() returns Polars dtype
            # names like "utf8" or "int64", NOT the ColumnType vocabulary
            # ("email", "phone", "address") that _pick_scorer_for_column's
            # type-keyed branches expect.  Passing "" ensures the name-keyed
            # branches in _pick_scorer_for_column handle the dispatch.
            col_type_hint = ""
            transforms, scorer = _pick_scorer_for_column(col, col_type_hint)
            if full_frame and _is_row_key(cardinality_ratio, transforms, scorer):
                logger.info(
                    "auto-config: not promoting negative_evidence field=%s on "
                    "matchkey=%s (unique on every row -- a row key, so "
                    "disagreement carries no identity signal)",
                    col, mk.name,
                )
                continue
            if scorer == "ensemble" and not transforms and _looks_like_numeric_id(_f, col):
                # #3012: an identifier either matches or it does not. The
                # fallback `ensemble` scorer compared numeric ids as text, so
                # "1003" vs "1004" (3 of 4 characters shared) cleared the NE
                # threshold and two different account numbers never fired.
                scorer = "exact"

            # FD-admitted fields scale the penalty by FD confidence (capped at the
            # default); name-admitted fields keep the default penalty.
            penalty = _DEFAULT_NE_PENALTY
            if admitted_via_fd:
                penalty = round(_DEFAULT_NE_PENALTY * fd_conf, 4)

            new_ne.append(NegativeEvidenceField(
                field=col,
                transforms=transforms,
                scorer=scorer,
                threshold=_DEFAULT_NE_THRESHOLD,
                penalty=penalty,
            ))
            logger.info(
                "auto-config: promoted negative_evidence field=%s on matchkey=%s "
                "(identity_score=%.2f, fd_conf=%.2f, cardinality_ratio=%.2f, scorer=%s)",
                col, mk.name, prior.identity_score, fd_conf, cardinality_ratio, scorer,
            )

        # v1.12: when NE was added to an exact matchkey with threshold=None,
        # set threshold=0.5 to activate the score-and-threshold scoring path.
        # Preserve user-set thresholds unchanged.
        new_threshold = mk.threshold
        if mk.type == "exact" and len(new_ne) > len(existing_ne_fields):
            if mk.threshold is None:
                new_threshold = 0.5
                logger.info(
                    "auto-config: set default threshold=0.5 on exact matchkey=%s "
                    "(NE was added; threshold was None)",
                    mk.name,
                )

        new_matchkeys.append(
            mk.model_copy(update={
                "negative_evidence": new_ne if new_ne else None,
                "threshold": new_threshold,
            })
        )

    return config.model_copy(update={"matchkeys": new_matchkeys})
