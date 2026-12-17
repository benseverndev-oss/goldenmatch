"""Scorecard diff + gate verdict.

Verdict rules (from the spec):
- anchor: any host-INDEPENDENT pinned signal that changed from baseline = FAIL;
  an error on an anchor = FAIL (anchors must always run). Host-COUPLED routing
  signals (planner_rung) drift with native availability / box RAM+cores, not
  with the auto-config decision kernel, so they are informational (WARN, never
  fail) -- otherwise a CI runner with no native wheel flaps against a dev box
  baseline blessed with native on.
  An anchor that pins an F1 floor is gated on F1 too: below (floor - tolerance)
  = FAIL; if the run produced no F1 at all, a crash (top-level "error") = FAIL
  (anchors must run cleanly) while an intentional fast-only skip = WARN (visible,
  never silent, but doesn't fail a config-only run -- the CI gate runs full).
- real: F1 below (baseline_f1 - tolerance) = FAIL; signal drift is informational
  (WARN, never fails); an error on a real dataset = NEUTRAL.
- a dataset present in baseline but skipped/absent in current = NEUTRAL.
The overall verdict is FAIL if any row is FAIL, else PASS.
"""
from __future__ import annotations

from typing import Any

_STATUS_FAIL = "FAIL"
_STATUS_OK = "OK"
_STATUS_WARN = "WARN"
_STATUS_NEUTRAL = "NEUTRAL"

# Flattened anchor-signal fields under these prefixes are host-coupled (native
# availability, box RAM/cores) rather than pure auto-config decisions. They are
# recorded as drift but never fail the gate.
_INFORMATIONAL_PREFIXES = ("planner_rung",)


def _is_informational(field: str) -> bool:
    return any(field == p or field.startswith(p + ".") for p in _INFORMATIONAL_PREFIXES)


