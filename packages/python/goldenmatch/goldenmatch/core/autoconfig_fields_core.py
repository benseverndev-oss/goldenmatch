"""Route the matchkey field decision through ``autoconfig-core``.

Migration M4 of ``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``:
which columns back an exact matchkey, which enter the weighted matchkey, with
what scorer, weight and transforms (refdata hooks, the #491 short-code route,
the #662 noise-aware upgrade, the exact-matchkey guards, the #858 multi-source
demotions, the fuzzy-field budget and the confidence cap) is owned by the Rust
core (``autoconfig-core/src/fields.rs``, ``decide_fields``).

Boundary (design doc section 3): JSON in, JSON out, nothing bulk. The host
measures, the core decides. Three facts need the host, and each crosses as a
``need`` round-trip so it is measured only when a column reaches it, exactly as
the Python loop asked before: refdata pack availability (loading a pack reads a
data file), the group-attribute demotion verdict and the discriminative-power
veto (both read the frame). Env knobs resolve here; the core reads none.

:func:`decide_fields_py` is the pure-Python reference for the same JSON
contract. It runs when the native kernel is off (``GOLDENMATCH_NATIVE=0``, an
older wheel) and emits the golden vectors the Rust and TS surfaces replay
(``scripts/emit_fields_core_vectors.py``).
``tests/test_autoconfig_fields_core_parity.py`` holds the two equal.
"""
from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from goldenmatch.core.autoconfig import ColumnProfile

_SYMBOL = "autoconfig_decide_fields"
_MAX_FUZZY_FIELDS = 5
# A demotion / veto / pack answer may be asked once per column, and each
# answer can only reveal facts further down the same column's checks, so the
# protocol settles in at most four calls. The cap is a guard, not a budget.
_MAX_ROUNDS = 8


def _kernel() -> Any | None:
    from goldenmatch.core._native_loader import native_enabled, native_module

    if not native_enabled("autoconfig", _SYMBOL):
        return None
    return getattr(native_module(), _SYMBOL, None)


def _finite(x: Any) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)


# ── Input ───────────────────────────────────────────────────────────────────

def knobs() -> dict[str, Any]:
    """The env knobs ``build_matchkeys`` reads, resolved here (section 3, rule 3)."""
    from goldenmatch.core.autoconfig import (
        _noise_aware_scorers_enabled,
        _noise_aware_target_scorer,
        _tf_name_weighting_enabled,
    )

    return {
        "noise_aware_scorers": _noise_aware_scorers_enabled(),
        "noise_aware_target": _noise_aware_target_scorer(),
        "tf_name_weighting": _tf_name_weighting_enabled(),
    }


def column_dict(p: ColumnProfile) -> dict[str, Any]:
    return {
        "name": p.name,
        "col_type": p.col_type,
        "confidence": float(p.confidence),
        "null_rate": float(p.null_rate),
        "cardinality_ratio": float(p.cardinality_ratio or 0.0),
        "full_cardinality_ratio": (
            None if p.full_cardinality_ratio is None else float(p.full_cardinality_ratio)
        ),
        "avg_len": float(p.avg_len),
        "sample_values": [str(s) for s in (p.sample_values or []) if s is not None],
    }


def fields_input(profiles: list[ColumnProfile], *, multi_source: bool) -> dict[str, Any]:
    return {
        "columns": [column_dict(p) for p in profiles],
        "multi_source": bool(multi_source),
        "knobs": knobs(),
        "packs": {},
        "demote": {},
        "veto": {},
    }


# ── Pure-Python reference (the same contract as the Rust core) ──────────────

class _Missing(Exception):
    def __init__(self, kind: str, what: str) -> None:
        self.kind = kind
        self.what = what


