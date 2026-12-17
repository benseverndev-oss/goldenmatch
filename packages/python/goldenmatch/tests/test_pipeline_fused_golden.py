"""Stage E parity: the pipeline golden seam routes to the fused Arrow-native
golden kernel (default-on) and produces byte-identical golden output vs the
classic slow-path builder.

The config forces the survivorship SLOW path (a ``field_rules`` entry makes it
NOT fast-columnar-eligible) AND is golden_fused-COVERED (``most_complete`` is a
covered strategy), so the fused kernel actually fires -- confirmed via the
``golden_fused_used`` telemetry flag so a silent fused-decline can't pass the
parity test by accident.

The dataset is deliberately all-string so both paths agree on DTYPES: the
classic slow path assembles its golden frame from ``list[dict]`` records with an
all-``Utf8`` schema, while the fused kernel preserves the source column dtypes
(matching the fast columnar path's convention). For string columns those
coincide, so the parity check is clean values+dtypes. (For non-string golden
columns the two representations diverge by dtype -- a pre-existing classic
fast/slow inconsistency, flagged in the Stage E handoff, not introduced here.)
"""

from __future__ import annotations

import polars as pl
import pytest
from goldenmatch.config.schemas import (
    BlockingConfig,
    BlockingKeyConfig,
    GoldenFieldRule,
    GoldenMatchConfig,
    GoldenRulesConfig,
    MatchkeyConfig,
    MatchkeyField,
)
from goldenmatch.core.pipeline import run_dedupe, run_dedupe_df
from polars.testing import assert_frame_equal


def _kernel_present() -> bool:
    try:
        from goldenmatch.core._native_loader import native_module

        return hasattr(native_module(), "golden_fused")
    except Exception:
        return False


requires_kernel = pytest.mark.skipif(
    not _kernel_present(),
    reason="golden_fused native kernel not built (build_native.py); CI builds it",
)


def _string_dupes_df(n_clusters: int = 15, members: int = 3) -> pl.DataFrame:
    """All-string personlike frame with ``n_clusters`` known clusters, each a
    triple sharing an email so the exact-email matchkey emits multi-member
    clusters deterministically."""
    rows: list[dict] = []
    for c in range(n_clusters):
        email = f"cluster{c}@example.com"
        for m in range(members):
            rows.append(
                {
                    "name": f"Person {c}" + ("." if m % 2 else ""),
                    "email": email,
                    "zip": f"100{c % 9:02d}",
                }
            )
    return pl.DataFrame(rows)


def _slow_path_config() -> GoldenMatchConfig:
    # field_rules -> NOT _polars_native_eligible (forces the survivorship slow
    # path), and most_complete is a golden_fused-covered strategy. quality
    # weighting off to keep the run goldencheck-independent + deterministic.
    return GoldenMatchConfig(
        matchkeys=[
            MatchkeyConfig(
                name="email_exact",
                type="exact",
                fields=[MatchkeyField(field="email", transforms=["lowercase"])],
            ),
        ],
        blocking=BlockingConfig(
            keys=[BlockingKeyConfig(fields=["zip"])],
            max_block_size=100,
            skip_oversized=False,
        ),
        golden_rules=GoldenRulesConfig(
            default_strategy="most_complete",
            field_rules={"name": GoldenFieldRule(strategy="most_complete")},
            quality_weighting=False,
        ),
    )


@requires_kernel
def test_fused_golden_byte_identical_to_classic(monkeypatch):
    """GOLDENMATCH_GOLDEN_FUSED=1 (default) vs =0 (classic) produce byte-identical
    golden frames, and the =1 run actually used the fused kernel."""
    df = _string_dupes_df()
    cfg = _slow_path_config()

    monkeypatch.delenv("GOLDENMATCH_GOLDEN_FUSED", raising=False)
    fused = run_dedupe_df(df, cfg.model_copy(deep=True))
    # The whole point: fused was genuinely used (not a silent decline).
    assert fused["golden_fused_used"] is True

    monkeypatch.setenv("GOLDENMATCH_GOLDEN_FUSED", "0")
    classic = run_dedupe_df(df, cfg.model_copy(deep=True))
    assert classic["golden_fused_used"] is False

    assert fused["golden"] is not None
    assert classic["golden"] is not None
    a = pl.from_arrow(fused["golden"]).sort("__cluster_id__")
    b = pl.from_arrow(classic["golden"]).sort("__cluster_id__")
    assert_frame_equal(a, b, check_column_order=False, check_row_order=False)


def test_kill_switch_uses_classic(monkeypatch):
    """GOLDENMATCH_GOLDEN_FUSED=0 declines fused; golden still produced."""
    df = _string_dupes_df()
    cfg = _slow_path_config()
    monkeypatch.setenv("GOLDENMATCH_GOLDEN_FUSED", "0")
    res = run_dedupe_df(df, cfg)
    assert res["golden_fused_used"] is False
    assert res["golden"] is not None and res["golden"].num_rows > 0


