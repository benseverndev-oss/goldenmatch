"""Randomized controller signal histories, and the golden vectors they emit.

Migration M3 (``docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md``)
moved the controller's refit rules, stop check and commit pick into
``autoconfig-core``. This module generates seeded random cases (a measured
``ComplexityProfile``, a config, a run history, an ``IndicatorContext``) biased
toward each rule's trigger edges, and:

- ``tests/test_autoconfig_refit_core_parity.py`` runs every case through the
  pure-Python reference and through the core (via the native wheel) and
  requires the same next config, decision, fired-rule marks and indicator
  measurements;
- this script writes ``autoconfig-core/golden/refit_vectors.json``: the core's
  JSON input for each case plus what the PURE PYTHON reference decided, which
  ``autoconfig-core/tests/golden.rs`` (Rust) and the TS wasm parity test replay.

Usage::

    uv run --no-sync python packages/python/goldenmatch/scripts/emit_refit_core_vectors.py
    uv run --no-sync python packages/python/goldenmatch/scripts/emit_refit_core_vectors.py --check
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import random
import sys
import zlib
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[4]
OUT = REPO / "packages/rust/extensions/autoconfig-core/golden/refit_vectors.json"
SEED = 20261217
N_GOLDEN = 80

COLS = [
    "first_name", "last_name", "email", "phone", "zip", "city",
    "title", "address", "member_id", "__title_key__", "__brand__",
]
COL_TYPES = ["text", "name", "email", "id-like", "numeric", "phone", "geo", "unknown", "date"]
WEIGHTED_SCORERS = [
    "jaro_winkler", "token_sort", "ensemble", "levenshtein", "qgram",
    "name_freq_weighted_jw", "given_name_aliased_jw", "soundex_match", "exact",
]
RULE_NAMES = [
    "low_transitivity", "cluster_giant", "no_matches", "blocking_key_swap",
    "blocking_singleton_trap", "recall_gap_suspected", "precision_anchor_threshold_raise",
]
STANDARDIZERS = ["strip", "email", "phone", "name_lower"]


def _pick(rng: random.Random, *opts: Any) -> Any:
    return rng.choice(opts)


# ── Random domain objects ───────────────────────────────────────────────────

def random_profile(rng: random.Random, cols: list[str]) -> Any:
    from goldenmatch.core.complexity_profile import (
        BlockingProfile,
        ClusterProfile,
        ComplexityProfile,
        DataProfile,
        DomainProfile,
        FieldStats,
        MatchkeyProfile,
        ScoringProfile,
        ZeroLabelConfidenceProfile,
    )

    n_rows = _pick(rng, 0, 1, 50, 400, 2000, 5000)
    data = DataProfile(
        n_rows=n_rows,
        n_cols=_pick(rng, 1, len(cols), len(cols)),
        column_types={c: rng.choice(COL_TYPES) for c in cols if rng.random() < 0.9},
        cardinality_ratio={
            c: _pick(rng, 0.0, 0.005, 0.02, 0.1, 0.3, 0.5, 0.72, 0.9, 0.95, 0.99, 1.0, rng.random())
            for c in rng.sample(cols, len(cols))
        },
        null_rate={c: _pick(rng, 0.0, 0.01, 0.04, 0.08, 0.15, 0.3, rng.random()) for c in cols if rng.random() < 0.85},
        n_full_rows=_pick(rng, None, None, 100000, 2_000_000),
    )
    per_field = {}
    for c in rng.sample(cols, rng.randint(0, min(5, len(cols)))):
        chao = rng.random() < 0.4
        per_field[c] = FieldStats(
            post_transform_cardinality_ratio=_pick(rng, 0.0, 0.2, 0.5, 0.96, 0.995, 1.0, rng.random()),
            post_transform_null_rate=0.0,
            post_transform_value_length_p50=5,
            sample_n_rows=_pick(rng, 0, 300, 3000) if chao else None,
            singleton_count=_pick(rng, 0, 100, 2900) if chao else None,
            doubleton_count=_pick(rng, 0, 3, 50) if chao else None,
        )
    n_blocks = _pick(rng, 0, 1, 3, 40, 400, 5000)
    p50 = _pick(rng, 0, 1, 2, 5, 50, 200)
    blocking = BlockingProfile(
        n_blocks=n_blocks,
        total_comparisons=_pick(rng, 0, 10, 500, 20000, 2_000_000),
        reduction_ratio=_pick(rng, 0.0, 0.3, 0.6, 0.99, 0.996, 0.9999, rng.random()),
        block_sizes_p50=p50,
        block_sizes_p99=_pick(rng, 0, p50, 10 * p50 + 1, 900, 1500, 30000),
        block_sizes_max=_pick(rng, 0, 1, 2, 50, 2000, 30000),
        singleton_block_count=_pick(rng, 0, n_blocks // 3, n_blocks),
        measured=rng.random() < 0.9,
    )
    scoring = ScoringProfile(
        n_pairs_scored=_pick(rng, 0, 10, 29, 30, 500, 5000),
        candidates_compared=_pick(rng, 0, 0, 5, 50, 900, 6000, 30000),
        candidates_counted=rng.random() < 0.7,
        dip_statistic=_pick(rng, 0.0, 0.003, 0.008, 0.015, 0.03, 0.2),
        mass_above_threshold=_pick(rng, 0.0, 0.0, 0.05, 0.12, 0.5, 0.6, 0.96, 1.0),
        mass_in_borderline=_pick(rng, 0.0, 0.1, 0.35, 0.6, 0.9),
        random_pair_above_threshold_rate=_pick(rng, None, None, 0.01, 0.07),
        admitted_fraction=_pick(rng, None, None, 0.2, 0.95),
    )
    cluster = ClusterProfile(
        n_clusters=_pick(rng, 0, 3, 40, 400, 2000, 5000),
        cluster_size_max=_pick(rng, 0, 1, 2, 9, 12, 60, 100, 700),
        transitivity_rate=_pick(rng, 1.0, 1.0, 0.95, 0.84, 0.5, 0.132, 0.141),
        oversized_cluster_count=_pick(rng, 0, 0, 2),
        bridge_edge_count=_pick(rng, 0, 30, 59),
        max_cluster_size=_pick(rng, 0, 0, 100),
    )
    domain = DomainProfile(
        confidence=_pick(rng, 0.0, 0.2, 0.9),
        derived_columns=_pick(rng, [], [], ["__brand__"]),
    )
    zl = (
        ZeroLabelConfidenceProfile(overall_confidence=_pick(rng, 0.1, 0.5, 0.9))
        if rng.random() < 0.4
        else None
    )
    if rng.random() < 0.5:
        # Quiet blocking: let the scoring / cluster / matchkey rules further
        # down DEFAULT_RULES get a turn.
        nb = max(n_rows // 2, 1)
        blocking = BlockingProfile(
            n_blocks=nb, total_comparisons=10 * nb, reduction_ratio=0.999,
            block_sizes_p50=2, block_sizes_p99=3, block_sizes_max=3,
            singleton_block_count=0,
        )
        data = dataclasses.replace(
            data, null_rate={c: v for c, v in data.null_rate.items() if v < 0.05},
        )
    return ComplexityProfile(
        data=data, domain=domain, matchkey=MatchkeyProfile(per_field=per_field),
        blocking=blocking, scoring=scoring, cluster=cluster, zero_label=zl,
    )


def _key(rng: random.Random, cols: list[str]) -> Any:
    from goldenmatch.config.schemas import BlockingKeyConfig

    return BlockingKeyConfig(
        fields=[rng.choice(cols)],
        transforms=_pick(rng, [], ["lowercase"], ["lowercase", "soundex"], ["lowercase", "first_token"], ["soundex"]),
    )


def random_config(rng: random.Random, cols: list[str]) -> Any:
    from goldenmatch.config.schemas import (
        BlockingConfig,
        ClusterConfig,
        GoldenMatchConfig,
        MatchkeyConfig,
        MatchkeyField,
        StandardizationConfig,
    )

    mks = []
    for j in range(rng.randint(0, 3)):
        kind = _pick(rng, "weighted", "weighted", "exact")
        if kind == "weighted":
            name_only = rng.random() < 0.25
            scorers = (
                ["name_freq_weighted_jw", "given_name_aliased_jw"]
                if name_only
                else WEIGHTED_SCORERS
            )
            fields = []
            for c in rng.sample(cols, rng.randint(1, min(5, len(cols)))):
                fields.append(MatchkeyField(
                    field=c, scorer=rng.choice(scorers), weight=_pick(rng, 1.0, 0.5, 2.0),
                    tf_freqs=({"smith": 0.01} if rng.random() < 0.4 else None),
                ))
            mks.append(MatchkeyConfig(
                name=f"mk{j}", type="weighted", fields=fields,
                threshold=_pick(rng, 0.5, 0.55, 0.6, 0.7, 0.75, 0.8, 0.85, 0.9, 0.93, 0.95),
            ))
        else:
            sel = rng.sample(cols, rng.randint(1, 2))
            if rng.random() < 0.25:
                sel = ["__title_key__"]
            mks.append(MatchkeyConfig(
                name=f"exact_{j}", type="exact",
                fields=[MatchkeyField(field=c) for c in sel],
            ))
    blocking = None
    drop_blocking = rng.random() < 0.1
    if True:
        strategy = _pick(rng, "static", "static", "multi_pass", "adaptive")
        keys = [_key(rng, cols) for _ in range(_pick(rng, 1, 1, 2))]
        passes = None
        if strategy == "multi_pass" or rng.random() < 0.2:
            passes = [_key(rng, cols) for _ in range(_pick(rng, 0, 1, 2, 3))]
        blocking = BlockingConfig(strategy=strategy, keys=keys, passes=passes)
    cluster = None
    r = rng.random()
    if r < 0.3:
        cluster = ClusterConfig(split_weak_bridges=True)
    elif r < 0.5:
        cluster = ClusterConfig()
    std = None
    if rng.random() < 0.3:
        std = StandardizationConfig(rules={rng.choice(cols[:6]): [rng.choice(STANDARDIZERS)]})
    cfg = GoldenMatchConfig(
        matchkeys=mks or None, blocking=blocking, cluster=cluster, standardization=std,
    )
    if blocking is not None and rng.random() < 0.05:
        # near-duplicate lock (#1082); set past validation, as the refit rules
        # only read the strategy name.
        cfg = cfg.model_copy(update={"blocking": blocking.model_copy(update={"strategy": "simhash"})})
    if drop_blocking:
        cfg = cfg.model_copy(update={"blocking": None})
    return cfg


def _stub_hits(col: str) -> int | None:
    h = zlib.crc32(col.encode())
    return None if h % 5 == 0 else h % 3


def _stub_overlap(a: str, b: str) -> float | None:
    h = zlib.crc32(f"{a}|{b}".encode())
    return None if h % 7 == 0 else (h % 100) / 100.0


def make_ctx(priors: dict, sparse: bool, n_true: int, cols: list[str] | None) -> Any:
    """An ``IndicatorContext`` whose lazy indicators are deterministic stubs
    (the real ones scan a frame; their value is host-measured either way)."""
    from goldenmatch.core.autoconfig_controller import IndicatorContext
    from goldenmatch.core.complexity_profile import SparsityVerdict

    class _StubCtx(IndicatorContext):
        def full_pop_matchkey_hits(self, blocking_col: str) -> int | None:
            key = ("full_pop_matchkey_hits", blocking_col)
            if key not in self._memo:
                self._memo[key] = _stub_hits(blocking_col)
            return self._memo[key]

        def cross_blocking_overlap(self, key_a: str, key_b: str) -> float | None:
            a, b = sorted([key_a, key_b])
            key = ("cross_blocking_overlap", a, b)
            if key not in self._memo:
                self._memo[key] = _stub_overlap(a, b)
            return self._memo[key]

    df = None
    if cols is not None:
        import pyarrow as pa

        df = pa.table({c: pa.array(["x"]) for c in cols})
    return _StubCtx(df, priors, SparsityVerdict(is_sparse=sparse, estimated_n_true_pairs=n_true))


def random_case(rng: random.Random) -> dict[str, Any]:
    """Everything needed to rebuild one (policy, profile, config, history, ctx)."""
    from goldenmatch.core.complexity_profile import ColumnPrior

    cols = rng.sample(COLS, rng.randint(3, len(COLS)))
    profile = random_profile(rng, cols)
    config = random_config(rng, cols)
    prior_entries = []
    for _ in range(_pick(rng, 0, 0, 1, 2, 3)):
        d = None
        if rng.random() < 0.7:
            name = rng.choice(RULE_NAMES)
            d = {
                "rule_name": name,
                "rationale": "earlier",
                "predicts": _pick(rng, None, "cluster.transitivity_rate", "cluster.bridge_edge_count", "cluster.cluster_size_max"),
                "predicts_direction": _pick(rng, "up", "down"),
            }
        prior_entries.append({"profile": random_profile(rng, cols), "decision": d})
    ctx = None
    if rng.random() < 0.75:
        ctx = {
            "priors": {
                c: ColumnPrior(
                    identity_score=_pick(rng, 0.1, 0.65, 0.72, 0.78, 0.85, 0.95),
                    corruption_score=_pick(rng, 0.0, 0.3, 0.5, 0.9),
                )
                for c in cols if rng.random() < 0.7
            },
            "sparse": rng.random() < 0.3,
            "n_true": _pick(rng, 0, 12, 49),
            "cols": cols,  # the controller always builds ctx over its sample frame
            "fired": ["rule_sparse_match_expand"] if rng.random() < 0.15 else [],
        }
    r = rng.random()
    if r < 0.08:
        profile, config, ctx = _anchor_shape(rng, cols, profile, ctx)
    elif r < 0.14:
        profile, config = _probabilistic_shape(rng, cols, profile)
    return {
        "cols": cols, "profile": profile, "config": config,
        "prior_entries": prior_entries, "ctx": ctx,
        "oscillate": rng.random() < 0.25,
    }


def _anchor_shape(rng: random.Random, cols: list[str], profile: Any, ctx: Any) -> tuple[Any, Any, Any]:
    """The #1319 over-merge shape `rule_precision_anchor_threshold_raise`
    answers: a name-only weighted matchkey with live `tf_freqs`, a strong-id
    exact anchor, everything matching, and the rules ahead of it quiet. Too
    narrow for the uniform sampler to hit by chance."""
    from goldenmatch.config.schemas import (
        BlockingConfig,
        BlockingKeyConfig,
        GoldenMatchConfig,
        MatchkeyConfig,
        MatchkeyField,
    )
    from goldenmatch.core.complexity_profile import (
        BlockingProfile,
        ClusterProfile,
        ColumnPrior,
        MatchkeyProfile,
        ScoringProfile,
    )

    names, anchor = cols[:2], cols[-1]
    config = GoldenMatchConfig(
        matchkeys=[
            MatchkeyConfig(name="names", type="weighted", threshold=_pick(rng, 0.8, 0.85), fields=[
                MatchkeyField(
                    field=c, scorer=rng.choice(["name_freq_weighted_jw", "given_name_aliased_jw"]),
                    weight=1.0, tf_freqs={"smith": 0.01} if i == 0 else None,
                ) for i, c in enumerate(names)
            ]),
            MatchkeyConfig(name="exact_anchor", type="exact", fields=[MatchkeyField(field=anchor)]),
        ],
        blocking=BlockingConfig(strategy="static", keys=[BlockingKeyConfig(fields=[names[0]], transforms=["soundex"])]),
    )
    n = profile.data.n_rows or 400
    profile = dataclasses.replace(
        profile,
        data=dataclasses.replace(profile.data, n_rows=n, null_rate={}),
        matchkey=MatchkeyProfile(per_field={}),
        blocking=BlockingProfile(
            n_blocks=n // 2 or 1, total_comparisons=n * 5, reduction_ratio=0.999,
            block_sizes_p50=2, block_sizes_p99=3, block_sizes_max=3,
        ),
        scoring=ScoringProfile(
            n_pairs_scored=500, candidates_compared=n * 2, candidates_counted=True,
            dip_statistic=0.003, mass_above_threshold=_pick(rng, 0.96, 1.0),
            mass_in_borderline=0.1,
        ),
        cluster=ClusterProfile(
            n_clusters=40, cluster_size_max=_pick(rng, 2, 60), transitivity_rate=1.0,
            max_cluster_size=_pick(rng, 0, 100),
        ),
    )
    ctx = {
        "priors": {anchor: ColumnPrior(identity_score=_pick(rng, 0.7, 0.8, 0.95), corruption_score=0.0)},
        "sparse": False, "n_true": 0, "cols": cols, "fired": [],
    }
    return profile, config, ctx


def _probabilistic_shape(rng: random.Random, cols: list[str], profile: Any) -> tuple[Any, Any]:
    """#491's trigger: a wide fuzzy-only weighted matchkey, no exact anchor,
    recall-limited scoring. Half the time a field repeats, which the
    probabilistic validator refuses -- the host-refusal round-trip."""
    from goldenmatch.config.schemas import (
        BlockingConfig,
        BlockingKeyConfig,
        GoldenMatchConfig,
        MatchkeyConfig,
        MatchkeyField,
    )
    from goldenmatch.core.complexity_profile import (
        BlockingProfile,
        ClusterProfile,
        MatchkeyProfile,
        ScoringProfile,
    )

    fields = [c for c in cols[:4]]
    if len(fields) < 3:
        fields = (fields * 3)[:3]
    if rng.random() < 0.5:
        fields = fields + [fields[0]]
    config = GoldenMatchConfig(
        matchkeys=[MatchkeyConfig(name="fuzzy", type="weighted", threshold=0.8, fields=[
            MatchkeyField(field=c, scorer=rng.choice(["jaro_winkler", "token_sort", "levenshtein"]), weight=1.0)
            for c in fields
        ])],
        blocking=BlockingConfig(strategy="static", keys=[BlockingKeyConfig(fields=[cols[0]], transforms=["lowercase"])]),
    )
    n = profile.data.n_rows or 400
    profile = dataclasses.replace(
        profile,
        data=dataclasses.replace(profile.data, n_rows=n, null_rate={}),
        matchkey=MatchkeyProfile(per_field={}),
        blocking=BlockingProfile(
            n_blocks=n // 2 or 1, total_comparisons=n * 5, reduction_ratio=0.999,
            block_sizes_p50=2, block_sizes_p99=3, block_sizes_max=3,
        ),
        scoring=ScoringProfile(
            n_pairs_scored=500, candidates_compared=n * 2, candidates_counted=True,
            dip_statistic=0.015, mass_above_threshold=0.05, mass_in_borderline=0.5,
        ),
        cluster=ClusterProfile(n_clusters=40, cluster_size_max=2, transitivity_rate=1.0),
    )
    return profile, config


def build(case: dict[str, Any]) -> tuple[Any, Any, Any, Any, Any]:
    """Fresh (policy, profile, config, history, ctx) for one run."""
    from goldenmatch.core.autoconfig_history import HistoryEntry, PolicyDecision, RunHistory
    from goldenmatch.core.autoconfig_policy import HeuristicRefitPolicy

    history = RunHistory()
    for i, pe in enumerate(case["prior_entries"]):
        d = pe["decision"]
        history.entries.append(HistoryEntry(
            iteration=i, config=case["config"], profile=pe["profile"],
            decision=PolicyDecision(
                rule_name=d["rule_name"], rationale=d["rationale"], config_diff={},
                predicts=d["predicts"], predicts_direction=d["predicts_direction"],
            ) if d else None,
            error=None, wall_clock_ms=0,
        ))
    history.entries.append(HistoryEntry(
        iteration=len(case["prior_entries"]), config=case["config"],
        profile=case["profile"], decision=None, error=None, wall_clock_ms=0,
    ))
    ctx = None
    if case["ctx"] is not None:
        c = case["ctx"]
        ctx = make_ctx(c["priors"], c["sparse"], c["n_true"], c["cols"])
        for f in c["fired"]:
            ctx.mark_fired(f)
    return HeuristicRefitPolicy(), case["profile"], case["config"], history, ctx


def run_pure(case: dict[str, Any], last_fire: tuple[str, str] | None = None) -> dict[str, Any]:
    """The pure-Python reference's observable outcome."""
    from goldenmatch.core import autoconfig_refit_core as arc

    policy, profile, config, history, ctx = build(case)
    policy._last_fire = last_fire
    saved = arc._kernel
    arc._kernel = lambda _s: None  # type: ignore[assignment]
    try:
        new = policy.propose(profile, config, history, ctx=ctx)
    finally:
        arc._kernel = saved  # type: ignore[assignment]
    return observe(new, policy, history, ctx)


