"""Route the planner through ``goldenpipe-core``, the reference kernel.

The resolver, the decision router, the three built-in decisions and the
auto-config planner each call here first. When the native binding is present
(``goldenpipe._native`` or the ``goldenpipe-native`` wheel) and carries the
symbol, the kernel makes the decision and the caller maps its answer back onto
its own Python objects; otherwise the pure-Python planner beside each caller
runs, and the parity gate in ``tests/core/`` holds the two to the same answers.

``call`` returns ``UNAVAILABLE`` to mean "use the Python path": no binding, an old
wheel without the symbol, ``GOLDENPIPE_NATIVE=0``, or an input that cannot
cross as JSON (a stage config holding a non-JSON value). JSON is the right
boundary here: a plan is a handful of stages, so the crossing costs
microseconds once per run.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from contextvars import ContextVar, Token
from typing import Any

from goldenpipe.core._native_loader import native_enabled, native_module

UNAVAILABLE: Any = object()
"""``call``'s answer when Python should run (``None`` is a real kernel answer)."""

_PURE: ContextVar[bool] = ContextVar("goldenpipe_planner_pure", default=False)


class pure_python:  # noqa: N801 - used like a function: `with pure_python():`
    """Run the enclosed planner calls on the Python path, kernel or not.

    The JSON face (``_planner_json``) runs under this, so the parity gate's Leg A
    compares the Python planner with the core vectors instead of the kernel with
    itself. Usable as a context manager or a decorator.
    """

    def __enter__(self) -> None:
        self._token: Token[bool] = _PURE.set(True)

    def __exit__(self, *exc: object) -> None:
        _PURE.reset(self._token)

    def __call__(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        import functools

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with pure_python():
                return fn(*args, **kwargs)

        return wrapper


def kernel(symbol: str) -> Callable[[str], str] | None:
    """The native ``*_json`` function, or ``None`` when Python should run."""
    if _PURE.get() or not native_enabled("planner"):
        return None
    return getattr(native_module(), symbol, None)


def call(symbol: str, payload: Any) -> Any:
    """Call ``symbol`` with ``payload`` as JSON and parse the answer.

    ``UNAVAILABLE`` when the kernel is unavailable or the payload is not JSON-safe.
    """
    fn = kernel(symbol)
    if fn is None:
        return UNAVAILABLE
    try:
        arg = json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError):
        return UNAVAILABLE
    return json.loads(fn(arg))
