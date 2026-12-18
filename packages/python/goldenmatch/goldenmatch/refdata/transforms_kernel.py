"""Routing for the refdata matchkey transforms owned by ``transforms-core``.

``legal_form_strip`` and ``address_normalize`` have ONE semantic owner, the
Rust ``goldenmatch-transforms-core`` crate (``src/refdata.rs``, decision AC-4 of
``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``).
The native wheel exposes it as ``refdata_transform`` (one value) and
``refdata_transform_batch`` (a column); TS reaches the same code through
score-wasm. The pure-Python functions in :mod:`goldenmatch.refdata.business` and
:mod:`goldenmatch.refdata.addresses` stay as the fallback for a wheel that
predates the symbols or ``GOLDENMATCH_NATIVE=0``, held to the kernel by the
golden vectors ``scripts/emit_refdata_transforms.py`` writes.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence

COMPONENT = "refdata_transforms"
SCALAR_SYMBOL = "refdata_transform"
BATCH_SYMBOL = "refdata_transform_batch"

#: The transforms this module routes. Each one maps a non-null string to a
#: non-null string, so a chain may apply them column-wise ahead of the rest.
REFDATA_TRANSFORMS = frozenset({"legal_form_strip", "address_normalize"})


def _kernel(symbol: str) -> Callable[..., object] | None:
    from goldenmatch.core._native_loader import native_enabled, native_module

    if not native_enabled(COMPONENT, symbol):
        return None
    return getattr(native_module(), symbol, None)


def kernel_scalar() -> Callable[[str, str], str] | None:
    """``refdata_transform(value, name)`` when the kernel should run, else None."""
    return _kernel(SCALAR_SYMBOL)  # type: ignore[return-value]


def _fallback(name: str) -> Callable[[str | None], str | None]:
    if name == "legal_form_strip":
        from goldenmatch.refdata.business import strip_legal_form_fallback

        return strip_legal_form_fallback
    if name == "address_normalize":
        from goldenmatch.refdata.addresses import normalize_address_fallback

        return normalize_address_fallback
    raise ValueError(f"not a refdata transform: {name!r}")


def apply_batch(name: str, values: Sequence[str | None]) -> list[str | None]:
    """Apply one refdata transform to a column (nulls stay null).

    One kernel call for the whole column when the kernel runs; the per-value
    pure fallback otherwise. Output is identical either way."""
    batch = _kernel(BATCH_SYMBOL)
    if batch is not None:
        return list(batch(list(values), name))  # type: ignore[call-overload]
    fn = _fallback(name)
    return [None if v is None else fn(v) for v in values]
