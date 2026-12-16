"""The default EM iteration runs in the kernel; the numpy loop is its fallback.

``_em_iterate`` calls score-core ``em_iterate`` (through ``em_iterate_native``)
whenever the wheel has it. These tests run the same inputs through both and
require them to agree to rounding: numpy sums pairwise and the kernel sums in
row order, so bit-identity is not the contract, numerical equivalence is
(the D2 tolerance in the 2026-12-16 plan).

Inputs cover everything the loop reads: unobserved levels (-1), per-pair
conditioning, columns conditioned out of every pair, negative-evidence
dimensions, row weights and label-anchor clamps.
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from goldenmatch.core import probabilistic as prob

_native = pytest.importorskip("goldenmatch.core._native_loader")
if not hasattr(_native.native_module() or object(), "em_iterate_native"):
    pytest.skip("native kernel without em_iterate_native", allow_module_level=True)

TOL = 1e-9


def _case(seed: int):
    rng = np.random.default_rng(seed)
    n = int(rng.integers(20, 400))
    levels = [int(x) for x in rng.integers(2, 5, size=int(rng.integers(1, 5)))]
    mk = SimpleNamespace(fields=[SimpleNamespace(field=f"f{j}", levels=k)
                                 for j, k in enumerate(levels)])
    n_ne = int(rng.integers(0, 3))
    ne_fields = [SimpleNamespace(field=f"ne{j}") for j in range(n_ne)]
    # Matches agree high, non-matches low, with noise and unobserved cells.
    is_match = rng.random(n) < 0.3
    comp = np.empty((n, len(levels)), dtype=np.int8)
    for j, k in enumerate(levels):
        hi = rng.integers(k - 2, k, size=n)
        lo = rng.integers(0, 2, size=n)
        col = np.where(is_match, hi, lo).clip(0, k - 1)
        col[rng.random(n) < 0.1] = -1
        comp[:, j] = col
    ne = np.where(is_match[:, None], rng.random((n, max(n_ne, 1))) < 0.1,
                  rng.random((n, max(n_ne, 1))) < 0.6).astype(np.int8)
    ne = 1 - ne  # 0 = fired, 1 = not fired
    cond = rng.random((n, len(levels))) < 0.15
    ne_cond = rng.random((n, max(n_ne, 1))) < 0.1
    always = {f"f{j}" for j in range(len(levels)) if rng.random() < 0.2}
    always_ne = {f"ne{j}" for j in range(n_ne) if rng.random() < 0.2}
    u = {}
    for j, k in enumerate(levels):
        raw = rng.random(k) + 0.05
        u[f"f{j}"] = list(raw / raw.sum())
    u_ne = {f"ne{j}": [0.4, 0.6] for j in range(n_ne)}
    w = rng.integers(1, 5, size=n).astype(np.float64) if seed % 2 else np.ones(n)
    clamp_idx = clamp_val = None
    if seed % 3 == 0:
        clamp_idx = rng.choice(n, size=min(5, n), replace=False).astype(np.intp)
        clamp_val = rng.integers(0, 2, size=len(clamp_idx)).astype(np.float64)
    return (mk, comp, ne, cond, ne_cond, w, float(w.sum()), ne_fields, u, u_ne,
            always, always_ne, clamp_idx, clamp_val, 20, 0.001)


def _run(monkeypatch, native: bool, args):
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto" if native else "0")
    return prob._em_iterate(*args)


@pytest.mark.parametrize("seed", range(60))
def test_kernel_and_numpy_loop_agree(monkeypatch, seed):
    args = _case(seed)
    k_m, k_ne, k_p, k_conv, k_it = _run(monkeypatch, True, args)
    p_m, p_ne, p_p, p_conv, p_it = _run(monkeypatch, False, args)
    assert (k_conv, k_it) == (p_conv, p_it)
    assert k_p == pytest.approx(p_p, abs=TOL)
    assert k_m.keys() == p_m.keys() and k_ne.keys() == p_ne.keys()
    for name in p_m:
        assert k_m[name] == pytest.approx(p_m[name], abs=TOL), name
    for name in p_ne:
        assert k_ne[name] == pytest.approx(p_ne[name], abs=TOL), name


def test_default_path_reaches_the_kernel(monkeypatch):
    """With the kernel loaded and no override, _em_iterate must not run the
    numpy loop: the default trainer is the kernel's."""
    monkeypatch.delenv("GOLDENMATCH_NATIVE", raising=False)
    calls = []
    real = prob._em_iterate_native
    monkeypatch.setattr(prob, "_em_iterate_native",
                        lambda *a: calls.append(1) or real(*a))
    prob._em_iterate(*_case(1))
    assert calls == [1]


def test_native_rejects_a_level_out_of_range():
    mod = _native.native_module()
    with pytest.raises(ValueError, match="out of range"):
        mod.em_iterate_native(
            np.array([[3]], dtype=np.int8), np.zeros((1, 1), dtype=bool),
            np.ones(1), 1.0, [2], [False], [False], [[0.5, 0.5]], [], [], 5, 0.001,
        )
