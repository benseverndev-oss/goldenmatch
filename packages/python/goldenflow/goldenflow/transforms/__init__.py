from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from goldenflow._polars_lazy import pl

# Global transform registry
_REGISTRY: dict[str, TransformInfo] = {}


@dataclass
class TransformInfo:
    name: str
    func: Callable[..., pl.Expr | pl.Series | pl.DataFrame]
    input_types: list[str]
    auto_apply: bool
    priority: int
    mode: Literal["expr", "series", "dataframe"]
    # Phase 4d: the pure per-element reference `str|None -> value`. When present, the
    # columnar in-memory engine can apply this transform over a plain list WITHOUT
    # Polars (a scalar op composes into a Polars-free chain), so a config that mixes
    # owned Rust kernels with scalar-only transforms still runs Polars-free. It is the
    # SAME function the Polars `series`-mode path calls via `map_elements`, so a
    # scalar-applied column is byte-identical to the Polars engine. `None` = no
    # Polars-free path yet (the transform stays on the Polars engine).
    scalar: Callable[[str | None], object] | None = None
    # Phase 4d dtype-egress: the value dtype the ``scalar`` returns, so the columnar
    # engine can (a) egress a correctly-typed column (str/int/bool/float) and (b)
    # format manifest samples + affected counts like Polars' ``cast(Utf8)`` (a bool
    # renders "true"/"false", an int str(int)). Only ``str`` fit the pre-egress
    # mechanism; ``int``/``bool``/``float`` need this tag.
    scalar_dtype: Literal["str", "int", "bool", "float"] = "str"
    # Phase 4d parameterized shape: a factory `params -> fn(val)` for transforms whose
    # per-element reference depends on the op's params (e.g. `date_shift:7`,
    # `age_from_dob:2024-01-01`). The columnar engine builds the scalar from the spec's
    # params; ``scalar`` (no params) and ``scalar_factory`` are mutually exclusive.
    scalar_factory: Callable[[list[str]], Callable[[str | None], object]] | None = None
    # Column-boundary kernel for the Polars-free columnar engine: `(values, params)
    # -> values`, or `None` to decline (no native kernel, or a value it can't take),
    # in which case the engine runs ``scalar`` / ``scalar_factory`` per element. Lets
    # a scalar-shaped transform hand the WHOLE list to its Rust owner in one call
    # (the date family's parse). Must be byte-identical to the per-element scalar.
    batch: Callable[[list, list[str]], list | None] | None = None


def register_transform(
    *,
    name: str,
    input_types: list[str],
    auto_apply: bool = False,
    priority: int = 50,
    mode: Literal["expr", "series", "dataframe"] = "series",
    scalar: Callable[[str | None], object] | None = None,
    scalar_dtype: Literal["str", "int", "bool", "float"] = "str",
    scalar_factory: Callable[[list[str]], Callable[[str | None], object]] | None = None,
    batch: Callable[[list, list[str]], list | None] | None = None,
) -> Callable:
    """Decorator to register a transform function."""

    def decorator(func: Callable) -> Callable:
        _REGISTRY[name] = TransformInfo(
            name=name,
            func=func,
            input_types=input_types,
            auto_apply=auto_apply,
            priority=priority,
            mode=mode,
            scalar=scalar,
            scalar_dtype=scalar_dtype,
            scalar_factory=scalar_factory,
            batch=batch,
        )
        return func

    return decorator


def get_transform(name: str) -> TransformInfo | None:
    """Look up a transform by name."""
    return _REGISTRY.get(name)


def list_transforms() -> list[TransformInfo]:
    """Return all registered transforms, sorted by priority descending."""
    return sorted(_REGISTRY.values(), key=lambda t: t.priority, reverse=True)


def parse_transform_name(raw: str) -> tuple[str, list[str]]:
    """Parse 'name:param1:param2' into (name, [param1, param2])."""
    parts = raw.split(":")
    return parts[0], parts[1:]


def registry() -> dict[str, TransformInfo]:
    """Return the raw registry dict (for testing/inspection)."""
    return _REGISTRY