def observe(new: Any, policy: Any, history: Any, ctx: Any) -> dict[str, Any]:
    d = history.entries[-1].decision
    return {
        "config": None if new is None else new.model_dump(mode="json"),
        "decision": None if d is None else {
            "rule_name": d.rule_name, "rationale": d.rationale,
            "config_diff": json.loads(json.dumps(d.config_diff)),
            "expand_sample": d.expand_sample, "targets": list(d.targets),
            "predicts": d.predicts, "predicts_direction": d.predicts_direction,
        },
        "last_fire": list(policy._last_fire) if policy._last_fire else None,
        "fired": sorted(ctx._fired) if ctx is not None else None,
        "measured": sorted(map(list, ctx._memo)) if ctx is not None else None,
    }


def core_input(case: dict[str, Any], last_fire: tuple[str, str] | None) -> dict[str, Any]:
    """The core's ``RefitInput`` for a case, with every lazy indicator the
    stubs could answer already measured (so a replay never needs a round-trip)."""
    from goldenmatch.core import autoconfig_refit_core as arc

    _policy, profile, config, history, ctx = build(case)
    measured: dict[str, Any] = {"full_pop_matchkey_hits": {}, "cross_blocking_overlap": []}
    if ctx is not None and case["ctx"]["cols"] is not None:
        allc = sorted(set(case["cols"]))
        measured["full_pop_matchkey_hits"] = {c: _stub_hits(c) for c in allc}
        measured["cross_blocking_overlap"] = [
            {"a": a, "b": b, "value": _stub_overlap(a, b)}
            for i, a in enumerate(allc) for b in allc[i + 1:]
        ]
    elif ctx is not None:
        measured["full_pop_matchkey_hits"] = {c: _stub_hits(c) for c in case["cols"]}
    return {
        "profile": arc.profile_dict(profile),
        "config": arc.config_dict(config),
        "blocking_key_defaults": arc._blocking_key_defaults(),
        "history": [
            {"profile": arc.profile_dict(e.profile), "decision": arc._decision_dict(e.decision)}
            for e in history.entries
        ],
        "ctx": arc._ctx_dict(ctx, measured),
        "last_fire": list(last_fire) if last_fire else None,
        "skip_rules": [],
    }


