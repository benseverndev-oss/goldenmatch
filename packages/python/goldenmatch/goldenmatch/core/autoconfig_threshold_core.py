"""Route the weighted-matchkey threshold decision through ``autoconfig-core``.

Migration M9 of ``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``:
the threshold of a weighted matchkey is decided by the Rust core
(``autoconfig-core/src/weighted_threshold.rs``) in the three steps Python takes
at three points of the build:

- ``ladder``: ``autoconfig._adaptive_threshold`` (``build_matchkeys``);
- ``nudge``: the null-rate / length adjustment (step 3 of ``_legacy_auto_configure_v0``);
- ``finalize``: ``_drop_uninformative_blocking_fields`` (drop the fields the
  final blocking makes constant, rescale the threshold over the surviving
  weight) then ``_drop_constant_scored_fields`` (drop the fields whose column is
  constant in the full frame), in ``_rebuild_from_decisions``.

Boundary (design doc §3): JSON in, JSON out, nothing bulk. The final blocking
crosses as its ``keys`` / ``passes``; the only frame measurement,
``full_n_distinct``, was taken by the profiler and crosses per profile.

Each ``core_*`` function returns :data:`NOT_ROUTED` when the native kernel is
off or the input cannot cross (a non-finite float, a missing weight, a
non-numeric profile stat); the caller then runs the pure-Python reference
(``autoconfig._adaptive_threshold_pure`` / ``_nudge_weighted_thresholds_pure`` /
``_finalize_weighted_matchkeys_pure``), which stays exact behind
``GOLDENMATCH_NATIVE=0`` (D5). ``tests/test_autoconfig_threshold_core_parity.py``
holds the two equal.

Floating point: the core reproduces CPython's own arithmetic (``sum`` is the
compensated summation of CPython 3.12+, ``round(x, 4)`` ties to even), so the
thresholds are bit-identical, not merely close. One documented edge: on CPython
3.11 ``sum`` is plain left-to-right addition, so a mean that lands within an ulp
of the 0.15 / 5 nudge boundaries could differ there.
"""
from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from goldenmatch.config.schemas import BlockingConfig, MatchkeyConfig, MatchkeyField
    from goldenmatch.core.autoconfig import ColumnProfile


class _NotRouted:
    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return "NOT_ROUTED"


#: Sentinel: the core was not asked; run the pure-Python reference.
NOT_ROUTED: Any = _NotRouted()

_SYMBOL = "autoconfig_decide_threshold"

#: Kernel calls made by this process, per step (the parity test asserts they move).
CALLS = {"ladder": 0, "nudge": 0, "finalize": 0}


def _kernel() -> Any | None:
    from goldenmatch.core._native_loader import native_enabled, native_module

    if not native_enabled("autoconfig", _SYMBOL):
        return None
    return getattr(native_module(), _SYMBOL, None)


def _num(x: Any) -> float:
    """A finite float, or ValueError (the input then does not cross)."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise ValueError(f"not a number: {x!r}")
    v = float(x)
    if not math.isfinite(v):
        raise ValueError("non-finite")
    return v


def _field(f: MatchkeyField, *, weighted: bool) -> dict[str, Any]:
    # Only a weighted matchkey's weights are read (the rescale). `fuzzy_weight`
    # raises ValueError on a missing weight, so a validator bypass does not
    # cross and the pure path raises as it always has.
    return {
        "field": f.field,
        "scorer": f.scorer,
        "weight": _num(f.fuzzy_weight) if weighted else None,
    }


def _matchkey(mk: MatchkeyConfig) -> dict[str, Any]:
    kind = getattr(mk, "type", None)
    return {
        "name": mk.name,
        "type": kind,
        "threshold": None if mk.threshold is None else _num(mk.threshold),
        "fields": [
            _field(f, weighted=kind == "weighted") for f in (getattr(mk, "fields", None) or [])
        ],
    }


def _blocking_key(k: Any) -> dict[str, Any]:
    return {"fields": list(k.fields), "transforms": list(k.transforms or [])}


def blocking_input(blocking: BlockingConfig | None) -> dict[str, Any] | None:
    """The final ``BlockingConfig`` as the core reads it (``keys`` / ``passes``)."""
    if blocking is None:
        return None
    return {
        "keys": [_blocking_key(k) for k in (getattr(blocking, "keys", None) or [])],
        "passes": [_blocking_key(k) for k in (getattr(blocking, "passes", None) or [])],
    }


def ladder_input(fields: list[MatchkeyField]) -> dict[str, Any]:
    return {"step": "ladder", "scorers": [f.scorer for f in fields]}


def nudge_input(matchkeys: list[MatchkeyConfig], profiles: list[ColumnProfile]) -> dict[str, Any]:
    return {
        "step": "nudge",
        "matchkeys": [_matchkey(mk) for mk in matchkeys],
        "profiles": [
            {"name": p.name, "null_rate": _num(p.null_rate), "avg_len": _num(p.avg_len)}
            for p in profiles
        ],
    }


def finalize_input(
    matchkeys: list[MatchkeyConfig],
    blocking: BlockingConfig | None,
    profiles: list[ColumnProfile],
) -> dict[str, Any]:
    return {
        "step": "finalize",
        "matchkeys": [_matchkey(mk) for mk in matchkeys],
        "profiles": [
            {
                "name": p.name,
                "full_n_distinct": (
                    None if p.full_n_distinct is None else int(p.full_n_distinct)
                ),
            }
            for p in profiles
        ],
        "blocking": blocking_input(blocking),
    }


def _call(step: str, build: Any) -> Any:
    fn = _kernel()
    if fn is None:
        return NOT_ROUTED
    try:
        payload = json.dumps(build(), allow_nan=False)
    except (TypeError, ValueError):
        return NOT_ROUTED
    CALLS[step] += 1
    return json.loads(fn(payload))


def core_adaptive_threshold(fields: list[MatchkeyField]) -> Any:
    """The ladder in the core (a float), or :data:`NOT_ROUTED`."""
    out = _call("ladder", lambda: ladder_input(fields))
    return out if out is NOT_ROUTED else float(out["threshold"])


def core_nudge_thresholds(matchkeys: list[MatchkeyConfig], profiles: list[ColumnProfile]) -> Any:
    """Per-matchkey thresholds after the nudge, or :data:`NOT_ROUTED`."""
    out = _call("nudge", lambda: nudge_input(matchkeys, profiles))
    return out if out is NOT_ROUTED else [m["threshold"] for m in out["matchkeys"]]


def core_finalize(
    matchkeys: list[MatchkeyConfig],
    blocking: BlockingConfig | None,
    profiles: list[ColumnProfile],
) -> Any:
    """Per-matchkey ``{threshold, keep, blocking_dropped, blocking_share_pct,
    constant_dropped}``, or :data:`NOT_ROUTED`."""
    out = _call("finalize", lambda: finalize_input(matchkeys, blocking, profiles))
    return out if out is NOT_ROUTED else out["matchkeys"]
