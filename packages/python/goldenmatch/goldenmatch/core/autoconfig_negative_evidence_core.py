"""Route the negative-evidence gate through ``autoconfig-core``.

Migration M8 of ``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``:
which identity-prior columns ``promote_negative_evidence`` adds as negative
evidence on each weighted and exact matchkey is decided by the Rust core
(``autoconfig-core/src/negative_evidence.rs``, ``decide_negative_evidence``).

Boundary (design doc §3): JSON in, JSON out, nothing bulk. The config crosses
as a slim projection (matchkey name, type, field names, existing negative
evidence field names, threshold; the blocking keys' fields), the column priors
as ``identity_score`` plus the FD confidence. The host measures, the core
decides: FD confidence (``fd_identity_scores``, behind
``GOLDENMATCH_FD_NEGATIVE_EVIDENCE``) is measured up front, as the pure path
does; the cardinality ratio and the numeric-id flag read the frame and are
measured only when the core asks for them (its ``need`` reply), so the host
reads no more of the frame than the pure loop would.

:func:`core_promote_negative_evidence` returns :data:`NOT_ROUTED` when the
native kernel is off or the input cannot cross (a non-finite float), and the
caller then runs ``autoconfig_negative_evidence._promote_negative_evidence_pure``,
which stays exact behind ``GOLDENMATCH_NATIVE=0`` (D5).
``tests/test_autoconfig_negative_evidence_core_parity.py`` holds the two equal.
"""
from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from goldenmatch.config.schemas import GoldenMatchConfig
    from goldenmatch.core.complexity_profile import ColumnPrior

logger = logging.getLogger("goldenmatch.core.autoconfig_negative_evidence")


class _NotRouted:
    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return "NOT_ROUTED"


#: Sentinel: the core was not asked; run the pure-Python reference.
NOT_ROUTED: Any = _NotRouted()

_SYMBOL = "autoconfig_decide_negative_evidence"

#: Kernel calls made by this process (the parity test asserts it moves).
CALLS = {"decide_negative_evidence": 0}

# need -> answer -> call again: cardinality, then numeric id, then decided.
_MAX_ROUNDS = 4


def _kernel() -> Any | None:
    from goldenmatch.core._native_loader import native_enabled, native_module

    if not native_enabled("autoconfig", _SYMBOL):
        return None
    return getattr(native_module(), _SYMBOL, None)


def _blocking_json(config: GoldenMatchConfig) -> dict[str, Any] | None:
    b = config.blocking
    if b is None:
        return None
    return {"keys": [{"fields": list(k.fields or [])} for k in (b.keys or [])]}


def ne_input(
    config: GoldenMatchConfig,
    n_rows: int,
    column_priors: dict[str, ColumnPrior],
    fd_scores: dict[str, float],
    *,
    full_frame: bool,
) -> dict[str, Any]:
    """The core's ``NeInput`` before any frame measurement is answered."""
    return {
        "n_rows": int(n_rows),
        "full_frame": bool(full_frame),
        "matchkeys": [
            {
                "name": mk.name,
                "type": mk.type,
                "fields": [{"field": f.field} for f in mk.fields],
                "negative_evidence": (
                    [{"field": n.field} for n in mk.negative_evidence]
                    if mk.negative_evidence is not None
                    else None
                ),
                "threshold": None if mk.threshold is None else float(mk.threshold),
            }
            for mk in (config.matchkeys or [])
        ],
        "blocking": _blocking_json(config),
        "columns": [
            {
                "name": col,
                "identity_score": float(prior.identity_score),
                "fd_confidence": float(fd_scores.get(col, 0.0)),
            }
            for col, prior in column_priors.items()
        ],
        "cardinality": {},
        "numeric_id": {},
    }


def _cardinality(frame: Any, height: int, col: str) -> float | None:
    """``n_unique / n_rows`` on the frame (nulls are one value); ``None`` when
    the frame lacks the column or cannot count it (the pure path skips both)."""
    from goldenmatch.core.frame import to_frame

    f = to_frame(frame)  # idempotent; names on both engines
    if col not in f.columns:
        return None
    try:
        return f.column(col).n_unique() / max(1, height)
    except Exception:
        return None


def decide(payload: dict[str, Any], frame: Any, height: int, fn: Any) -> dict[str, Any]:
    """Run the need round-trip to a decision, measuring on ``frame``."""
    from goldenmatch.core.autoconfig_negative_evidence import _looks_like_numeric_id

    for _ in range(_MAX_ROUNDS):
        CALLS["decide_negative_evidence"] += 1
        out = json.loads(fn(json.dumps(payload, allow_nan=False)))
        if out["kind"] == "decided":
            return out
        for col in out["cardinality"]:
            payload["cardinality"][col] = _cardinality(frame, height, col)
        for col in out["numeric_id"]:
            payload["numeric_id"][col] = _looks_like_numeric_id(frame, col)
    raise RuntimeError("decide_negative_evidence did not converge")  # pragma: no cover


def core_promote_negative_evidence(
    config: GoldenMatchConfig,
    df: Any,
    column_priors: dict[str, ColumnPrior],
    *,
    full_frame: bool = True,
) -> Any:
    """``promote_negative_evidence`` with the gate decided in the core, or
    :data:`NOT_ROUTED`."""
    fn = _kernel()
    if fn is None:
        return NOT_ROUTED
    from goldenmatch.config.schemas import NegativeEvidenceField
    from goldenmatch.core.autoconfig_negative_evidence import _fd_negative_evidence_enabled
    from goldenmatch.core.frame import to_frame

    frame = to_frame(df)
    height = frame.height
    fd_scores: dict[str, float] = {}
    if height and column_priors and _fd_negative_evidence_enabled():
        from goldenmatch.core.quality import fd_identity_scores

        fd_scores = fd_identity_scores(df) or {}
    payload = ne_input(config, height, column_priors, fd_scores, full_frame=full_frame)
    try:
        json.dumps(payload, allow_nan=False)
    except ValueError:
        return NOT_ROUTED
    out = decide(payload, frame, height, fn)
    if out["unchanged"]:
        return config

    new_matchkeys = []
    for mk, d in zip(config.matchkeys or [], out["matchkeys"]):
        if not d["walked"]:
            new_matchkeys.append(mk)
            continue
        for col in d["row_keys"]:
            logger.info(
                "auto-config: not promoting negative_evidence field=%s on "
                "matchkey=%s (unique on every row -- a row key, so "
                "disagreement carries no identity signal)",
                col, mk.name,
            )
        new_ne = list(mk.negative_evidence) if mk.negative_evidence else []
        for f in d["add"]:
            new_ne.append(NegativeEvidenceField(**f))
            col = f["field"]
            logger.info(
                "auto-config: promoted negative_evidence field=%s on matchkey=%s "
                "(identity_score=%.2f, fd_conf=%.2f, cardinality_ratio=%.2f, scorer=%s)",
                col, mk.name, column_priors[col].identity_score,
                fd_scores.get(col, 0.0), payload["cardinality"][col], f["scorer"],
            )
        if mk.threshold is None and d["threshold"] is not None:
            logger.info(
                "auto-config: set default threshold=0.5 on exact matchkey=%s "
                "(NE was added; threshold was None)",
                mk.name,
            )
        new_matchkeys.append(
            mk.model_copy(update={
                "negative_evidence": new_ne if new_ne else None,
                "threshold": mk.threshold if d["threshold"] == mk.threshold else d["threshold"],
            })
        )
    return config.model_copy(update={"matchkeys": new_matchkeys})