def test_full_provenance_declines_fused(monkeypatch):
    """config.output.lineage_provenance=True -> fused declines (can't reproduce
    __survivorship_prov__), classic runs and still produces golden."""
    df = _string_dupes_df()
    cfg = _slow_path_config()
    cfg.output.lineage_provenance = True
    monkeypatch.delenv("GOLDENMATCH_GOLDEN_FUSED", raising=False)
    res = run_dedupe_df(df, cfg)
    assert res["golden_fused_used"] is False
    assert res["golden"] is not None and res["golden"].num_rows > 0


def _write_nonstring_csv(path) -> None:
    """CSV with a NON-string golden column (`age` Int). The file path
    (scan_csv) infers native dtypes and does NOT pre-cast user columns to Utf8
    (unlike run_match, which casts user columns via the seam's cast_all_str),
    so the classic slow golden path
    forces `age` to String while the fused kernel would preserve Int64 -- the
    exact byte-identity divergence the Utf8 cast in _try_fused_golden fixes."""
    lines = ["name,email,zip,age"]
    for c in range(15):
        email = f"cluster{c}@example.com"
        for m in range(3):
            name = f"Person {c}" + ("." if m % 2 else "")
            lines.append(f"{name},{email},100{c % 9:02d},{30 + c}")
    path.write_text("\n".join(lines) + "\n", encoding="utf8")


@requires_kernel
def test_file_path_nonstring_golden_byte_identical(tmp_path, monkeypatch):
    """The file entry point (run_dedupe / scan_csv native dtypes) with a
    non-string golden column: fused==classic on values AND dtypes (both Utf8
    after the cast fix), fused genuinely used. This is the case that hid the
    dtype divergence -- dedupe_df pre-casts, run_dedupe does not."""
    csv_path = tmp_path / "people.csv"
    _write_nonstring_csv(csv_path)
    cfg = _slow_path_config()

    monkeypatch.delenv("GOLDENMATCH_GOLDEN_FUSED", raising=False)
    fused = run_dedupe([(str(csv_path), "people")], cfg.model_copy(deep=True))
    assert fused["golden_fused_used"] is True

    monkeypatch.setenv("GOLDENMATCH_GOLDEN_FUSED", "0")
    classic = run_dedupe([(str(csv_path), "people")], cfg.model_copy(deep=True))
    assert classic["golden_fused_used"] is False

    assert fused["golden"] is not None and classic["golden"] is not None
    a = pl.from_arrow(fused["golden"]).sort("__cluster_id__")
    b = pl.from_arrow(classic["golden"]).sort("__cluster_id__")
    # The classic slow path emits `age` as Utf8; the fix makes fused match
    # (asserted on the polars view of the arrow tables).
    assert b["age"].dtype == pl.Utf8
    assert a["age"].dtype == pl.Utf8
    assert_frame_equal(a, b, check_column_order=False, check_row_order=False)



def _zero_config_rules_config() -> GoldenMatchConfig:
    # The golden rules zero-config produces: a bare most_complete default, no
    # field rules. Quality weighting off, the state a run without goldencheck
    # (or on clean data) reaches.
    cfg = _slow_path_config()
    cfg.golden_rules = GoldenRulesConfig(
        default_strategy="most_complete", quality_weighting=False
    )
    return cfg


def _counting(monkeypatch, name):
    import goldenmatch.core.golden as golden_mod

    calls = [0]
    real = getattr(golden_mod, name)

    def counted(*a, **k):
        calls[0] += 1
        return real(*a, **k)

    monkeypatch.setattr(golden_mod, name, counted)
    return calls


def _v2_present() -> bool:
    from goldenmatch.core.golden_fused import _native_golden_symbol

    return _native_golden_symbol("golden_fused_v2") is not None


def _counting_kernels(monkeypatch, *, hide_v2: bool = False) -> dict[str, int]:
    """Count calls into the native golden kernels the wrapper looks up.
    ``hide_v2`` makes the loaded native look like a wheel older than
    goldenmatch-native 0.5.0 (no ``golden_fused_v2``)."""
    import goldenmatch.core.golden_fused as gf

    real_lookup = gf._native_golden_symbol
    calls = {"golden_fused": 0, "golden_fused_v2": 0}

    def lookup(name="golden_fused"):
        if hide_v2 and name == "golden_fused_v2":
            return None
        fn = real_lookup(name)
        if fn is None:
            return None

        def counted(*a, **k):
            calls[name] += 1
            return fn(*a, **k)

        return counted

    monkeypatch.setattr(gf, "_native_golden_symbol", lookup)
    return calls


def _run_source(tmp_path, source):
    if source == "df":
        def run(c):
            return run_dedupe_df(_string_dupes_df(), c)
    else:
        csv_path = tmp_path / "people.csv"
        _write_nonstring_csv(csv_path)

        def run(c):
            return run_dedupe([(str(csv_path), "people")], c)
    return run


