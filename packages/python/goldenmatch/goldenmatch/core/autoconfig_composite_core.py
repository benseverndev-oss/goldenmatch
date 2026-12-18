"""Route the composite identity matchkeys through ``autoconfig-core``.

Migration M5 of ``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``:
the composite exact matchkeys ``build_matchkeys`` ORs in after the single-field
exact keys (``exact_identity``, ``phonetic_identity``, ``exact_identity_name``)
are decided by the Rust core (``autoconfig-core/src/composite.rs``).

Boundary (design doc §3): JSON in, JSON out, nothing bulk. Each column crosses
as its name, ``col_type``, null rate and cardinality ratio. The one fact that
reads the frame, the sample ``n_unique`` of a date / year column (the #510
phonetic-anchor test), is measured here and crosses as ``anchor_n_unique``
(``None`` when there is no frame or the frame lacks the column, which makes the
core fall back to the cardinality ratio, as the Python reference does).

:func:`core_composite_matchkeys` returns :data:`NOT_ROUTED` when the native
kernel is off or the input cannot cross (a non-finite float), and the caller
then runs the pure-Python reference ``autoconfig._build_composite_matchkeys_pure``,
which stays exact behind ``GOLDENMATCH_NATIVE=0`` (D5).
``tests/test_autoconfig_composite_core_parity.py`` holds the two equal.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from goldenmatch.config.schemas import MatchkeyConfig
    from goldenmatch.core.autoconfig import ColumnProfile


class _NotRouted:
    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return "NOT_ROUTED"


#: Sentinel: the core was not asked; run the pure-Python reference.
NOT_ROUTED: Any = _NotRouted()

_SYMBOL = "autoconfig_decide_composite_matchkeys"

#: Kernel calls made by this process (the parity test asserts it moves).
CALLS = {"decide_composite_matchkeys": 0}


def _kernel() -> Any | None:
    from goldenmatch.core._native_loader import native_enabled, native_module

    if not native_enabled("autoconfig", _SYMBOL):
        return None
    return getattr(native_module(), _SYMBOL, None)


def _anchor_n_unique(p: ColumnProfile, df: Any) -> int | None:
    """Host measurement: distinct values of a date / year column on the sample
    (``autoconfig._anchor_n_unique``, the same measurement the pure path makes)."""
    from goldenmatch.core.autoconfig import _anchor_n_unique as measure

    if p.col_type not in ("year", "date"):
        return None
    return measure(p, df)


def composite_input(profiles: list[ColumnProfile], df: Any = None) -> dict[str, Any]:
    """The core's ``CompositeInput`` for these profiles (and sample frame)."""
    return {
        "columns": [
            {
                "name": p.name,
                "col_type": p.col_type,
                "null_rate": float(p.null_rate),
                "cardinality_ratio": float(p.cardinality_ratio),
                "anchor_n_unique": _anchor_n_unique(p, df),
            }
            for p in profiles
        ],
    }


def to_matchkeys(out: list[dict[str, Any]]) -> list[MatchkeyConfig]:
    from goldenmatch.config.schemas import MatchkeyConfig, MatchkeyField

    return [
        MatchkeyConfig(
            name=mk["name"],
            type=mk["type"],
            fields=[
                MatchkeyField(field=f["field"], transforms=list(f["transforms"]))
                for f in mk["fields"]
            ],
        )
        for mk in out
    ]


def core_composite_matchkeys(profiles: list[ColumnProfile], df: Any = None) -> Any:
    """``decide_composite_matchkeys`` in the core, or :data:`NOT_ROUTED`."""
    fn = _kernel()
    if fn is None:
        return NOT_ROUTED
    try:
        payload = json.dumps(composite_input(profiles, df), allow_nan=False)
    except ValueError:
        return NOT_ROUTED
    CALLS["decide_composite_matchkeys"] += 1
    return to_matchkeys(json.loads(fn(payload)))
