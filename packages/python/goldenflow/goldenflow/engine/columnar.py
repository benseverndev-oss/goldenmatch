"""Columnar (Polars-free) transform execution — Phase 1 of the Polars eviction
(docs/design/2026-07-07-polars-eviction-plan.md).

Applies a config's OWNED string transforms to plain Python-list columns via the
native arrow-free fused chain (``apply_chain_str_list``) with **zero Polars, zero
pyarrow, zero Arrow** — the proof that the owned transform path runs on the
native/Arrow substrate alone. Non-owned / non-string / multi-column transforms are
not handled here yet (Phase 3); a config that needs them declines to the Polars
engine, so behavior is never wrong — only the fully-owned-string path is
Polars-free today.

Enabled with ``GOLDENFLOW_ENGINE=columnar``. Byte-identical to the Polars engine
for the configs it accepts (gated by ``tests/engine/test_columnar_engine.py``).

TWO substrates, byte-identical, best-available:
- **Phase 1c — native Arrow `Column` (preferred).** Columns are held as Rust-owned
  Arrow buffers ingested from Polars over the C-Data / PyCapsule interface
  (``__arrow_c_stream__``) — **pyarrow-free, zero-copy** — and the owned fused chain
  runs on them directly (no per-element Python round-trip). This is the "lighter AND
  faster" substrate: the ~35 MB polars + ~40 MB pyarrow drop off the execution path.
- **Phase 1 — Python list (fallback).** Where the native `Column` isn't available,
  the list path (``apply_chain_str_list``) still runs Polars-free but marshals
  ``Polars→list→Rust→list→Polars`` (~3.3× slower — the correctness floor).

Enabled with ``GOLDENFLOW_ENGINE=columnar``. Byte-identical to the Polars engine for
the configs it accepts (gated by ``tests/engine/test_columnar_engine.py``).
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass

from goldenflow.core._native_loader import native_can, native_module
from goldenflow.engine.manifest import Manifest, TransformRecord
from goldenflow.transforms import get_transform, parse_transform_name
from goldenflow.transforms._chain import (
    FUSABLE_KERNELS,
    FUSABLE_NULLABLE_KERNELS,
    FUSABLE_PARAM_KERNELS,
)

Column = list  # a column is a plain Python list (str | None)


@dataclass
class ColumnarResult:
    """A **Polars-free** transform result (Phase 4c): the transformed data as a
    ``dict[str, list]`` plus the audit :class:`Manifest`. The public
    :func:`goldenflow.transform` returns this so a caller can run a covered config
    with Polars uninstalled. ``to_polars()`` is an opt-in bridge for callers that
    still want a ``pl.DataFrame`` (imports Polars on use)."""

    columns: dict[str, list]
    manifest: Manifest

    def to_polars(self):
        """Bridge to a ``pl.DataFrame`` (imports Polars — opt-in)."""
        from goldenflow._polars_lazy import pl

        return pl.DataFrame(self.columns)

    def to_arrow(self):
        """Bridge to a ``pyarrow.Table`` (imports pyarrow — opt-in).

        The mirror of :meth:`to_polars`, completing the round trip opened by
        `transform(pa.Table)` (#2447): an arrow caller can now hand data in and get
        it back in the same shape rather than unpacking a dict by hand.

        Deferred import, like `to_polars`: pyarrow is an optional extra
        (``goldenflow[parquet]``) and the Polars-free dict path must never require
        it. Calling this method is the opt-in.
        """
        import pyarrow as pa

        return pa.table(self.columns)


def columnar_engine_selected() -> bool:
    """True when ``GOLDENFLOW_ENGINE=columnar`` opts into the Polars-free path."""
    return os.environ.get("GOLDENFLOW_ENGINE", "").lower() == "columnar"


# The owned string kernels the columnar path can run natively (no-arg + param).
_OWNED_STRING = FUSABLE_KERNELS | FUSABLE_PARAM_KERNELS
# Owned Option-returning kernels (URL/company/email) — the nullable chain (Phase 3
# wave 2). Accepted only when the native build auto-routes them (``chain_supports_
# nullable``, native-flow 0.20+); a run may mix these with the total kernels.
_OWNED_NULLABLE = FUSABLE_NULLABLE_KERNELS


def _split_ops_spec(method: str) -> list:
    """One `config.splits` entry as the ``string* splitter`` op chain that both
    the native probe and the native kernel take. No leading string ops: those
    come from ``config.transforms``, which has already run by the time splits
    apply."""
    return [(method, [])]


def _apply_splits(frame, config):
    """Apply ``config.splits`` -- natively on BOTH backends.

    The polars side dispatches through the transform registry exactly as
    engine/transformer.py does, and those registered functions already route to
    the native kernel. The columnar side reaches the same kernel directly:
    ``nm.Column.from_pylist(...).apply_split(ops)`` runs the whole shape in Rust.
    No pyarrow is involved -- ``from_pylist``/``to_pylist`` marshal plain Python
    lists -- so this costs the columnar path none of its pyarrow-free property.

    The first version of this function mapped every value through the pure-Python
    ``_split_name_py`` reference instead. That was wrong on two counts:
    ``goldenflow-native`` is a BASE dependency, so the kernel is always present,
    and the Rust side already owned this shape end to end. It is the same kernel
    `_spec_ready` reaches when a splitter appears as a terminal op.

    Output names are FIXED by the kernel (``first_name``/``last_name``;
    ``street``/``city``/``state``/``zip``). That matches the polars path, which
    does not consult ``SplitSpec.target`` either.

    Two deliberate omissions, both for parity with the polars engine:

    * the SOURCE column is left untouched. ``apply_split`` also returns it (post
      string-ops), but writing it back would push the ``cast(Utf8)`` form of a
      non-string column into the output, where polars leaves the original.
    * NO manifest record is added. ``apply_split`` returns per-op records, but
      engine/transformer.py records nothing for a ``config.splits`` entry, and
      manifest parity is part of the contract. Records ARE kept on the terminal-op
      path, which is a different config shape and IS audited.
    """
    splits = config.splits or []
    if not splits:
        return frame

    from goldenflow.engine.frame import ColumnarFrame

    nm = native_module()
    for split in splits:
        if split.source not in frame.columns:
            continue
        if isinstance(frame, ColumnarFrame):
            col = nm.Column.from_pylist(_text_form(frame.column(split.source), nm))
            _src, new_cols, _records = col.apply_split(_split_ops_spec(split.method))
            for name, out_col in new_cols:
                frame = frame.with_column(name, out_col.to_pylist())
        else:
            info = get_transform(split.method)
            if info and info.mode == "dataframe":
                frame = frame.replace_native(info.func(frame.native, split.source))
    return frame


def _frame_level_blocked(config) -> bool:
    """Nothing frame-level forces the Polars engine any more.

    renames / drop / filters / dedup run on ``ColumnarFrame`` via
    ``_apply_frame_ops``; splits run on the native kernel via ``_apply_splits``.
    None of these were operations the columnar engine could not express -- they
    were unimplemented ones, and the fallback meant a config carrying a single
    rename dragged the whole transform onto polars, which on a default install
    (polars is an OPTIONAL extra) meant a bare ImportError.

    Split coverage is decided by ``columnar_split_ready``, the Rust probe whose
    own docstring calls itself "the single source of truth" for this question --
    and which `_spec_ready` already consults for a splitter appearing as a
    terminal op. This function briefly carried a Python-side table of supported
    methods instead; that is a second source of truth, and it can only ever drift
    from the kernel that does the work.

    ``native_can(nm, "split")`` guards an OLD wheel that predates ``apply_split``.
    On that skew we DECLINE, which routes to polars and raises an actionable
    ImportError on a polars-free install. We do not fall back to a Python split:
    a silently slower path is the failure mode this whole change exists to remove.
    """
    splits = config.splits or []
    if not splits:
        return False
    nm = native_module()
    if not native_can(nm, "split"):
        return True
    return not all(
        nm.columnar_split_ready(_split_ops_spec(s.method)) for s in splits
    )



def _frame_level_blocked_whole_file(config) -> bool:
    """The STRICTER rule, for the whole-file Rust CSV route.

    That path runs read -> transform -> write entirely in Rust, so there is no
    Python step in which to apply frame ops. `_frame_level_blocked` was loosened
    to only block `splits` because the in-memory paths now apply the rest via
    `_apply_frame_ops`; reusing it here would have let a config carrying a
    rename take the Rust route and SILENTLY DROP the rename -- no error, just
    output missing the operation. Keep every frame-level op blocking here until
    the Rust path can express them.
    """
    return bool(
        config.splits or config.renames or config.drop or config.filters or config.dedup
    )


def _apply_frame_ops(frame, config, manifest=None):
    """renames / drop / filters / dedup on ANY :class:`Frame` backend.

    Backend-generic on purpose. `_frame_level_blocked` used to decline these
    configs, so every code path was protected by that one guard; removing it
    means every path that can now receive such a config has to apply them. The
    `transform_df` boundary is one such path, and wiring only the dict-based
    entry point silently DROPPED the rename there -- caught by
    test_columnar_declines_unsupported_config, which had asserted the renamed
    column exists.

    Applied in the SAME ORDER as engine/transformer.py -- splits, renames,
    drop, filters, dedup -- because they do not commute: a rename before a drop
    names a different column than a drop before a rename, and a split creates
    columns a later rename may target.
    """
    frame = _apply_splits(frame, config)

    for old_name, new_name in (config.renames or {}).items():
        if old_name in frame.columns:
            frame = frame.rename({old_name: new_name})

    drop_cols = [c for c in (config.drop or []) if c in frame.columns]
    if drop_cols:
        frame = frame.drop(drop_cols)

    for filt in (config.filters or []):
        if filt.column not in frame.columns:
            continue
        cond = filt.condition
        if cond == "not_null":
            frame = frame.filter_not_null(filt.column)
        elif cond.startswith("after:"):
            frame = frame.filter_cmp(filt.column, ">", cond.split(":", 1)[1])
        elif cond.startswith("before:"):
            frame = frame.filter_cmp(filt.column, "<", cond.split(":", 1)[1])
        # An unrecognised condition is a NO-OP -- _apply_filter ends in a bare
        # `return frame`, so keeping every row is the existing contract.

    dedup = getattr(config, "dedup", None)
    if dedup:
        dedup_cols = [c for c in dedup.columns if c in frame.columns]
        if dedup_cols:
            before = frame.height
            frame = frame.unique(subset=dedup_cols, keep=dedup.keep)
            after = frame.height
            if before != after and manifest is not None:
                from goldenflow.engine.manifest import TransformRecord

                manifest.add_record(TransformRecord(
                    column=",".join(dedup_cols),
                    transform="dedup",
                    affected_rows=before - after,
                    total_rows=before,
                ))

    return frame


def _accepted_string(nm) -> frozenset[str]:
    """The owned string kernels this native build accepts: total + parameterized,
    plus the nullable URL/company/email family when it auto-routes them (0.20+)."""
    if native_can(nm, "nullable_chain"):
        return _OWNED_STRING | _OWNED_NULLABLE
    return _OWNED_STRING


def _spec_string_ready(spec, accepted: frozenset[str]) -> bool:
    for op_raw in spec.ops:
        name, _params = parse_transform_name(op_raw)
        if name not in accepted or get_transform(name) is None:
            return False
    return True


def _spec_scalar_ready(spec, accepted: frozenset[str]) -> bool:
    """Phase 4d: a spec is *scalar-chain* runnable (in-memory only) iff every op is an
    owned string kernel OR a transform with a registered pure-Python ``scalar``, AND at
    least one op is scalar-only (else it's a pure owned-string run, handled by the
    faster fused path). Applied op-by-op over a list -> Polars-free."""
    has_scalar_op = False
    for op_raw in spec.ops:
        name, _params = parse_transform_name(op_raw)
        info = get_transform(name)
        if info is None:
            return False
        if name in accepted:
            continue
        if info.scalar is not None or info.scalar_factory is not None:
            has_scalar_op = True
            continue
        return False
    return has_scalar_op


def _apply_scalar_op(info, params, values: list) -> list:
    """Apply a scalar-shaped transform over a whole list: its column-boundary
    ``batch`` kernel when it has one and accepts the input (one native call), else
    the per-element ``scalar`` / ``scalar_factory`` reference."""
    if info.batch is not None:
        out = info.batch(values, list(params))
        if out is not None:
            return out
    fn = _scalar_fn(info, params)
    return [fn(v) for v in values]


def _scalar_fn(info, params):
    """The per-element scalar for a transform: a parameterized ``scalar_factory``
    bound to ``params`` (Phase 4d), else the plain ``scalar``."""
    if info.scalar_factory is not None:
        return info.scalar_factory(list(params))
    return info.scalar


# Zero-gap: transforms that are neither per-element scalars, numeric parsers, nor
# splits — a multi-INPUT merge (``merge_name``: two columns -> one), a flag-only op
# (``initial_expand``: value identity + flagged rows into the manifest errors), and a
# whole-column data-dependent op (``category_auto_correct``: frequency + fuzzy map over
# the whole column). They run Polars-free over plain lists, byte-identical to the Polars
# engine. In-memory only (like the scalar chain) — the Rust CSV path never sees them.
_SPECIAL_OPS = frozenset({"merge_name", "initial_expand", "category_auto_correct"})


def _spec_special_ready(spec) -> str | None:
    """A single-op spec whose op is a special in-memory columnar transform. Returns the
    op name, else ``None``. Single-op only — these don't compose into a chain."""
    if len(spec.ops) != 1:
        return None
    name, _ = parse_transform_name(spec.ops[0])
    return name if name in _SPECIAL_OPS else None


def _apply_special(name: str, params, cols: dict, column: str):
    """Pure-Python (Polars-free) application of a special transform over ``cols`` (a
    ``dict[str, list]`` of the current columns). Returns ``(new_source, extra_columns,
    flagged_rows)``: ``new_source`` replaces the SOURCE column (``None`` = unchanged),
    ``extra_columns`` are appended, ``flagged_rows`` become manifest errors. The caller
    derives affected-count + samples from source before/after (``None`` -> before==after,
    affected 0), matching the engine."""
    src = cols[column]
    if name == "merge_name":
        from goldenflow.transforms.names import _merge_name_py

        # merge_name reads first (``column``) + ``last_name`` -> appends ``full_name``;
        # if there is no last_name column the engine returns the frame unchanged.
        last = cols.get("last_name")
        extra = (
            {"full_name": [_merge_name_py(f, l) for f, l in zip(src, last)]}
            if last is not None
            else {}
        )
        return None, extra, []
    if name == "initial_expand":
        from goldenflow.transforms.names import _has_initial_py

        flagged = [i for i, v in enumerate(src) if _has_initial_py(v)]
        return None, {}, flagged
    if name == "category_auto_correct":
        from goldenflow.transforms.auto_correct import category_auto_correct_columnar

        ft = float(params[0]) if params else 0.05
        mt = float(params[1]) if len(params) > 1 else 85.0
        return category_auto_correct_columnar(src, ft, mt), {}, []
    raise ValueError(f"not a special columnar op: {name}")


def _spec_ready(
    nm, spec, accepted: frozenset[str], numeric_ok: bool, split_ok: bool, scalar_ok: bool = False
) -> bool:
    """A spec is columnar-ready if it's an owned-string run, or — with native support
    — a valid NUMERIC (``string* parser f64*``) or SPLIT (``string* splitter``) shape
    (validated by the native probes, the single source of truth). ``scalar_ok`` (the
    in-memory path only — the Rust CSV path can't call a Python scalar) also accepts a
    scalar-chain spec (Phase 4d)."""
    if _spec_string_ready(spec, accepted):
        return True
    if scalar_ok and _spec_scalar_ready(spec, accepted):
        return True
    if scalar_ok and _spec_special_ready(spec):
        return True
    ops_spec = [(n, list(p)) for n, p in (parse_transform_name(o) for o in spec.ops)]
    if numeric_ok and nm.columnar_numeric_ready(ops_spec):
        return True
    if split_ok and nm.columnar_split_ready(ops_spec):
        return True
    return False


def _uncovered_reason(config) -> str:
    """Say WHICH part of a config the columnar engine cannot run.

    The previous message said only "uncovered ... install polars", which told a
    user nothing actionable about their own config and pointed at a dependency
    the project has evicted. These are the real fall-through causes, in the same
    order the readiness checks apply them.
    """
    if config is None:
        return "zero-config auto-detect produced a config the native path declined"
    frame_ops = [
        n for n, v in (
            ("splits", getattr(config, "splits", None)),
            ("renames", getattr(config, "renames", None)),
            ("drop", getattr(config, "drop", None)),
            ("filters", getattr(config, "filters", None)),
            ("dedup", getattr(config, "dedup", None)),
        ) if v
    ]
    if frame_ops:
        return (
            "it uses frame-level operations the columnar engine does not "
            f"implement yet ({', '.join(frame_ops)})"
        )
    nm = native_module()
    if nm is None:
        return "the goldenflow-native kernel is not installed"
    if not native_columns_ready(nm):
        return (
            "the installed goldenflow-native wheel predates the in-memory "
            "columnar core (no Column.from_pylist) -- upgrade goldenflow-native"
        )
    accepted = _accepted_string(nm)
    numeric_ok = native_can(nm, "numeric")
    split_ok = native_can(nm, "split")
    unsupported = [
        " -> ".join(spec.ops)
        for spec in (getattr(config, "transforms", None) or [])
        if not _spec_ready(nm, spec, accepted, numeric_ok, split_ok, True)
    ]
    if unsupported:
        return f"these transform chains have no native kernel: {unsupported}"
    return "the native readiness probe declined the config"


def config_is_columnar_ready(config) -> bool:
    """A config runs on the IN-MEMORY columnar engine iff EVERY spec is an owned
    string run, a NUMERIC shape (wave 3d, via ``Column.apply_numeric``), or a SPLIT
    shape (wave 3e, via ``Column.apply_split``), with no frame-level ops. Otherwise
    the caller uses the Polars engine — correctness first; coverage grows over the
    phases."""
    if _frame_level_blocked(config) or not config.transforms:
        return False
    nm = native_module()
    if not native_can(nm, "string_chain"):
        return False
    accepted = _accepted_string(nm)
    numeric_ok = native_can(nm, "numeric")
    split_ok = native_can(nm, "split")
    scalar_ok = native_columns_ready(nm)  # scalar-chain needs from_pylist (4b)
    return all(
        _spec_ready(nm, spec, accepted, numeric_ok, split_ok, scalar_ok)
        for spec in config.transforms
    )


def columnar_file_ready(config) -> bool:
    """True when the native whole-file CSV path can run this config: no frame-level
    ops, and every spec is an owned-string run OR a valid NUMERIC (``string* parser
    f64*``) or SPLIT (``string* splitter``) shape, validated by the native probes
    (the single source of truth). When true, a CSV runs read->transform->write
    entirely in Rust — no ``pl.DataFrame``, no Polars, no pyarrow."""
    if _frame_level_blocked_whole_file(config) or not config.transforms:
        return False
    nm = native_module()
    if not native_can(nm, "csv"):
        return False
    accepted = _accepted_string(nm)
    numeric_ok = native_can(nm, "numeric_shape")
    split_ok = native_can(nm, "split_shape")
    return all(_spec_ready(nm, spec, accepted, numeric_ok, split_ok) for spec in config.transforms)


def transform_file(in_path, out_path, config, source: str | None = None) -> Manifest:
    """Transform a CSV ``in_path`` to ``out_path`` entirely on the native substrate
    (Phase 2): one Rust call reads the CSV into owned Arrow string columns, applies
    the owned chain to the configured columns, and writes the CSV back — **no
    ``pl.DataFrame``, no Polars, no pyarrow**. Returns the audit :class:`Manifest`,
    byte-identical to the Polars engine (data + manifest; see the parity contract in
    the eviction design doc). Callers must gate on :func:`columnar_file_ready`."""
    nm = native_module()
    specs = []
    for spec in config.transforms:
        ops = [parse_transform_name(op) for op in spec.ops]  # [(name, params)]
        specs.append((spec.column, [(name, list(params)) for name, params in ops]))
    records = nm.transform_csv(str(in_path), str(out_path), specs)
    manifest = Manifest(source=source or str(in_path))
    for col_name, op_records in records:
        for name, affected, total, before, after in op_records:
            manifest.add_record(TransformRecord(
                column=col_name,
                transform=name,
                affected_rows=int(affected),
                total_rows=int(total),
                sample_before=list(before),
                sample_after=list(after),
            ))
    return manifest


def _op_failed(manifest, column: str, transform: str, exc: Exception) -> None:
    """Record a transform that raised the way the Polars engine does
    (``TransformEngine._apply_single_transform_body``): one error at row -1 with
    ``str(exc)``, no record for that op, the column left as it was before the op,
    and the run carries on with the next op and the next spec."""
    manifest.add_error(column=column, transform=transform, row=-1, error=str(exc))


def _chain_op_by_op(nm, manifest, column: str, ops, values: list) -> list:
    """Run an owned string chain one op at a time, so an op that raises is
    recorded against that op (``_op_failed``) and the rest still run. The
    fallback when the one-pass ``apply_chain`` raised. Samples and counts are
    the scalar chain's (``_cast_utf8`` forms)."""
    cur = values
    for name, params in ops:
        try:
            new = list(nm.apply_chain_str_list(cur, [(name, list(params))])[0])
        except Exception as e:  # noqa: BLE001 - recorded, like the Polars engine
            _op_failed(manifest, column, name, e)
            continue
        cb = [_cast_utf8(v) for v in cur]
        cn = [_cast_utf8(v) for v in new]
        manifest.add_record(TransformRecord(
            column=column, transform=name,
            affected_rows=sum(1 for b, a in zip(cb, cn) if b is not None and a is not None and b != a),
            total_rows=len(cur), sample_before=cb[:3], sample_after=cn[:3],
        ))
        cur = new
    return cur


def _sample3(col: Column) -> list:
    """First 3 values, null-preserving — mirrors the Polars engine's
    ``series.head(3).cast(Utf8).to_list()`` (a string column casts to itself, nulls
    stay ``None``). The columnar path only runs on string columns, so no coercion."""
    return list(col[:3])


def _cast_utf8(v):
    """Format a scalar value the way Polars' ``cast(Utf8)`` does — the reference for
    the columnar scalar path's manifest samples + affected counts (Phase 4d
    dtype-egress). ``None`` stays null; a ``bool`` renders ``"true"``/``"false"``; an
    ``int`` renders ``str(int)``; a ``str`` is itself. (No scalar returns a float —
    numerics run the dedicated parser path, not the scalar chain.)"""
    if v is None:
        return None
    if v is True:
        return "true"
    if v is False:
        return "false"
    return str(v)


def _stringify_for_column(col_list, nm) -> list:
    """Format a column list to the strings the native ``Column`` ingests. Strings/ints
    pass through ``_cast_utf8`` (identity for strings, ``str`` for ints — both match
    Polars ``cast(Utf8)``); floats go through the native ``format_f64`` (exact Polars
    float format) so a numeric-INPUT column round-trips and its manifest matches. Falls
    back to ``_cast_utf8`` when the kernel predates ``format_f64``."""
    float_idx = [i for i, v in enumerate(col_list) if type(v) is float]
    if not float_idx or not native_can(nm, "format_f64"):
        return [_cast_utf8(v) for v in col_list]
    fmt = nm.format_f64([col_list[i] for i in float_idx])
    out = [_cast_utf8(v) for v in col_list]
    for i, s in zip(float_idx, fmt):
        out[i] = s
    return out


# A whole float reads as its integer string only while every integer is exact in
# an f64: past 2**53 the digits are rounding, and JS's String() (the TS host)
# prints a shortest-round-trip form there instead of the exact integer.
_WHOLE_FLOAT_MAX = 2**53


def _text_form(col_list, nm) -> list:
    """The strings a STRING op reads for ``col_list``: the canonical text form of a
    non-text cell, shared by every engine (``transform()``, ``transform_df``, the
    Polars-frame columnar path) and by goldenflow-js (``String(v)``). A ``str`` is
    itself; an ``int`` is ``str(int)``; a bool is ``"true"``/``"false"``; a
    WHOLE finite float below 2**53 reads as its integer string (``1995.0`` ->
    ``"1995"``, as an int column and JS read it, so a float year column is a year);
    any other float is its Polars float string (``format_f64``: ``"2001.5"``,
    ``"1e20"``); a ``datetime`` / ``date`` is ``str(v)`` (``"2024-01-02 03:04:05"``,
    a fraction only when it is non-zero), the form goldenflow-core's date parser
    reads. ``_text_series`` in ``transforms/_native.py`` is the same mapping over a
    Polars Series.

    Numeric chains do not use this: they keep ``_stringify_for_column`` (the
    Polars ``cast(Utf8)`` form) so their manifests match the Polars engine's."""
    out = [_cast_utf8(v) for v in col_list]
    rest = []  # non-whole floats: the Polars float string
    for i, v in enumerate(col_list):
        if type(v) is float:
            if math.isfinite(v) and v.is_integer() and abs(v) < _WHOLE_FLOAT_MAX:
                out[i] = str(int(v))
            else:
                rest.append(i)
    if rest and native_can(nm, "format_f64"):
        for i, f in zip(rest, nm.format_f64([col_list[i] for i in rest])):
            out[i] = f
    return out


def transform(df, config, source: str = "<dataframe>"):
    """Apply an owned-string ``config`` to ``df`` (a ``pl.DataFrame``), preferring
    the native Arrow ``Column`` path (zero-copy, pyarrow-free) and falling back to
    the Python-list path. Returns ``(out_df, manifest)`` — byte-identical to the
    Polars engine. The transform EXECUTION is Polars-free; only the pl.DataFrame
    in/out boundary (`select`/`from_arrow`/`with_columns`) still uses Polars
    (Phase 2 replaces it with native I/O)."""
    import polars as pl

    nm = native_module()
    if native_can(nm, "arrow_ingress"):
        return _transform_via_columns(df, config, source, nm, pl)
    # Fallback: the Phase 1 list path (marshals, but Polars-free execution).
    names = [s.column for s in config.transforms if s.column in df.columns]
    cols = {c: df[c].to_list() for c in names}
    new_cols, manifest = transform_columns(cols, config, source=source)
    out = df.with_columns([pl.Series(n, v) for n, v in new_cols.items()])
    # The pl.DataFrame boundary needs the frame ops too: _frame_level_blocked
    # no longer keeps these configs away from this path.
    from goldenflow.engine.frame import PolarsFrame
    
    out = _apply_frame_ops(PolarsFrame(out), config, manifest).native
    return out, manifest


def _transform_via_columns(df, config, source, nm, pl):
    """Native Arrow Column path: ingest each transformed column zero-copy over the
    C-Data interface, run the owned chain on the Rust-held Arrow buffer, egress back.
    No list marshaling, no pyarrow."""
    from goldenflow.transforms._native import _text_series

    manifest = Manifest(source=source)
    numeric_ok = native_can(nm, "numeric")
    split_ok = native_can(nm, "split")
    out_series = []

    def _add_records(column, records):
        for name, affected, total, before, after in records:
            manifest.add_record(TransformRecord(
                column=column,
                transform=name,
                affected_rows=int(affected),
                total_rows=int(total),
                sample_before=list(before),
                sample_after=list(after),
            ))

    def _egress(col):
        imported = pl.from_arrow(col)
        return imported.to_series(0) if isinstance(imported, pl.DataFrame) else imported

    for spec in config.transforms:
        if spec.column not in df.columns:
            continue
        ops = [parse_transform_name(op) for op in spec.ops]
        ops_spec = [(n, list(p)) for n, p in ops]
        # Special (multi-input merge / flag-only / whole-column): apply Polars-free over
        # column lists; a changed source replaces the column, appended outputs + a
        # replaced source go into out_series.
        special = _spec_special_ready(spec)
        if special:
            cols = {c: df[c].to_list() for c in df.columns}
            # The op reads the column's text form; a source it leaves alone
            # stays as it was (as in transform_columns_native).
            text = _text_series(df[spec.column])
            cols[spec.column] = text.to_list()
            try:
                new_source, extra, flagged = _apply_special(special, ops[0][1], cols, spec.column)
            except Exception as e:  # noqa: BLE001 - recorded, like the Polars engine
                _op_failed(manifest, spec.column, special, e)
                continue
            for row_idx in flagged:
                manifest.add_error(
                    column=spec.column, transform=special, row=row_idx,
                    error="Flagged for review",
                )
            before = text.head(3).to_list()
            if new_source is not None:
                new_series = pl.Series(spec.column, new_source)
                after = new_series.head(3).cast(pl.Utf8).to_list()
                affected = int((text != new_series.cast(pl.Utf8)).sum())
                out_series.append(new_series.alias(spec.column))
            else:
                after = before
                affected = 0
            manifest.add_record(TransformRecord(
                column=spec.column, transform=special, affected_rows=affected,
                total_rows=df.height, sample_before=before, sample_after=after,
            ))
            for k, v in extra.items():
                out_series.append(pl.Series(k, v))
            continue
        # Split spec (string* splitter): the source column keeps its (string-ops)
        # value and the fixed-name output columns are appended -- exactly Polars'
        # dataframe-mode with_columns. Text form first (the split reads strings).
        if split_ok and nm.columnar_split_ready(ops_spec):
            col = nm.Column.from_arrow(_text_series(df[spec.column]).to_frame())
            try:
                src_col, new_cols, records = col.apply_split(ops_spec)
            except Exception as e:  # noqa: BLE001 - one native pass: name the chain
                _op_failed(manifest, spec.column, ",".join(n for n, _ in ops), e)
                continue
            _add_records(spec.column, records)
            out_series.append(_egress(src_col).alias(spec.column))
            out_series.extend(_egress(c).alias(name) for name, c in new_cols)
            continue
        # Numeric spec (string* parser f64*): cast the column to Utf8 (Polars' numeric
        # transforms cast to Utf8 internally, so this matches even a non-string input)
        # and run the numeric plan, egressing the RAW numeric array (Int64/Float64) as
        # a real numeric column. The manifest records come straight from the kernel.
        if numeric_ok and nm.columnar_numeric_ready(ops_spec):
            col = nm.Column.from_arrow(df.select([pl.col(spec.column).cast(pl.Utf8)]))
            try:
                num_col, records = col.apply_numeric(ops_spec)
            except Exception as e:  # noqa: BLE001 - one native pass: name the chain
                _op_failed(manifest, spec.column, ",".join(n for n, _ in ops), e)
                continue
            for name, affected, total, before, after in records:
                manifest.add_record(TransformRecord(
                    column=spec.column,
                    transform=name,
                    affected_rows=int(affected),
                    total_rows=int(total),
                    sample_before=list(before),
                    sample_after=list(after),
                ))
            imported = pl.from_arrow(num_col)
            series = imported.to_series(0) if isinstance(imported, pl.DataFrame) else imported
            out_series.append(series.alias(spec.column))
            continue
        # Scalar chain (Phase 4d): a spec with a scalar-only op. Apply op-by-op over a
        # Python list (owned string ops native, scalar ops via the pure reference) and
        # egress a correctly-TYPED pl.Series -- consistent with the dict path, but the
        # frame needs the real dtype (str/int/bool) so a numeric/bool result column
        # matches the Polars engine (incl. the all-null edge, where value inference
        # can't tell Boolean-null from Int64-null). Samples/counts use _cast_utf8.
        accepted = _accepted_string(nm)
        dtype_map = {"str": pl.Utf8, "int": pl.Int64, "bool": pl.Boolean, "float": pl.Float64}
        if _spec_scalar_ready(spec, accepted):
            cur = _text_series(df[spec.column]).to_list()
            total_rows = len(cur)
            last_dtype = "str"
            for name, params in ops:
                cb = [_cast_utf8(v) for v in cur]
                try:
                    if name in accepted:
                        new = list(nm.apply_chain_str_list(cur, [(name, list(params))])[0])
                        new_dtype = "str"
                    else:
                        info = get_transform(name)
                        new = _apply_scalar_op(info, params, cur)
                        new_dtype = info.scalar_dtype
                except Exception as e:  # noqa: BLE001 - recorded, like the Polars engine
                    _op_failed(manifest, spec.column, name, e)
                    continue
                last_dtype = new_dtype
                cn = [_cast_utf8(v) for v in new]
                n_changed = sum(
                    1 for b, a in zip(cb, cn) if b is not None and a is not None and b != a
                )
                manifest.add_record(TransformRecord(
                    column=spec.column, transform=name, affected_rows=n_changed,
                    total_rows=total_rows, sample_before=cb[:3], sample_after=cn[:3],
                ))
                cur = new
            out_series.append(pl.Series(spec.column, cur, dtype=dtype_map[last_dtype]))
            continue
        # Zero-copy, pyarrow-free ingest (a 1-column DataFrame -> a struct stream),
        # of the column's text form (itself, for a Utf8 column).
        text = _text_series(df[spec.column])
        col = nm.Column.from_arrow(text.to_frame())
        total_rows = len(col)
        try:
            new_col, changed = col.apply_chain(ops_spec)
        except Exception:  # noqa: BLE001 - redo op by op to record the failing op
            vals = _chain_op_by_op(nm, manifest, spec.column, ops, text.to_list())
            out_series.append(pl.Series(spec.column, vals, dtype=pl.Utf8))
            continue
        # Per-op audit: exact kernel counts + a cheap 3-row replay for samples.
        sample = text.head(3).to_list()
        for (name, params), n_changed in zip(ops, changed):
            before = _sample3(sample)
            sample = list(nm.apply_chain_str_list(sample, [(name, list(params))])[0])
            after = _sample3(sample)
            manifest.add_record(TransformRecord(
                column=spec.column,
                transform=name,
                affected_rows=int(n_changed),
                total_rows=total_rows,
                sample_before=before,
                sample_after=after,
            ))
        # Egress the Column -> Polars Series (the Column IS an Arrow producer).
        imported = pl.from_arrow(new_col)
        series = imported.to_series(0) if isinstance(imported, pl.DataFrame) else imported
        out_series.append(series.alias(spec.column))
    out = df.with_columns(out_series) if out_series else df
    # Frame ops on this path too. `_frame_level_blocked` no longer keeps
    # rename/drop/filter/dedup configs away from the columnar engine, so
    # every return that can now receive one has to apply them -- wiring
    # only some of them silently DROPS the op.
    from goldenflow.engine.frame import PolarsFrame as _PF
    
    out = _apply_frame_ops(_PF(out), config, manifest).native
    return out, manifest


def read_csv_columns(path) -> dict[str, list]:
    """Read a CSV into a ``dict[str, list]`` — **Polars-free, pyarrow-free** (stdlib
    ``csv``). Every field is a string; an empty field maps to ``None`` — cell-identical
    to ``pl.read_csv(path, infer_schema_length=0)`` (Phase 4e: a covered CSV pipeline
    with Polars uninstalled). Quoting/embedded newlines are handled by the csv module."""
    import csv

    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        try:
            header = next(reader)
        except StopIteration:
            return {}
        cols: dict[str, list] = {h: [] for h in header}
        for row in reader:
            for i, h in enumerate(header):
                v = row[i] if i < len(row) else ""
                cols[h].append(v if v != "" else None)
    return cols


def _autoconfig_columns(data: dict):
    """Zero-config Polars-free: profile the columns + select auto-apply transforms
    per column (the SAME built-in profiler + selector the Polars engine uses for a
    no-file-path input), returning the built :class:`GoldenFlowConfig`."""
    from goldenflow.config.schema import GoldenFlowConfig, TransformSpec
    from goldenflow.engine.profiler_bridge import profile_columns
    from goldenflow.engine.selector import select_transforms

    profile = profile_columns(data)
    specs = []
    for cp in profile.columns:
        selected = select_transforms(cp)
        if selected:
            specs.append(TransformSpec(column=cp.name, ops=[t.name for t in selected]))
    return GoldenFlowConfig(transforms=specs)


def read_parquet_columns(path) -> dict[str, list]:
    """Read a Parquet file into a ``dict[str, list]`` of **typed** Python values —
    **Polars-free** (pyarrow only). ``pyarrow.parquet.read_table(path).to_pydict()`` is
    value-identical to ``pl.read_parquet(path)`` (int/float/bool/str/None preserved).
    Needs ``goldenflow[parquet]`` (pyarrow); raises a clear ImportError otherwise."""
    try:
        import pyarrow.parquet as pq
    except ImportError as e:  # pragma: no cover
        raise ImportError(
            "pyarrow is required to read Parquet Polars-free: pip install goldenflow[parquet]"
        ) from e
    return pq.read_table(str(path)).to_pydict()


def read_excel_columns(path) -> dict[str, list]:
    """Read the first sheet of an ``.xlsx`` into a ``dict[str, list]`` of **typed**
    Python values — **Polars-free** (openpyxl only). The first row is the header; cell
    values keep their Excel type (int/float/str/bool/datetime/None). Needs
    ``goldenflow[excel]`` (openpyxl); raises a clear ImportError otherwise."""
    try:
        from openpyxl import load_workbook
    except ImportError as e:  # pragma: no cover
        raise ImportError(
            "openpyxl is required to read Excel Polars-free: pip install goldenflow[excel]"
        ) from e
    ws = load_workbook(str(path), read_only=True, data_only=True).active
    rows = ws.iter_rows(values_only=True)
    try:
        header = [str(h) for h in next(rows)]
    except StopIteration:
        return {}
    cols: dict[str, list] = {h: [] for h in header}
    for row in rows:
        for i, h in enumerate(header):
            cols[h].append(row[i] if i < len(row) else None)
    return cols


# Polars-free typed readers by suffix (all produce a ``dict[str, list]``; CSV stays
# string-typed since it has no embedded dtype).
_TYPED_READERS = {".parquet": read_parquet_columns, ".xlsx": read_excel_columns}


def _is_arrow_frame(obj) -> bool:
    """Whether `obj` quacks like a `pyarrow.Table` / `RecordBatch`.

    Attribute-based rather than `isinstance`, so the check itself never imports
    pyarrow -- it is an optional extra (`goldenflow[parquet]`), and a caller
    passing a dict must not pay for it. `pl.DataFrame` exposes `to_dict` and
    `columns`, not `to_pydict`/`column_names`, so it cannot be captured here.
    """
    return hasattr(obj, "to_pydict") and hasattr(obj, "column_names")


def transform_columns_public(data, config):
    """Phase 4c/4e public core: transform a ``dict[str, list]`` frame OR a CSV path
    (str/``Path`` ending ``.csv``), returning a :class:`ColumnarResult` (Polars-free).
    A CSV path is read via the stdlib reader (:func:`read_csv_columns`). A covered
    config runs on the native in-memory core with **Polars never imported**; anything
    else declines to the Polars engine (which needs ``goldenflow[polars]`` — a clear
    ImportError if it's absent).

    ``config=None`` (zero-config auto-detect) is ALSO Polars-free (dict / CSV / Parquet /
    Excel): the columns are profiled + auto-selected via the Polars-free profiler
    (:func:`profile_columns`) and run on the native path. For a **dict / Parquet / Excel**
    (typed) input this is byte-identical to ``transform_df(...)``. For a **CSV** it
    profiles columns AS TEXT (their on-disk form) rather than coercing numeric-looking
    IDs/zips to ints — the data-cleaning-correct owned behavior (``"01234"`` stays a zip);
    the cleaned text values match ``transform_df(pl.read_csv(...))`` but numeric columns
    keep their string dtype (see the branch comment below).

    This is the Polars-free public entry point the Rust-is-the-reference thesis wants:
    a covered config (from a dict or a CSV) is a first-class no-Polars API; the
    uncovered tail is where Polars remains, loudly and optionally."""
    from pathlib import Path

    is_path = isinstance(data, (str, Path))
    if is_path:
        p = Path(data)
        suffix = p.suffix.lower()
        if suffix == ".csv":
            data = read_csv_columns(p)
        elif suffix in _TYPED_READERS:
            # Parquet/Excel carry real dtypes (pyarrow/openpyxl), so both configured AND
            # zero-config run Polars-free with the typed dict — no string-inference gap.
            data = _TYPED_READERS[suffix](p)
        else:
            raise ValueError(
                f"transform() reads .csv/.parquet/.xlsx paths Polars-free; "
                f"{suffix or 'this'} needs transform_df() / read_file() with goldenflow[polars]."
            )
    elif _is_arrow_frame(data):
        # An Arrow table IS a typed column dict -- `to_pydict()` is the whole
        # conversion, and everything below already works on that shape. Accepting
        # it closes an odd asymmetry: `transform("<path>.parquet")` reads the file
        # WITH pyarrow (the [parquet] extra) and transforms it Polars-free, but the
        # `pa.Table` you get from reading that same file yourself was rejected and
        # redirected to `transform_df()`, the one entry point that cannot serve a
        # Polars-free caller (#2447).
        #
        # Duck-typed on purpose: detecting an Arrow frame must not import pyarrow,
        # which is an OPTIONAL extra here. A caller holding a pa.Table necessarily
        # has pyarrow, so `to_pydict()` is safe to call -- but a caller who does not
        # must never pay an import for the check. `pl.DataFrame` has neither
        # attribute (it uses `to_dict`/`columns`), so this cannot capture it.
        #
        # Dtype regime: like the .parquet path and unlike .csv, an Arrow frame
        # carries real dtypes, so the resulting dict is TYPED -- no string-inference
        # gap, and no coercion of "01234" to an int.
        data = data.to_pydict()
    elif not isinstance(data, dict):
        raise TypeError(
            "transform() takes a dict[str, list] of columns, a pyarrow Table/"
            "RecordBatch, or a .csv/.parquet/.xlsx path; pass a pl.DataFrame to "
            "transform_df() instead."
        )

    nm = native_module()
    native_ok = nm is not None and native_columns_ready(nm)

    # Zero-config (config=None): profile + auto-select Polars-free, then run the built
    # config on the native path. A CSV column is profiled AS TEXT (its on-disk form) via
    # the pattern-based profiler — deliberately NOT coercing numeric-looking IDs/zips to
    # ints (a data-cleaning tool must keep "01234" a zip, not 1234 — the choice the TS
    # port made too). OWNED behavior: it differs from transform_df(pl.read_csv(...),
    # config=None) — Polars' dtype inference coerces numerics (and drops leading zeros /
    # errors on bigint); the CLEANED TEXT values are identical, the dtype + manifest of
    # untransformed numeric columns are not.
    if config is None and native_ok:
        built = _autoconfig_columns(data)
        if not built.transforms:
            return ColumnarResult(columns=dict(data), manifest=Manifest(source="<dataframe>"))
        if config_is_columnar_ready(built):
            cols, manifest = transform_columns_native(data, built)
            from goldenflow.engine.frame import ColumnarFrame

            cols = _apply_frame_ops(ColumnarFrame(cols), built, manifest).native
            return ColumnarResult(columns=cols, manifest=manifest)

    if config is not None and native_ok and config_is_columnar_ready(config):
        cols, manifest = transform_columns_native(data, config)
        from goldenflow.engine.frame import ColumnarFrame

        cols = _apply_frame_ops(ColumnarFrame(cols), config, manifest).native
        return ColumnarResult(columns=cols, manifest=manifest)

    # Uncovered config (or zero-config auto-detect) -> the Polars engine, via the
    # existing public transform_df so behavior is byte-identical (no reimplementation).
    # Needs the optional [polars] backend; surface a clear, actionable error if absent.
    try:
        import goldenflow
        from goldenflow._polars_lazy import pl

        df = pl.DataFrame(data)
        result = goldenflow.transform_df(df, config=config)
    except ImportError as e:  # pragma: no cover - exercised only without polars
        # Do NOT tell the user to install polars. polars is an evicted optional
        # extra, and "install the thing we removed" is not an answer -- it is
        # the gap restated as an instruction. Name what is actually unsupported
        # instead, so the message points at work on THIS engine.
        raise ImportError(
            "This config is not covered by the polars-free columnar engine: "
            + _uncovered_reason(config)
            + ". The columnar engine is the supported path; the polars engine "
            "is a legacy fallback and is not present on a default install."
        ) from e
    return ColumnarResult(
        columns=result.df.to_dict(as_series=False), manifest=result.manifest
    )


def native_columns_ready(nm) -> bool:
    """The Polars-free in-memory execution core (Phase 4b) is available when the
    native `Column` can ingest a Python list (`from_pylist`) — plus the string /
    numeric / split methods already gated by their own probes. A pre-0.25 wheel lacks
    `from_pylist`, so the caller stays on the Polars-frame path."""
    return native_can(nm, "columns")


def transform_columns_native(columns, config, source: str = "<dataframe>"):
    """Apply ``config`` to ``columns`` (a ``dict[str, list]``) entirely on the native
    substrate — **Polars-free AND pyarrow-free** (Phase 4b). Each column is ingested
    via ``Column.from_pylist`` (no ``pl.DataFrame`` boundary), routed through the same
    string / numeric / split kernels as the Polars-frame path, and egressed via
    ``Column.to_pylist``. Returns ``(out_columns: dict[str, list], manifest)`` —
    byte-identical to the Polars engine. Callers gate on
    :func:`config_is_columnar_ready` (the shape probes) + :func:`native_columns_ready`.

    This is the first execution surface that runs a covered config with Polars never
    imported (the CSV path :func:`transform_file` is the other) — the Layer-3 seam of
    the Rust-is-the-reference thesis for the in-memory path."""
    nm = native_module()
    manifest = Manifest(source=source)
    out = dict(columns)  # source columns kept; transformed replace, split appends

    for spec in config.transforms:
        if spec.column not in out:
            continue
        ops = [parse_transform_name(op) for op in spec.ops]
        ops_spec = [(n, list(p)) for n, p in ops]
        col_list = out[spec.column]
        total_rows = len(col_list)

        # Special (multi-input merge / flag-only): Polars-free over plain lists, source
        # column identity so the manifest samples are before==after and affected==0.
        special = _spec_special_ready(spec)
        if special:
            # The op reads the column's text form (a float or datetime column);
            # a source it leaves alone stays as it was.
            text_cols = out
            tb = col_list
            if any(v is not None and type(v) is not str for v in col_list):
                tb = _text_form(col_list, nm)
                text_cols = {**out, spec.column: tb}
            try:
                new_source, extra, flagged = _apply_special(
                    special, ops[0][1], text_cols, spec.column
                )
            except Exception as e:  # noqa: BLE001 - recorded, like the Polars engine
                _op_failed(manifest, spec.column, special, e)
                continue
            before = col_list
            if new_source is not None:
                out[spec.column] = new_source
            after = out[spec.column]
            for k, v in extra.items():
                out[k] = v
            for row_idx in flagged:
                manifest.add_error(
                    column=spec.column, transform=special, row=row_idx,
                    error="Flagged for review",
                )
            # Both sides render as the op read them: the text form of a float or
            # datetime source (a source left alone compares equal to itself).
            ta = tb if new_source is None else [_cast_utf8(v) for v in after]
            cb = [_cast_utf8(v) for v in tb[:3]]
            ca = [_cast_utf8(v) for v in ta[:3]]
            affected = sum(
                1 for b, a in zip((_cast_utf8(v) for v in tb), (_cast_utf8(v) for v in ta))
                if b is not None and a is not None and b != a
            )
            manifest.add_record(TransformRecord(
                column=spec.column, transform=special, affected_rows=affected,
                total_rows=total_rows, sample_before=cb, sample_after=ca,
            ))
            continue

        # Build the native Column from strings. Numeric-INPUT columns (a dict of
        # floats/ints + a numeric-only chain like ``["round"]``) are formatted to their
        # Polars-``cast(Utf8)`` strings first, so the synthetic ``AsFloat`` coerce parses
        # them back losslessly AND the manifest before-samples match the engine. Floats
        # use the native ``format_f64`` (exact Polars float format — ``str(float)`` is
        # not byte-identical); ints/strings use ``_cast_utf8`` (identity for strings).
        col_strs = _text_form(col_list, nm)
        col = nm.Column.from_pylist(col_strs)

        # Split (string* splitter): source kept, fixed-name outputs appended.
        if native_can(nm, "split") and nm.columnar_split_ready(ops_spec):
            try:
                src_col, new_cols, records = col.apply_split(ops_spec)
            except Exception as e:  # noqa: BLE001 - one native pass: name the chain
                _op_failed(manifest, spec.column, ",".join(n for n, _ in ops), e)
                continue
            for name, affected, total, before, after in records:
                manifest.add_record(TransformRecord(
                    column=spec.column, transform=name, affected_rows=int(affected),
                    total_rows=int(total), sample_before=list(before), sample_after=list(after),
                ))
            out[spec.column] = src_col.to_pylist()
            for name, c in new_cols:
                out[name] = c.to_pylist()
            continue

        # Numeric (string* parser f64*): egress the raw Int64/Float64 as int/float.
        if native_can(nm, "numeric") and nm.columnar_numeric_ready(ops_spec):
            # Numeric chains read the Polars cast(Utf8) strings (manifest parity).
            num = nm.Column.from_pylist(_stringify_for_column(col_list, nm))
            try:
                num_col, records = num.apply_numeric(ops_spec)
            except Exception as e:  # noqa: BLE001 - one native pass: name the chain
                _op_failed(manifest, spec.column, ",".join(n for n, _ in ops), e)
                continue
            for name, affected, total, before, after in records:
                manifest.add_record(TransformRecord(
                    column=spec.column, transform=name, affected_rows=int(affected),
                    total_rows=int(total), sample_before=list(before), sample_after=list(after),
                ))
            out[spec.column] = num_col.to_pylist()
            continue

        # Scalar chain (Phase 4d): a spec with a scalar-only op runs op-by-op over the
        # plain list -- owned string ops via the native list chain, scalar ops via the
        # registered pure-Python reference (byte-identical to the native kernel the
        # Polars engine uses, by the owned-kernel parity guarantee). Polars-free. The
        # manifest samples + affected counts compare Polars' cast(Utf8) forms
        # (_cast_utf8), so a dtype-changing op (e.g. "true" -> bool True) counts a row
        # only when the RENDERED strings differ, matching the engine exactly.
        accepted = _accepted_string(nm)
        if _spec_scalar_ready(spec, accepted):
            # Owned string / scalar ops operate on strings; a non-string input column
            # (e.g. zero-config picking string ops for a numeric column named "phone")
            # coerces to Polars `cast(Utf8)` first, exactly as the engine does.
            cur = col_strs
            for name, params in ops:
                cb = [_cast_utf8(v) for v in cur]
                try:
                    if name in accepted:
                        new = list(nm.apply_chain_str_list(cur, [(name, list(params))])[0])
                    else:
                        new = _apply_scalar_op(get_transform(name), params, cur)
                except Exception as e:  # noqa: BLE001 - recorded, like the Polars engine
                    _op_failed(manifest, spec.column, name, e)
                    continue
                cn = [_cast_utf8(v) for v in new]
                n_changed = sum(
                    1 for b, a in zip(cb, cn) if b is not None and a is not None and b != a
                )
                manifest.add_record(TransformRecord(
                    column=spec.column, transform=name, affected_rows=n_changed,
                    total_rows=total_rows, sample_before=cb[:3], sample_after=cn[:3],
                ))
                cur = new
            out[spec.column] = cur  # raw Python values (int/bool/str) -> dict result
            continue

        # Owned string chain (auto-routed total/nullable): counts + 3-row replay.
        try:
            new_col, changed = col.apply_chain(ops_spec)
        except Exception:  # noqa: BLE001 - redo op by op to record the failing op
            out[spec.column] = _chain_op_by_op(nm, manifest, spec.column, ops, col_strs)
            continue
        # Replay the samples from the strings the kernel saw: an int / float input
        # column (a year column under date_iso8601, say) would otherwise hand the
        # raw numbers to apply_chain_str_list, which raises TypeError.
        sample = col_strs[:3]
        for (name, params), n_changed in zip(ops, changed):
            before = _sample3(sample)
            sample = list(nm.apply_chain_str_list(sample, [(name, list(params))])[0])
            after = _sample3(sample)
            manifest.add_record(TransformRecord(
                column=spec.column, transform=name, affected_rows=int(n_changed),
                total_rows=total_rows, sample_before=before, sample_after=after,
            ))
        out[spec.column] = new_col.to_pylist()

    return out, manifest


def transform_columns(
    columns: dict[str, Column],
    config,
    source: str = "<dataframe>",
) -> tuple[dict[str, Column], Manifest]:
    """Apply ``config``'s owned string transforms to ``columns`` (dict of Python
    lists) entirely via the native arrow-free chain — no Polars. Returns the new
    columns + the audit manifest, byte-identical to the Polars engine."""
    nm = native_module()
    manifest = Manifest(source=source)
    columns = dict(columns)  # shallow copy; we replace whole columns

    for spec in config.transforms:
        if spec.column not in columns:
            continue
        ops = [parse_transform_name(op) for op in spec.ops]  # [(name, params)]
        col = columns[spec.column]
        total_rows = len(col)
        # One native pass over the whole run (owned string kernels only here).
        new_col, changed = nm.apply_chain_str_list(col, [(n, list(p)) for n, p in ops])
        new_col = list(new_col)
        # Per-op audit: exact affected counts from the kernel + a head(3) replay
        # through the same native chain for before/after samples.
        sample = col[:3]
        for (name, params), n_changed in zip(ops, changed):
            before = _sample3(sample)
            sample = list(nm.apply_chain_str_list(sample, [(name, list(params))])[0])
            after = _sample3(sample)
            manifest.add_record(TransformRecord(
                column=spec.column,
                transform=name,
                affected_rows=int(n_changed),
                total_rows=total_rows,
                sample_before=before,
                sample_after=after,
            ))
        columns[spec.column] = new_col

    return columns, manifest