def _decide_column(inp: dict[str, Any], c: dict[str, Any]) -> tuple[str, Any]:
    from goldenmatch.core.autoconfig import (
        _SCORER_MAP,
        _exact_matchkey_floor_py,
        _is_person_name_column,
        _refdata_refine_matchkey_field,
    )

    ct = c["col_type"]
    name = c["name"]
    if ct in ("numeric", "date", "year"):
        return "skip", None
    if ct == "description":
        return "description", {
            "field": name, "columns": None, "scorer": "token_sort", "weight": 1.5,
            "transforms": ["lowercase", "strip"], "tf": False,
        }
    if ct == "multi_name":
        return "weighted", {
            "field": name, "columns": None, "scorer": "token_sort", "weight": 1.0,
            "transforms": ["lowercase", "strip"], "tf": False,
        }
    info = _SCORER_MAP.get(ct)
    if not info:
        return "skip", None
    scorer, weight, transforms = info

    packs = inp["packs"]

    def _pack(p: str) -> bool:
        if p not in packs:
            raise _Missing("pack", p)
        return bool(packs[p])

    scorer, transforms = _refdata_refine_matchkey_field(
        name, scorer, transforms, ct, pack_available=_pack,
    )
    transforms = list(transforms)

    if scorer in ("token_sort", "ensemble") and _is_short_code_dict(c):
        scorer = "qgram"
    k = inp["knobs"]
    if k["noise_aware_scorers"] and ct in ("address", "string") and scorer == "token_sort":
        scorer = k["noise_aware_target"]
    exact = scorer == "exact"

    def _skip(kind: str, reason: str) -> tuple[str, Any]:
        return "skip", {"column": name, "kind": kind, "reason": reason}

    if exact:
        if name not in inp["demote"]:
            raise _Missing("demote", name)
        if inp["demote"][name]:
            return _skip(
                "group_attribute",
                "group-attribute: the different people sharing its value do not "
                "co-agree on the person name -- a shared group/list/facility "
                "value, not an identity claim",
            )
    if inp["multi_source"] and exact and ct == "phone":
        return _skip("multi_source_phone", "multi-source: phone is a blocking signal, not an identity claim")
    if exact and ct in ("zip", "geo"):
        return _skip("blocking_signal", f"col_type={ct} is a blocking signal, not an identity claim")
    card = c["cardinality_ratio"]
    floor = _exact_matchkey_floor_py(ct)
    if exact and card > 0 and card < floor:
        return _skip(
            "cardinality_floor",
            f"cardinality_ratio={card:.4f} < {floor:.2f} "
            f"(col_type={ct}) -- lacks identifier-level uniqueness",
        )
    full = c.get("full_cardinality_ratio")
    surrogate = (full >= 1.0) if full is not None else (card or 0.0) >= 1.0
    if exact and surrogate:
        measured = (
            f"full-frame cardinality_ratio={full:.4f}" if full is not None
            else f"sampled cardinality_ratio={card:.4f}"
        )
        return _skip(
            "surrogate",
            f"{measured} >= 1.0 -- perfectly-unique surrogate key, no shared identity to match",
        )
    if exact:
        if name not in inp["veto"]:
            raise _Missing("veto", name)
        if inp["veto"][name]:
            return _skip(
                "veto",
                "discriminative-power veto: shared-value records do not co-agree on identity fields",
            )
    if (
        inp["multi_source"] and not exact and ct == "name"
        and 0 < card < 0.5 and not _is_person_name_column(name)
    ):
        return "demoted_weighted", {"column": name, "cardinality_ratio": card}
    if exact:
        return "exact", {"field": name, "transforms": transforms}
    return "weighted", {
        "field": name, "columns": None, "scorer": scorer, "weight": weight,
        "transforms": transforms,
        "tf": scorer == "name_freq_weighted_jw" and bool(k["tf_name_weighting"]),
    }


def _is_short_code_dict(c: dict[str, Any]) -> bool:
    from goldenmatch.core.autoconfig import ColumnProfile, _is_short_code

    return _is_short_code(ColumnProfile(
        name=c["name"], dtype="String", col_type=c["col_type"], confidence=c["confidence"],
        sample_values=list(c["sample_values"]), cardinality_ratio=c["cardinality_ratio"],
        avg_len=c["avg_len"],
    ))