def _has_refused_swap(config: Any) -> bool:
    from goldenmatch.core.config_edits import MatchkeyTypeSwap

    return any(
        mk.type == "weighted"
        and MatchkeyTypeSwap(matchkey=mk.name, target_type="probabilistic").apply(config) is None
        for mk in config.matchkeys or []
    )


def golden_vectors(n: int = N_GOLDEN) -> list[dict[str, Any]]:
    rng = random.Random(SEED)
    out = []
    while len(out) < n:
        case = random_case(rng)
        first = run_pure(case)
        last_fire = None
        if case["oscillate"] and first["last_fire"]:
            last_fire = tuple(first["last_fire"])
        pure = run_pure(case, last_fire) if last_fire else first
        # A refused type swap is a host-model fact the replay cannot know;
        # keep those cases in the Python parity test only.
        if _has_refused_swap(case["config"]):
            continue
        d = pure["decision"]
        expected: dict[str, Any] = {"kind": "satisfied"} if d is None else {
            "kind": "propose", **{k: d[k] for k in (
                "rule_name", "rationale", "config_diff", "expand_sample",
                "targets", "predicts", "predicts_direction",
            )},
        }
        pre = set(case["ctx"]["fired"]) if case["ctx"] else set()
        expected["mark_fired"] = sorted(set(pure["fired"] or []) - pre)
        out.append({"input": core_input(case, last_fire), "expected": expected})
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    os.environ["GOLDENMATCH_NATIVE"] = "0"
    import warnings

    warnings.simplefilter("ignore")
    vectors = golden_vectors()
    # One compact case per line: diffs stay per-case, the file stays small.
    lines = [json.dumps(v, separators=(",", ":")) for v in vectors]
    body = ",\n".join(lines)
    text = '{"seed":' + str(SEED) + ',"cases":[\n' + body + "\n]}\n"
    if args.check:
        if not OUT.exists() or OUT.read_text() != text:
            print(f"{OUT} is stale; re-run without --check", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text)
    kinds: dict[str, int] = {}
    for v in vectors:
        k = v["expected"].get("rule_name", "satisfied")
        kinds[k] = kinds.get(k, 0) + 1
    print(f"wrote {len(vectors)} vectors to {OUT}")
    for k, c in sorted(kinds.items(), key=lambda kv: -kv[1]):
        print(f"  {c:4d}  {k}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "build", "core_input", "golden_vectors", "make_ctx", "observe",
    "random_case", "run_pure",
]