requires_v2 = pytest.mark.skipif(
    not _v2_present(), reason="goldenmatch-native without golden_fused_v2 (< 0.5.0)"
)


@requires_v2
@pytest.mark.parametrize("source", ["df", "file"])
def test_zero_config_rules_route_to_fused_with_v2(tmp_path, monkeypatch, source):
    """Step 4 D3 flip: with golden_fused_v2 loaded, the zero-config rules build
    golden through the kernel even with polars installed (64 GB runner: 0.54 vs
    0.98 s at 1M, within noise at 5M, lower peak RSS). The polars columnar
    path is the fallback, and the kernel's frame equals it: values, confidence
    and dtypes (the kill-switch run takes the polars path)."""
    run = _run_source(tmp_path, source)
    cfg = _zero_config_rules_config()
    columnar = _counting(monkeypatch, "build_golden_records_df")
    kernels = _counting_kernels(monkeypatch)

    monkeypatch.delenv("GOLDENMATCH_GOLDEN_FUSED", raising=False)
    fused = run(cfg.model_copy(deep=True))
    assert fused["golden_fused_used"] is True
    assert kernels == {"golden_fused": 0, "golden_fused_v2": 1}, kernels
    assert columnar[0] == 0, "the polars columnar path ran ahead of the kernel"

    monkeypatch.setenv("GOLDENMATCH_GOLDEN_FUSED", "0")
    polars_path = run(cfg.model_copy(deep=True))
    assert polars_path["golden_fused_used"] is False
    assert columnar[0] == 1, "the kill-switch run did not take the polars path"
    assert kernels["golden_fused_v2"] == 1

    a = pl.from_arrow(fused["golden"]).sort("__cluster_id__")
    b = pl.from_arrow(polars_path["golden"]).sort("__cluster_id__")
    assert a.height > 0
    # Column order too: a written golden file must not change shape.
    assert_frame_equal(a, b)


@requires_kernel
def test_zero_config_rules_keep_the_polars_path_without_v2(monkeypatch):
    """With an older goldenmatch-native (no golden_fused_v2) the kernel path is
    1.65x-2.25x the polars wall at 1M / 5M (step 4 D3), so the zero-config rules
    stay on the polars columnar path and no kernel is called."""
    columnar = _counting(monkeypatch, "build_golden_records_df")
    kernels = _counting_kernels(monkeypatch, hide_v2=True)
    monkeypatch.delenv("GOLDENMATCH_GOLDEN_FUSED", raising=False)
    res = run_dedupe_df(_string_dupes_df(), _zero_config_rules_config())
    assert res["golden_fused_used"] is False
    assert columnar[0] == 1
    assert kernels == {"golden_fused": 0, "golden_fused_v2": 0}, kernels


@requires_kernel
@pytest.mark.parametrize("source", ["df", "file"])
def test_zero_config_rules_without_polars_route_to_fused(tmp_path, monkeypatch, source):
    """Without polars (a plain `pip install goldenmatch`), the zero-config rules
    used to fall to the per-cluster batch builder. They now run through
    golden_fused (which decides through survivorship-core), and the golden frame
    equals the batch builder's (the kill-switch fallback): values, confidence
    and the all-string dtypes, including the file entry point's Int `age`."""
    import goldenmatch.core.golden as golden_mod

    monkeypatch.setattr(golden_mod, "_polars_importable", lambda: False)
    cfg = _zero_config_rules_config()
    if source == "df":
        def run(c):
            return run_dedupe_df(_string_dupes_df(), c)
    else:
        csv_path = tmp_path / "people.csv"
        _write_nonstring_csv(csv_path)

        def run(c):
            return run_dedupe([(str(csv_path), "people")], c)

    batch = _counting(monkeypatch, "build_golden_records_batch")
    monkeypatch.delenv("GOLDENMATCH_GOLDEN_FUSED", raising=False)
    fused = run(cfg.model_copy(deep=True))
    assert fused["golden_fused_used"] is True
    assert batch[0] == 0, "the per-cluster batch builder ran instead of the kernel"

    monkeypatch.setenv("GOLDENMATCH_GOLDEN_FUSED", "0")
    classic = run(cfg.model_copy(deep=True))
    assert classic["golden_fused_used"] is False
    assert batch[0] == 1, "the kill-switch run did not take the batch fallback"

    a = pl.from_arrow(fused["golden"]).sort("__cluster_id__")
    b = pl.from_arrow(classic["golden"]).sort("__cluster_id__")
    if source == "file":
        assert a["age"].dtype == b["age"].dtype == pl.Utf8
    # Names differ in length within a cluster ("Person 3" vs "Person 3."), so a
    # unique longest value scores 1.0 on both paths.
    assert_frame_equal(a, b, check_column_order=False, check_row_order=False)
    assert all(a[c].dtype == pl.Utf8 for c in a.columns if not c.startswith("__"))