def _flatten(obj: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten a nested signals dict to {dotted.path: leaf_value}."""
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    else:
        out[prefix] = obj
    return out


def _row(dataset: str, field: str, before: Any, after: Any, status: str) -> dict[str, Any]:
    return {"dataset": dataset, "field": field, "before": before, "after": after,
            "status": status}


def _floor_real_block(
    rows: list[dict], name: str, label: str, c: dict, b: dict | None, tolerance: float,
) -> None:
    """Floor one real-dataset F1 strategy block (`label` = 'f1' or 'f1_probabilistic'):
    FAIL if current < baseline - tolerance, OK otherwise. Absent current = skip (the
    real branch has no WARN; an error leaves the block absent)."""
    cur = c.get(label, {}).get("f1")
    base = b.get(label, {}).get("f1") if b else None
    if cur is not None and base is not None:
        status = _STATUS_FAIL if cur < base - tolerance else _STATUS_OK
        rows.append(_row(name, label, base, cur, status))
    elif cur is not None:
        rows.append(_row(name, label, None, cur, _STATUS_OK))


def diff_scorecards(
    current: dict, baseline: dict, *, tolerance: float = 0.01,
) -> tuple[list[dict], str]:
    """Compare current vs baseline -> (delta rows, overall verdict)."""
    rows: list[dict] = []
    cur = current.get("datasets", {})
    base = baseline.get("datasets", {})

    for name, c in cur.items():
        b = base.get(name)
        kind = c.get("kind", b.get("kind") if b else "real")

        if kind == "anchor":
            # An error on an anchor is a hard FAIL (anchors must always run).
            if "error" in c.get("signals", {}):
                rows.append(_row(name, "signals", None, c["signals"]["error"], _STATUS_FAIL))
                continue
            # Host-independent pinned signals that changed from baseline = FAIL;
            # host-coupled routing (planner_rung) = WARN (informational drift).
            cur_sig = _flatten(c.get("signals", {}))
            base_sig = _flatten(b.get("signals", {})) if b else {}
            for field in sorted(set(cur_sig) | set(base_sig)):
                before, after = base_sig.get(field), cur_sig.get(field)
                if before != after:
                    status = _STATUS_WARN if _is_informational(field) else _STATUS_FAIL
                    rows.append(_row(name, field, before, after, status))
            # An anchor that also carries an F1 floor (e.g. the person-match
            # anchor) is gated on F1 too, floor+tolerance like a real dataset.
            # The floor must never be silently dropped: if the baseline pins an
            # F1 but the current run produced none, distinguish a crash (the F1
            # tier was attempted and raised -> top-level "error" -> FAIL, anchors
            # must run cleanly) from an intentional fast-only skip (no f1, no
            # error -> WARN so it's visible, but doesn't fail a config-only run;
            # the CI gate runs the full tier, so the floor is enforced there).
            # NOTE: anchors floor only the `f1` (default) block. An anchor's
            # `f1_probabilistic` is recorded in the baseline (provenance / the
            # det-vs-prob evidence) but intentionally NOT floored — the anchor's job
            # is to prove default > FS, and the default side is what's gated.
            cur_f1 = c.get("f1", {}).get("f1")
            base_f1 = b.get("f1", {}).get("f1") if b else None
            if base_f1 is not None and cur_f1 is None:
                if "error" in c:
                    rows.append(_row(name, "f1", base_f1, c["error"], _STATUS_FAIL))
                else:
                    rows.append(_row(name, "f1", base_f1, "not measured", _STATUS_WARN))
            elif cur_f1 is not None and base_f1 is not None:
                status = _STATUS_FAIL if cur_f1 < base_f1 - tolerance else _STATUS_OK
                rows.append(_row(name, "f1", base_f1, cur_f1, status))
        else:  # real
            if "error" in c:
                rows.append(_row(name, "f1", None, c["error"], _STATUS_NEUTRAL))
                continue
            # Floor both strategy blocks: `f1` (default, what ships) and
            # `f1_probabilistic` (forced Fellegi-Sunter). A drop in EITHER beyond
            # tolerance is a regression. Absent current = skip (no WARN in the real
            # branch); an `error_probabilistic` leaves the block absent -> skipped.
            _floor_real_block(rows, name, "f1", c, b, tolerance)
            _floor_real_block(rows, name, "f1_probabilistic", c, b, tolerance)

    # Datasets in baseline but absent from current -> neutral (skipped).
    for name in base:
        if name not in cur:
            rows.append(_row(name, "*", "present", "absent", _STATUS_NEUTRAL))

    verdict = "FAIL" if any(r["status"] == _STATUS_FAIL for r in rows) else "PASS"
    return rows, verdict


def render_table(rows: list[dict]) -> str:
    """Aligned delta table. ✗ = FAIL, ⚠ = WARN, · = OK, ~ = NEUTRAL."""
    mark = {_STATUS_FAIL: "✗", _STATUS_WARN: "⚠", _STATUS_OK: "·", _STATUS_NEUTRAL: "~"}
    lines = []
    for r in rows:
        lines.append(
            f"{r['dataset']:<22} {r['field']:<18} {r['before']} → {r['after']}  "
            f"{mark.get(r['status'], '?')} ({r['status']})"
        )
    return "\n".join(lines) if lines else "(no differences)"


_STRATEGIES = (("f1", "default"), ("f1_probabilistic", "probabilistic"))


def _fmt(x: Any) -> str:
    return f"{x:.4f}" if isinstance(x, (int, float)) else "-"


def render_quality_markdown(base: dict, head: dict) -> str:
    """Markdown F1 / precision / recall table, base vs head, per dataset and
    strategy (default = zero-config ``dedupe_df``, probabilistic = forced FS).
    A dataset that errored or was skipped on one side shows ``-`` there."""
    b_ds = base.get("datasets", {})
    h_ds = head.get("datasets", {})
    lines = [
        "| dataset | strategy | base F1 | head F1 | delta F1 | base P | head P | base R | head R |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for name in sorted(set(b_ds) | set(h_ds)):
        for key, label in _STRATEGIES:
            b = (b_ds.get(name) or {}).get(key) or {}
            h = (h_ds.get(name) or {}).get(key) or {}
            if not b and not h:
                continue
            bf, hf = b.get("f1"), h.get("f1")
            delta = f"{hf - bf:+.4f}" if bf is not None and hf is not None else "-"
            lines.append(
                f"| {name} | {label} | {_fmt(bf)} | {_fmt(hf)} | {delta} | "
                f"{_fmt(b.get('precision'))} | {_fmt(h.get('precision'))} | "
                f"{_fmt(b.get('recall'))} | {_fmt(h.get('recall'))} |"
            )
    return "\n".join(lines)


def read_ts_tsv(path: str) -> dict[str, dict[str, float | str]]:
    """Read the TS evaluate TSV the dispatch workflow writes: one line per dataset,
    ``name<TAB>precision<TAB>recall<TAB>f1<TAB>wall_s``, or ``name<TAB>error<TAB>msg``.
    A missing or empty path reads as no rows."""
    from pathlib import Path

    rows: dict[str, dict[str, float | str]] = {}
    if not path or not Path(path).exists():
        return rows
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[1] == "error":
            rows[parts[0]] = {"error": parts[2]}
        elif len(parts) == 5:
            p, r, f, w = (float(x) for x in parts[1:])
            rows[parts[0]] = {"precision": p, "recall": r, "f1": f, "wall_s": w}
    return rows


def render_ts_markdown(base: dict, head: dict) -> str:
    """Markdown table of TS zero-config F1 / P / R / wall, base vs head."""
    lines = [
        "| dataset | base F1 | head F1 | delta F1 | base P | head P | base R | head R | base wall s | head wall s |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name in sorted(set(base) | set(head)):
        b, h = base.get(name, {}), head.get(name, {})
        bf, hf = b.get("f1"), h.get("f1")
        delta = (f"{hf - bf:+.4f}" if isinstance(bf, float) and isinstance(hf, float)
                 else "-")
        lines.append(
            f"| {name} | {_fmt(bf) if 'error' not in b else 'error'} | "
            f"{_fmt(hf) if 'error' not in h else 'error'} | {delta} | "
            f"{_fmt(b.get('precision'))} | {_fmt(h.get('precision'))} | "
            f"{_fmt(b.get('recall'))} | {_fmt(h.get('recall'))} | "
            f"{_fmt(b.get('wall_s'))} | {_fmt(h.get('wall_s'))} |"
        )
    return "\n".join(lines)