def decide_fields_py(inp: dict[str, Any]) -> dict[str, Any]:
    """Pure-Python ``decide_fields``: the reference the Rust core is held to."""
    from goldenmatch.core.autoconfig import _SCORER_MAP, _is_person_name_column

    need_packs: list[str] = []
    need_demote: list[dict[str, Any]] = []
    need_veto: list[str] = []
    exact: list[dict[str, Any]] = []
    weighted: list[dict[str, Any]] = []
    description: list[str] = []
    skipped: list[dict[str, Any]] = []
    demoted: list[dict[str, Any]] = []
    for c in inp["columns"]:
        try:
            kind, out = _decide_column(inp, c)
        except _Missing as m:
            if m.kind == "pack":
                if m.what not in need_packs:
                    need_packs.append(m.what)
            elif m.kind == "demote":
                if all(d["column"] != m.what for d in need_demote):
                    need_demote.append({
                        "column": m.what, "col_type": c["col_type"],
                        "is_person_name": _is_person_name_column(m.what),
                    })
            elif m.what not in need_veto:
                need_veto.append(m.what)
            continue
        if kind == "exact":
            exact.append(out)
        elif kind == "weighted":
            weighted.append(out)
        elif kind == "description":
            weighted.append(out)
            description.append(c["name"])
        elif kind == "demoted_weighted":
            demoted.append(out)
        elif out is not None:
            skipped.append(out)

    basket = [
        c["name"] for c in inp["columns"]
        if c["col_type"] in ("name", "multi_name") and _is_person_name_column(c["name"])
    ]
    if need_packs or need_demote or need_veto:
        return {
            "kind": "need", "packs": need_packs, "demote": need_demote,
            "veto": need_veto, "person_name_basket": basket,
        }

    exact_eligible = [
        c["name"] for c in inp["columns"]
        if c["col_type"] not in ("numeric", "date", "description")
        and _SCORER_MAP.get(c["col_type"], (None,))[0] == "exact"
    ]
    if description:
        weighted.append({
            "field": None, "columns": description, "scorer": "record_embedding",
            "weight": 1.0, "transforms": [], "tf": False,
        })

    lookup = {c["name"]: c for c in inp["columns"]}
    truncation = None
    if len(weighted) > _MAX_FUZZY_FIELDS:
        def _utility(f: dict[str, Any]) -> float:
            if not f["field"] or f["field"] not in lookup:
                return f["weight"] or 0.0
            p = lookup[f["field"]]
            return p["cardinality_ratio"] * (1 - p["null_rate"]) * min(p["avg_len"] / 20, 1.0)

        before = len(weighted)
        weighted.sort(key=_utility, reverse=True)
        dropped = [f["field"] for f in weighted[_MAX_FUZZY_FIELDS:] if f["field"]]
        weighted = weighted[:_MAX_FUZZY_FIELDS]
        truncation = {"before": before, "kept": _MAX_FUZZY_FIELDS, "dropped": dropped}

    for f in weighted:
        if f["field"] is None:
            continue
        prof = lookup.get(f["field"])
        if prof is not None and prof["confidence"] < 0.5 and (f["weight"] or 0) > 0.3:
            f["weight"] = 0.3

    return {
        "kind": "decided",
        "exact": exact,
        "weighted": weighted,
        "skipped_exact": skipped,
        "demoted_weighted": demoted,
        "exact_eligible": exact_eligible,
        "truncation": truncation,
        "person_name_basket": basket,
    }


# ── Router ──────────────────────────────────────────────────────────────────

def decide_fields(inp: dict[str, Any]) -> dict[str, Any]:
    """One ``decide_fields`` call: the core when the wheel has it, else the
    pure-Python reference. A value that cannot cross as JSON (NaN / inf in a
    profile) takes the reference."""
    kernel = _kernel()
    if kernel is not None:
        try:
            payload = json.dumps(inp, allow_nan=False)
        except ValueError:
            payload = None
        if payload is not None:
            return json.loads(kernel(payload))
    return decide_fields_py(inp)


def resolve_fields(
    profiles: list[ColumnProfile],
    df: Any,
    *,
    multi_source: bool,
) -> dict[str, Any]:
    """Run ``decide_fields`` to a decision, answering each ``need`` with the
    host measurement the Python loop used to make inline."""
    import goldenmatch.core.autoconfig as _ac
    from goldenmatch.core.autoconfig_discriminative import (
        should_demote_attribute_field,
        should_veto_exact,
    )

    # autoconfig.py swaps in a pass-through stub when the refdata package
    # cannot import; then every refinement is off, so every pack answers no.
    _pack_check: Any = None
    if getattr(_ac._refdata_refine_matchkey_field, "__module__", "") == (
        "goldenmatch.refdata.autoconfig_hooks"
    ):
        from goldenmatch.refdata.autoconfig_hooks import _pack_check

    inp = fields_input(profiles, multi_source=multi_source)
    for _ in range(_MAX_ROUNDS):
        out = decide_fields(inp)
        if out["kind"] == "decided":
            return out
        basket = [(c, True) for c in out["person_name_basket"]]
        for p in out["packs"]:
            inp["packs"][p] = bool(_pack_check is not None and _pack_check(p))
        for d in out["demote"]:
            inp["demote"][d["column"]] = bool(should_demote_attribute_field(
                df, d["column"], d["col_type"], basket,
                is_person_name=d["is_person_name"],
            ))
        for col in out["veto"]:
            inp["veto"][col] = bool(should_veto_exact(df, col, profiles))
    raise RuntimeError("autoconfig decide_fields did not settle")
