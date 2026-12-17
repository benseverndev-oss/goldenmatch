"""Default rule table for HeuristicRefitPolicy.

Each rule is a pure function:
    (ComplexityProfile, GoldenMatchConfig, RunHistory)
        → tuple[GoldenMatchConfig, PolicyDecision] | None

Spec: docs/superpowers/specs/2026-05-06-autoconfig-introspective-controller-design.md
      §HeuristicRefitPolicy rule table (v1).
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

logger = logging.getLogger(__name__)

from goldenmatch.config.schemas import (
    BlockingKeyConfig,
    GoldenMatchConfig,
    MatchkeyConfig,
)
from goldenmatch.core.autoconfig_history import (
    PolicyDecision,
    RunHistory,
    rule_effect_was_negative,
)
from goldenmatch.core.complexity_profile import ComplexityProfile

if TYPE_CHECKING:
    from goldenmatch.core.autoconfig_controller import IndicatorContext


#: A rule callable. Bound so `targets` returns the SAME type it was given.
_RuleFn = TypeVar("_RuleFn", bound=Callable[..., Any])


def targets(*reasons: str) -> Callable[[_RuleFn], _RuleFn]:
    """Declare which RED conditions this rule answers.

    Reasons come from `complexity_profile.RED_REASONS`. The point is coverage,
    not documentation: `tests/test_rule_action_coverage.py` asserts every
    reachable RED condition is claimed by at least one rule, so a new RED branch
    with no action fails CI rather than producing a verdict the controller can
    only report -- the shape #2717 hit three times.

    Annotates in place and returns the SAME function object. It must not wrap:
    `DEFAULT_RULES` holds function references and the policy compares identity.
    """

    def _decorate(fn: _RuleFn) -> _RuleFn:
        fn.targets = reasons  # type: ignore[attr-defined]
        return fn

    return _decorate


def _first_weighted_mk(cfg: GoldenMatchConfig) -> MatchkeyConfig | None:
    for mk in cfg.matchkeys or []:
        if mk.type == "weighted":
            return mk
    return None


def _is_derived(field_name: str) -> bool:
    """Return True if field_name is an auto-generated derived column (prefixed with __)."""
    return field_name.startswith("__")


def _existing_blocking_fields(cfg: GoldenMatchConfig) -> set[str]:
    if cfg.blocking is None:
        return set()
    fields: set[str] = set()
    for k in (cfg.blocking.keys or []):
        for f in (k.fields or []):
            fields.add(f)
    for k in (cfg.blocking.passes or []):
        for f in (k.fields or []):
            fields.add(f)
    return fields


# ============================================================
# v1.10 rule helpers — produce candidate configs for indicator-aware rules
# ============================================================

_THRESHOLD_FLOOR = 0.5

_DEFAULT_NORMALIZE_RULES = {
    "email": ["email", "strip"],
    "phone": ["phone"],
    "first_name": ["strip", "name_lower"],
    "last_name": ["strip", "name_lower"],
}


def _with_lower_threshold(cfg: GoldenMatchConfig, delta: float = 0.05) -> tuple[GoldenMatchConfig, str]:
    """Return (new_config, rationale) lowering matchkey threshold by delta.
    Returns (cfg, "") if floor reached or no threshold set."""
    matchkeys = cfg.get_matchkeys()
    if not matchkeys:
        return cfg, ""
    primary = matchkeys[0]
    if primary.threshold is None:
        return cfg, ""
    new_threshold = round(primary.threshold - delta, 2)
    if new_threshold < _THRESHOLD_FLOOR:
        return cfg, ""
    new_mk = primary.model_copy(update={"threshold": new_threshold})
    new_matchkeys = [new_mk] + matchkeys[1:]
    new_cfg = cfg.model_copy(update={"matchkeys": new_matchkeys})
    return new_cfg, f"lowered threshold to {new_threshold}"


def _with_normalize_standardization(cfg: GoldenMatchConfig, col: str) -> tuple[GoldenMatchConfig, str]:
    """Return (new_config, rationale) adding normalize-standardization on col.
    Returns (cfg, "") if rule already exists for that column."""
    from goldenmatch.config.schemas import StandardizationConfig
    rules_dict = (
        dict(cfg.standardization.rules) if cfg.standardization else {}
    )
    if col in rules_dict:
        return cfg, ""
    new_rule = _DEFAULT_NORMALIZE_RULES.get(col, ["strip"])
    rules_dict[col] = new_rule
    new_std = StandardizationConfig(rules=rules_dict)
    new_cfg = cfg.model_copy(update={"standardization": new_std})
    return new_cfg, f"added normalize_standardization({col}={new_rule})"


def _with_multi_pass(cfg: GoldenMatchConfig, additional_key: BlockingKeyConfig) -> tuple[GoldenMatchConfig, str]:
    """Return (new_config, rationale) adding a multi-pass blocking key."""
    blocking = cfg.blocking
    assert blocking is not None, "callers gate on cfg.blocking before invoking"
    existing_keys = list(blocking.keys)
    if any(k.fields == additional_key.fields for k in existing_keys):
        return cfg, ""
    new_keys = existing_keys + [additional_key]
    new_blocking = blocking.model_copy(update={
        "strategy": "multi_pass",
        "keys": new_keys,
        "passes": new_keys,
    })
    new_cfg = cfg.model_copy(update={"blocking": new_blocking})
    return new_cfg, f"added multi_pass({additional_key.fields})"


def _orthogonal_key(cfg: GoldenMatchConfig, df_columns: list[str]) -> BlockingKeyConfig | None:
    """Pick an orthogonal blocking key from remaining columns.
    Returns None if no candidate exists."""
    used_cols: set[str] = set()
    assert cfg.blocking is not None, "callers gate on cfg.blocking before invoking"
    for k in cfg.blocking.keys:
        used_cols.update(k.fields)
    candidates = [
        c for c in df_columns
        if c not in used_cols and not c.startswith("__")
    ]
    if not candidates:
        return None
    return BlockingKeyConfig(fields=[candidates[0]], transforms=["lowercase"])


def _near_dup_locked(config: GoldenMatchConfig) -> bool:
    """True when blocking is a near-duplicate strategy the controller must not
    swap away (#1082).

    The text-corpus auto-enable path (``_is_text_corpus`` →
    ``strategy="lsh"``) and the Phase-B SimHash path both pick a blocking
    strategy purpose-built for free-text near-duplicate detection. The generic
    blocking-refit rules reason about structured keys (singleton traps,
    oversized buckets, key swaps) and would wrongly rewrite these strategies
    into a name/identifier compound. Every blocking-rewrite rule guards on this
    first.
    """
    b = getattr(config, "blocking", None)
    return b is not None and b.strategy in ("lsh", "simhash")


def _blocking_recovery_target(
    mk: MatchkeyConfig, profile: ComplexityProfile
) -> tuple[str, list[str]] | None:
    """Pick the blocking-recovery key for the text-field rules.

    ``first_token`` (the DBLP-ACM lesson) is right for TEXT corpora: titles
    sharing a first word co-block. For NAME columns it is recall-blind --
    equality on the first token still splits typo variants
    ("michael"/"micheal"), the exact population fuzzy matching exists for; it
    RED-looped zero-config on person data for two months (the 2026-07-10
    bench regression: iterations bounced between identifier blocking with
    ZERO candidates and token-name blocking with mass_above_threshold=1.0 --
    two RED shapes with no lever proposing the canonical middle).

    Names get the repo-canonical phonetic block: ``soundex`` on the SURNAME
    when one is present (the same key the differential harness's known-good
    deterministic config and the compound builder's pass-3 recall net use --
    surnames spread across soundex codes; given names are too concentrated),
    else soundex on the first name-class field.

    Name detection uses ``_classify_by_name`` (column-NAME classification,
    consistent with the rest of autoconfig) -- NOT
    ``profile.data.column_types``, whose coarse map labels person-name
    columns plain ``text``.
    """
    from goldenmatch.core.autoconfig import _classify_by_name

    text_fallback: str | None = None
    name_fields: list[str] = []
    for f in mk.fields or []:
        if f.field is None:
            continue
        if _classify_by_name(f.field) == "name":
            name_fields.append(f.field)
        elif text_fallback is None:
            col_type = profile.data.column_types.get(f.field, "unknown")
            if col_type in ("text", "name"):
                text_fallback = f.field
    if name_fields:
        surname = next(
            (n for n in name_fields if "last" in n.lower() or "surname" in n.lower()),
            None,
        )
        return (surname or name_fields[0], ["lowercase", "soundex"])
    if text_fallback is not None:
        return (text_fallback, ["lowercase", "first_token"])
    return None


@targets("scoring_no_candidates")
def rule_blocking_singleton_trap(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Fires when blocking produced blocks but the scorer saw zero candidate
    pairs to compare.  This covers two related pathologies:

    1. Classic singleton trap: every block has exactly one record, so there
       are no within-block pairs to compare.
    2. Cross-source isolation (match mode): blocks were formed but no block
       contains records from both target and reference, so the scorer again
       sees zero candidates.

    The primary signal is ``candidates_compared == 0`` with ``n_blocks > 0``.
    The old ``singleton_block_count / n_blocks > 0.5`` guard is intentionally
    dropped — DBLP-ACM has very few singletons yet still falls into the trap.

    Action: switch to ``first_token`` on the dominant text field of the
    first weighted matchkey, producing coarser blocks that are more likely
    to contain matching cross-source pairs.
    """
    if _near_dup_locked(current):
        return None
    bp = profile.blocking
    sp = profile.scoring
    # This rule's whole premise is "the scorer saw zero candidate pairs", and
    # its action COARSENS blocking. Firing it on a healthy shape is the
    # expensive direction, so it abstains unless the count is real (#2639).
    #
    # `candidates_compared` is 0 whenever scoring skipped its count loop, which
    # it does above 10,000 blocks -- so before this guard, EVERY fine-grained
    # shape looked like the trap. biblio@100k scored 1,493,182 pairs with 99.99%
    # of the mass above threshold and was still eligible to have its blocking
    # coarsened to `first_token`.
    if not sp.candidates_counted:
        return None
    # If candidates were actually compared, this is not the singleton trap.
    if sp.candidates_compared > 0:
        return None
    if bp.n_blocks == 0:
        return None

    if current.blocking is None:
        return None

    # Target field: first text field in the first weighted matchkey
    mk = _first_weighted_mk(current)
    if mk is None:
        return None
    target = _blocking_recovery_target(mk, profile)
    if target is None:
        return None
    target_field, transforms = target
    new_blocking = current.blocking.model_copy(update={
        "strategy": "static",
        "keys": [BlockingKeyConfig(
            fields=[target_field],
            transforms=transforms,
        )],
    })
    new_cfg = current.model_copy(update={"blocking": new_blocking})
    decision = PolicyDecision(
        rule_name="blocking_singleton_trap",
        rationale=(
            f"candidates_compared=0 with n_blocks={bp.n_blocks}; "
            f"singletons={bp.singleton_block_count}/{bp.n_blocks} "
            f"({bp.singleton_block_count / bp.n_blocks:.0%}); "
            f"switching blocking to {transforms[-1]}({target_field!r})"
        ),
        config_diff={
            "blocking.keys[0].fields": [target_field],
            "blocking.keys[0].transforms": transforms,
        },
    )
    return new_cfg, decision


@targets("blocking_skewed", "blocking_too_coarse")
def rule_blocking_too_coarse(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    if _near_dup_locked(current):
        return None
    bp = profile.blocking
    n_rows = profile.data.n_rows
    if bp.n_blocks == 0 or n_rows == 0:
        return None
    avg = n_rows / bp.n_blocks
    if bp.block_sizes_p99 <= 10 * avg:
        return None
    if current.blocking is None:
        return None
    used = _existing_blocking_fields(current)
    candidates = [
        col for col, ratio in profile.data.cardinality_ratio.items()
        if 0.01 <= ratio <= 0.95 and col not in used
    ]
    if not candidates:
        return None
    new_col = candidates[0]
    new_blocking = current.blocking.model_copy(update={
        "keys": [BlockingKeyConfig(fields=[new_col], transforms=["lowercase"])],
    })
    new_cfg = current.model_copy(update={"blocking": new_blocking})
    decision = PolicyDecision(
        rule_name="blocking_too_coarse",
        rationale=f"block_sizes_p99={bp.block_sizes_p99} > 10 * avg ({10*avg:.0f}); "
                  f"trying more selective key '{new_col}' (cardinality "
                  f"{profile.data.cardinality_ratio[new_col]:.2f})",
        config_diff={"blocking.keys[0].fields": [new_col]},
    )
    return new_cfg, decision


@targets("scoring_unimodal")
def rule_unimodal_scoring(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    sp = profile.scoring
    if sp.dip_statistic >= 0.01 or sp.n_pairs_scored == 0:
        return None
    mk = _first_weighted_mk(current)
    if mk is None:
        return None
    # Pick highest-cardinality matchkey field that exists in the matchkey
    field_names = {f.field for f in mk.fields or []}
    sorted_fields = sorted(
        ((name, fs.post_transform_cardinality_ratio)
         for name, fs in profile.matchkey.per_field.items()
         if name in field_names),
        key=lambda kv: -kv[1],
    )
    if not sorted_fields:
        return None
    target_field = sorted_fields[0][0]
    new_fields = []
    changed = False
    for f in mk.fields:
        if f.field == target_field and f.scorer != "ensemble":
            new_fields.append(f.model_copy(update={"scorer": "ensemble"}))
            changed = True
        else:
            new_fields.append(f)
    if not changed:
        return None
    new_mk = mk.model_copy(update={"fields": new_fields})
    new_matchkeys = [new_mk if m is mk else m for m in (current.matchkeys or [])]
    new_cfg = current.model_copy(update={"matchkeys": new_matchkeys})
    decision = PolicyDecision(
        rule_name="unimodal_scoring",
        rationale=f"dip_statistic={sp.dip_statistic:.4f} < 0.01; "
                  f"swapping scorer on '{target_field}' to ensemble",
        config_diff={f"matchkeys[].fields[{target_field}].scorer": "ensemble"},
    )
    return new_cfg, decision


@targets("blocking_too_coarse")
def rule_low_reduction_ratio(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    if _near_dup_locked(current):
        return None
    bp = profile.blocking
    if bp.n_blocks == 0:
        # Nothing measured yet. `reduction_ratio` defaults to 0.0, so without
        # this the rule reads an UNMEASURED profile as "reduction ratio is
        # zero", fires on iteration 0 before any pipeline run exists, and
        # rewrites blocking on evidence that was never collected. Measured on
        # person@100K the real ratio is 0.999077 -- the rule should never fire
        # on this dataset at all, and every run of it was acting on the default.
        return None
    if bp.reduction_ratio >= 0.5:
        return None
    if current.blocking is None or not current.blocking.keys:
        return None
    text_cols = [
        col for col, ctype in profile.data.column_types.items()
        if ctype in ("text", "name")
    ]
    if not text_cols:
        return None
    used = _existing_blocking_fields(current)
    soundex_candidate = next((c for c in text_cols if c not in used), text_cols[0])
    # The plan to augment is `passes` when the config carries one, and `keys`
    # only for the keys-driven strategies. Reading `keys` unconditionally made
    # this rule DELETE the plan it meant to add to: auto-config emits eight
    # passes for person@100K while `keys` holds just the primary
    # `[city, first_name]`, so the update below rebuilt `passes` as
    # "[city, first_name] + soundex" and silently dropped the other seven.
    #
    # Measured cost, person @ 100K, same fixture (run 32084546976):
    #
    #     lane                     scored pairs  pairwise P       R      F1
    #     gm_probabilistic_shipped      142,933      0.9992  0.9949  0.9970
    #     gm_zeroconfig                  11,319      1.0000  0.4684  0.6380
    #
    # Precision 1.0000 at recall 0.4684 is the tell: a dropped pass removes
    # candidates and never adds them, so the loss is recall-only and no
    # threshold can recover a pair that was never proposed. The rule fires
    # BECAUSE the reduction ratio is low (too many comparisons) and then removes
    # 75% of the blocking plan -- which does cut comparisons, true ones included.
    #
    # Same keys-vs-passes hazard `_carries_own_blocking_plan` (#2488) was added
    # for: "`not blocking.keys` ... is only correct for the keys-driven
    # strategies".
    # resolved_keys() dispatches on strategy instead of unconditionally
    # preferring `passes` -- the exact keys-vs-passes hazard the comment
    # above already names, still present in this unconditional-or form.
    existing = current.blocking.resolved_keys()
    new_pass = BlockingKeyConfig(fields=[soundex_candidate], transforms=["soundex"])
    new_blocking = current.blocking.model_copy(update={
        "strategy": "multi_pass",
        "passes": existing + [new_pass],
    })
    new_cfg = current.model_copy(update={"blocking": new_blocking})
    decision = PolicyDecision(
        rule_name="low_reduction_ratio",
        rationale=f"reduction_ratio={bp.reduction_ratio:.2f} < 0.5; "
                  f"adding soundex pass on '{soundex_candidate}'",
        config_diff={"blocking.strategy": "multi_pass"},
    )
    return new_cfg, decision


#: How much transitivity must have risen since this rule's own last nudge for
#: the nudge to count as working. `transitivity_rate` samples up to 1000
#: triples, and measured run-to-run drift on an unchanged config is
#: ~0.003-0.005, so a move inside that band is noise, not evidence.
_TRANSITIVITY_PROGRESS_MARGIN = 0.01


#: Above this share of the frame, one cluster is a collapse rather than a merge.
#: Mirrors the bar `ClusterProfile.red_reason` uses to raise `cluster_giant`.
_GIANT_CLUSTER_FRACTION = 0.1
#: Threshold-raise step for `rule_cluster_giant`, as a band rather than a
#: constant. The step scales with HOW FAR over the saturation bar the run sits,
#: because a flat step is wasted motion against a large gap.
#:
#: Measured: Abt-Buy dedupe commits threshold 0.70 while its optimum is >=0.95
#: (F1 0.4059 vs 0.1361, docs/measurements/). At +0.05 per firing that is five
#: iterations -- and the rule spends its first firings offering splitting, so
#: against a 4-iteration budget it lands ONE raise and stops at 0.75.
#:
#: Scaling by saturation is self-limiting in the right direction: a run pinned
#: at the cap (ratio 1.0) is badly over-merged and takes the full step, while
#: one just over the bar (ratio 0.5) takes the old 0.05. On Amazon-Google, whose
#: optimum is 0.75 rather than 0.95, saturation is lower and the step is
#: correspondingly smaller -- so the same rule does not overshoot a lane that
#: needs to travel less far.
_GIANT_THRESHOLD_STEP = 0.05
_GIANT_THRESHOLD_STEP_MAX = 0.20
_GIANT_THRESHOLD_CEILING = 0.95


def _giant_threshold_step(cp: Any) -> float:
    """Step size scaled across the firing band [saturation bar, 1.0].

    Falls back to the flat minimum when the cap was never recorded (older
    profiles, and the linkage lanes that emit no cluster profile) rather than
    inventing a severity from a signal nobody measured.
    """
    from goldenmatch.core.complexity_profile import _CAP_SATURATION_FRACTION

    cap = getattr(cp, "max_cluster_size", 0) or 0
    if cap <= 0:
        return _GIANT_THRESHOLD_STEP
    span = 1.0 - _CAP_SATURATION_FRACTION
    if span <= 0:
        return _GIANT_THRESHOLD_STEP
    ratio = cp.cluster_size_max / cap
    frac = max(0.0, min(1.0, (ratio - _CAP_SATURATION_FRACTION) / span))
    return _GIANT_THRESHOLD_STEP + frac * (
        _GIANT_THRESHOLD_STEP_MAX - _GIANT_THRESHOLD_STEP
    )


@targets("cluster_giant")
def rule_cluster_giant(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory,
    ctx: IndicatorContext | None = None,
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Answer `ClusterProfile.red_reason() == "cluster_giant"`.

    Before this, `rule_low_transitivity` was the ONLY rule reading
    `profile.cluster`, and it returns None unless `transitivity_rate < 0.85`.
    So a run where one cluster swallowed 10%+ of the data, with healthy
    transitivity, produced no proposal at all: the controller reported RED and
    had nothing to do about it.

    Splitting is offered FIRST because it targets the pathology -- a giant
    cluster is usually distinct entities chained through weak bridges, which is
    exactly what `core/transitive_consistency.py` cuts. Raising the threshold is
    the blunt fallback: it also drops true pairs, so it only runs once splitting
    is already on and the cluster is still giant.

    Offered ALONE, never both at once. Two changes in one iteration make the
    next profile unattributable, which is the failure `rule_low_transitivity`
    spent four iterations demonstrating (#2717).
    """
    n_rows = profile.data.n_rows
    cp = profile.cluster
    # Gate on `red_reason` itself rather than re-deriving its condition. This
    # rule previously kept its own copy of the `_GIANT_CLUSTER_FRACTION * n_rows`
    # test, and when that bar was found unreachable and fixed on the profile
    # (#2750), the private copy stayed dead -- so `red_reason` reported
    # `cluster_giant` on every Abt-Buy iteration while this rule, its only actor,
    # returned None and `rule_low_transitivity` walked the threshold DOWN instead.
    # Duplicating the condition is exactly the drift `red_reason` exists to stop.
    # n_rows <= 0 is `data_empty`'s business.
    if n_rows <= 0 or cp.red_reason(n_rows) != "cluster_giant":
        return None

    # SPECIFIC BEATS GENERAL. `rule_precision_anchor_threshold_raise` is tuned
    # for one over-merge shape (name-only weighted matchkey, #1319) and raises to
    # a calibrated 0.9. This rule is the generic answer to `cluster_giant` and
    # sits at position 11b, well ahead of it at 17 -- so once the step scaled
    # with saturation, this rule reached the 0.95 ceiling first and the specific
    # one could never fire. Its own sensitivity test caught exactly that:
    # "threshold reached 0.95 WITHOUT the rule -- the integration test above is
    # not sensitive to the rule".
    #
    # Making another rule unreachable is the defect this whole change set exists
    # to fix (#2750), so defer instead. Reordering is not an option: moving this
    # rule after position 17 puts `rule_low_transitivity` (12) back in front of
    # it, restoring the shadowing that made it walk the threshold DOWN.
    if precision_anchor_would_fire(current, profile, ctx):
        return None

    from goldenmatch.config.schemas import ClusterConfig

    cluster_cfg = getattr(current, "cluster", None)
    if cluster_cfg is None or not getattr(cluster_cfg, "split_weak_bridges", False):
        new_cluster = (
            ClusterConfig(split_weak_bridges=True)
            if cluster_cfg is None
            else cluster_cfg.model_copy(update={"split_weak_bridges": True})
        )
        return current.model_copy(update={"cluster": new_cluster}), PolicyDecision(
            rule_name="cluster_giant",
            # Splitting removes BRIDGES; it does not reliably raise transitivity.
            # Measured on Abt-Buy with the profile emitted after the split:
            # bridge_edge_count 59 -> 30 while transitivity_rate moved
            # 0.132 -> 0.141, barely outside the triple sampler's ~0.003-0.005
            # noise band. Predicting transitivity for THIS action reads noise;
            # predicting bridges reads the effect.
            predicts="cluster.bridge_edge_count",
            predicts_direction="down",
            rationale=(
                f"largest cluster {cp.cluster_size_max} is over "
                f"{_GIANT_CLUSTER_FRACTION:.0%} of {n_rows} rows; splitting "
                f"clusters held together by a weak transitive bridge"
            ),
            config_diff={"cluster.split_weak_bridges": True},
        )

    mk = _first_weighted_mk(current)
    if mk is None or mk.threshold is None:
        return None
    _step = _giant_threshold_step(cp)
    new_threshold = min(_GIANT_THRESHOLD_CEILING, mk.threshold + _step)
    if new_threshold == mk.threshold:
        return None
    new_mk = mk.model_copy(update={"threshold": new_threshold})
    new_cfg = current.model_copy(update={
        "matchkeys": [new_mk if m is mk else m for m in (current.matchkeys or [])]
    })
    return new_cfg, PolicyDecision(
        rule_name="cluster_giant",
        # Raising the threshold here is meant to SHRINK the giant cluster --
        # splitting is already on by the time this branch runs, so bridges are
        # not what this action moves.
        predicts="cluster.cluster_size_max",
        predicts_direction="down",
        rationale=(
            f"largest cluster {cp.cluster_size_max} still over "
            f"{_GIANT_CLUSTER_FRACTION:.0%} of {n_rows} rows with splitting on; "
            f"raising threshold {mk.threshold:.2f} -> {new_threshold:.2f} "
            f"(step {_step:.3f}, saturation "
            f"{(cp.cluster_size_max / cp.max_cluster_size) if cp.max_cluster_size else 0.0:.2f})"
        ),
        config_diff={"matchkeys[0].threshold": new_threshold},
    )


@targets("cluster_low_transitivity")
def rule_low_transitivity(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    cp = profile.cluster
    if cp.transitivity_rate >= 0.85 or cp.n_clusters == 0:
        return None

    # Don't re-apply a nudge this run's own history shows is inert. Measured on
    # Abt-Buy (#2717): the rule fired on EVERY iteration, walking the threshold
    # 0.70 -> 0.50 (its floor) while transitivity fell monotonically
    # 0.200 -> 0.138 and the scored-pair count rose 4232 -> 4565. The run then
    # exhausted its budget and committed v0 regardless, so all four iterations
    # were discarded -- `budget_iterations` on a tracked benchmark, spent
    # entirely on a lever that cannot move its own signal.
    #
    # Reversing the direction is NOT the fix, and that was measured rather than
    # assumed: raising the threshold also lowers transitivity (0.200 -> 0.120 at
    # step 0.05, 0.198 -> 0.114 at 0.10), because removing an edge from a cluster
    # that stays CONNECTED leaves more open triples. Transitivity is not monotone
    # in the threshold in either direction, so no scalar move reliably improves
    # it; the action this shape needs is at the clustering stage, which no rule
    # can currently reach.
    #
    # The #127 oscillation guard does not catch this: it compares the rationale
    # string, and this rule embeds the changing transitivity and threshold in
    # its rationale, so every fire looks new to it.
    #
    # This rule has form. The 2M scale-audit degeneration (#195) was the same
    # sequence -- it fired 3x, walked the threshold 0.80 -> 0.65, and the run
    # produced 2,570 clusters where v0 would have produced ~145K. The fix then
    # was defensive, at the far end of the pipeline: `pick_committed` neutralises
    # its tiebreaker in the collapsed regime so v0 wins anyway (see
    # autoconfig_history.py). That workaround stays -- it guards every rule, not
    # just this one -- but it only ever salvaged the OUTCOME. The iterations were
    # still spent, and the same walk kept happening. This is the same pathology,
    # stopped one stage earlier.
    #
    # Returning None lets the policy advance to the next rule rather than
    # ending the iteration, so this only ever removes a known-inert option.
    if rule_effect_was_negative(
        history, "low_transitivity", margin=_TRANSITIVITY_PROGRESS_MARGIN
    ):
        return None

    # First choice: the CLUSTER-stage action, because it is the only one that
    # can act on what low transitivity actually describes -- clusters chained
    # together through triples whose third edge did not match. Splitting at the
    # weak bridge removes the chain; moving the threshold cannot, in either
    # direction (see above).
    #
    # This action has existed in `core/transitive_consistency.py` since the
    # TransClean work and was reachable ONLY through
    # GOLDENMATCH_TRANSITIVE_POSTFLIGHT, so no rule could select it -- the
    # controller went RED on cluster health with nothing to do about it. It is
    # config-reachable now (`ClusterConfig`), which is what lets this rule ask
    # for it.
    #
    # Offered ALONE, without also moving the threshold: two changes in one
    # iteration make the next profile unattributable, and this rule's whole
    # problem was that it never checked whether its own change helped.
    #
    # It is not a cure-all -- measured at +0.0045 F1 on Abt-Buy, because it
    # splits SINGLE weak bridges and those clusters chain denser than that. So
    # the threshold nudge below is kept as the second choice rather than
    # deleted, guarded by the history check above so it cannot repeat uselessly.
    from goldenmatch.config.schemas import ClusterConfig

    _cluster_cfg = getattr(current, "cluster", None)
    if _cluster_cfg is None or not getattr(_cluster_cfg, "split_weak_bridges", False):
        _new_cluster = (
            ClusterConfig(split_weak_bridges=True)
            if _cluster_cfg is None
            else _cluster_cfg.model_copy(update={"split_weak_bridges": True})
        )
        return current.model_copy(update={"cluster": _new_cluster}), PolicyDecision(
            rule_name="low_transitivity",
            # Splitting removes BRIDGES; it does not reliably raise transitivity.
            # Measured on Abt-Buy with the profile emitted after the split:
            # bridge_edge_count 59 -> 30 while transitivity_rate moved
            # 0.132 -> 0.141, barely outside the triple sampler's ~0.003-0.005
            # noise band. Predicting transitivity for THIS action reads noise;
            # predicting bridges reads the effect.
            predicts="cluster.bridge_edge_count",
            predicts_direction="down",
            rationale=(
                f"transitivity={cp.transitivity_rate:.2f} < 0.85; splitting "
                f"clusters held together by a weak transitive bridge"
            ),
            config_diff={"cluster.split_weak_bridges": True},
        )

    mk = _first_weighted_mk(current)
    if mk is None or mk.threshold is None:
        return None
    new_threshold = max(0.5, mk.threshold - 0.05)
    if new_threshold == mk.threshold:
        return None
    new_mk = mk.model_copy(update={"threshold": new_threshold})
    new_matchkeys = [new_mk if m is mk else m for m in (current.matchkeys or [])]
    new_cfg = current.model_copy(update={"matchkeys": new_matchkeys})
    decision = PolicyDecision(
        rule_name="low_transitivity",
        predicts="cluster.transitivity_rate",
        predicts_direction="up",
        rationale=f"transitivity={cp.transitivity_rate:.2f} < 0.85; "
                  f"lowering threshold {mk.threshold:.2f} → {new_threshold:.2f}",
        config_diff={"matchkeys[0].threshold": new_threshold},
    )
    return new_cfg, decision


@targets("scoring_nothing_above_threshold")
def rule_no_matches(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory,
    ctx: IndicatorContext | None = None,
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Fires when scoring.mass_above_threshold == 0.

    v1.10 (with ctx): tries alternatives in priority order based on
    indicator priors. Falls back to today's behavior when ctx is None.
    """
    sp = profile.scoring
    # Only decline into singleton-trap territory on a MEASURED zero (#2663).
    # `candidates_compared` is 0 whenever the bucket scorer routed this run --
    # bucket honestly reports candidates_counted=False rather than a
    # fabricated zero (#2644) -- so reading the bare value here meant this
    # rule could never fire on the default scorer path, at any priority, on
    # any iteration budget. When the count is absent rather than measured,
    # fall through and let mass_above_threshold decide as usual.
    if sp.candidates_counted and sp.candidates_compared == 0:
        return None  # singleton trap territory; let rule_blocking_singleton_trap handle it
    if sp.mass_above_threshold > 0:
        return None

    if current.blocking is None or not current.blocking.keys:
        return None
    blocking_col = current.blocking.keys[0].fields[0]
    candidates = []

    if ctx is not None:
        cp = ctx.column_priors.get(blocking_col)
        if cp is not None and cp.identity_score >= 0.7:
            # Identity column — try gentler alternatives before swap
            candidates.append(_with_lower_threshold(current, 0.05))
            candidates.append(_with_normalize_standardization(current, blocking_col))
            from goldenmatch.core.frame import to_frame as _tf_ac
            df_cols = list(_tf_ac(ctx._df).columns)
            ortho = _orthogonal_key(current, df_cols)
            if ortho is not None:
                candidates.append(_with_multi_pass(current, ortho))
        elif ctx.sparsity_verdict.is_sparse:
            # DEVIATION: spec wanted ExpandSample(2.0); v1.10 substitute is
            # a sharper threshold drop. rule_sparse_match_expand handles
            # the side-channel signal.
            candidates.append(_with_lower_threshold(current, 0.10))
        else:
            candidates.append(_with_lower_threshold(current, 0.05))
    else:
        candidates.append(_with_lower_threshold(current, 0.05))

    for new_cfg, rationale in candidates:
        if new_cfg != current:
            return new_cfg, PolicyDecision(
                rule_name="no_matches",
                rationale=rationale,
                config_diff={},
            )
    return None


@targets("scoring_nothing_above_threshold")
def rule_blocking_key_swap(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory,
    ctx: IndicatorContext | None = None,
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Fires when a prior iteration already loosened the threshold/block cap
    but candidates still aren't matching. The blocking *key* is wrong —
    swap to ``first_token`` on the dominant text field of the first weighted
    matchkey.

    Diagnosed from DBLP-ACM: ``__title_key__`` blocking groups records whose
    full titles share too little for token_sort to score above 0.5 even at
    threshold 0.5. ``first_token`` on raw ``title`` puts records sharing
    the first word in the same block, giving the fuzzy scorer pairs whose
    titles are textually similar enough to actually match.

    v1.10: vetoed when identity_score >= 0.8 AND full_pop_matchkey_hits > 0.
    """
    if _near_dup_locked(current):
        return None
    sp = profile.scoring
    # Only fire when fuzzy actually compared candidates AND nothing matched
    if sp.candidates_compared == 0:
        return None
    if sp.mass_above_threshold > 0.0:
        return None
    # Only fire after a prior iteration already tried something else (avoid
    # double-firing with rule_no_matches on iter 0; this is the iter-1+ fallback)
    if not history.decisions:
        return None
    if current.blocking is None:
        return None

    # v1.10: veto when identity_score >= 0.8 AND full_pop_matchkey_hits > 0
    if ctx is not None and current.blocking.keys:
        blocking_col = current.blocking.keys[0].fields[0]
        cp = ctx.column_priors.get(blocking_col)
        if cp is not None and cp.identity_score >= 0.8:
            hits = ctx.full_pop_matchkey_hits(blocking_col)
            if hits is not None and hits > 0:
                return None    # vetoed: v0 blocking key is structurally good

    # Target field: first text field in the first weighted matchkey
    mk = _first_weighted_mk(current)
    if mk is None:
        return None
    target = _blocking_recovery_target(mk, profile)
    if target is None:
        return None
    target_field, transforms = target

    # Avoid proposing a config we already have (anti-oscillation belt-and-suspenders)
    existing_first_key = (current.blocking.keys or [None])[0]
    if (existing_first_key is not None
            and existing_first_key.fields == [target_field]
            and transforms[-1] in (existing_first_key.transforms or [])):
        return None

    new_blocking = current.blocking.model_copy(update={
        "strategy": "static",
        "keys": [BlockingKeyConfig(
            fields=[target_field],
            transforms=transforms,
        )],
    })

    # Drop exact matchkeys whose fields are ENTIRELY derived (__*).
    # These were emitted by domain-extraction paired with the original
    # blocking; once we override the blocking, they're stale.
    surviving_matchkeys = []
    dropped_names = []
    for mk in (current.matchkeys or []):
        if mk.type == "exact" and mk.fields:
            field_names = [f.field for f in mk.fields if f.field is not None]
            if field_names and all(_is_derived(n) for n in field_names):
                dropped_names.append(mk.name)
                continue
        surviving_matchkeys.append(mk)

    updates: dict[str, Any] = {"blocking": new_blocking}
    if dropped_names:
        updates["matchkeys"] = surviving_matchkeys

    new_cfg = current.model_copy(update=updates)

    rationale_parts = [
        f"after {len(history.decisions)} prior decision(s), "
        f"candidates_compared={sp.candidates_compared} "
        f"but mass_above_threshold={sp.mass_above_threshold}; "
        f"swapping blocking to {transforms[-1]}({target_field!r})"
    ]
    if dropped_names:
        rationale_parts.append(
            f"; dropped {len(dropped_names)} stale derived-column exact "
            f"matchkey(s): {dropped_names}"
        )
    decision = PolicyDecision(
        rule_name="blocking_key_swap",
        rationale="".join(rationale_parts),
        config_diff={
            "blocking.keys[0].fields": [target_field],
            "blocking.keys[0].transforms": transforms,
            **({"matchkeys.dropped": dropped_names} if dropped_names else {}),
        },
    )
    return new_cfg, decision


@targets("blocking_too_coarse")
def rule_uniform_heavy_blocking(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Fires when blocking creates many candidates but scoring can't separate
    matches from non-matches — signature of over-coarse blocking on a
    low-discriminating key.

    Distinct from rule_blocking_too_coarse (which fires on p99 outlier — a
    SKEWED distribution): this fires on UNIFORM-large blocks where every
    pair scores high but most are false positives. T2 & T3 of DQbench fit:
    blocking on `(city, product_category)` or `service_day` groups records
    that share a category/date but aren't the same entity.

    Signature:
      - candidates_compared > n_rows (more than 1 comparison per row on average)
      - mass_above_threshold > 0.5 (>50% of pairs "match")
      - mass_in_borderline > 0.5 (>50% are borderline-confidence)
      - avg block size > 30 (uniform-heavy, not just two big tail blocks)

    Action: switch to a higher-cardinality identity-bearing column
    (text or id-like, cardinality_ratio in [0.3, 0.95]) not currently
    in blocking — typically a name/email field.
    """
    if _near_dup_locked(current):
        return None
    bp = profile.blocking
    sp = profile.scoring
    dp = profile.data
    n_rows = dp.n_rows

    if bp.n_blocks == 0 or n_rows == 0:
        return None
    avg_block = n_rows / bp.n_blocks
    if avg_block < 30:
        return None  # blocks already small enough — different pathology
    if sp.candidates_compared < n_rows:
        return None  # not enough candidates to characterize as over-coarse
    if sp.mass_above_threshold < 0.5:
        return None  # not the "everything matches" signature
    if sp.mass_in_borderline < 0.5:
        return None  # if matches are confident, they may be real

    if current.blocking is None:
        return None
    used = _existing_blocking_fields(current)

    # Find a high-cardinality identity-bearing column not already in blocking.
    # Prefer email > name > text > id-like; cardinality 0.3-0.95 (selective but not unique)
    priority_map = {"email": 0, "name": 1, "text": 2, "id-like": 3}
    candidates: list[tuple[int, float, str, str]] = []  # (priority, -ratio, col, col_type)
    for col, ratio in dp.cardinality_ratio.items():
        if col in used:
            continue
        if not (0.3 <= ratio <= 0.95):
            continue
        col_type = dp.column_types.get(col, "unknown")
        if col_type in priority_map:
            prio = priority_map[col_type]
            candidates.append((prio, -ratio, col, col_type))
    if not candidates:
        return None
    candidates.sort()
    new_field = candidates[0][2]
    new_type = candidates[0][3]

    # Replace blocking with single key on the selected high-cardinality field
    new_blocking = current.blocking.model_copy(update={
        "strategy": "static",
        "keys": [BlockingKeyConfig(
            fields=[new_field],
            transforms=["lowercase", "strip"],
        )],
        "passes": [],  # drop multi-pass; the new key is selective enough
    })
    new_cfg = current.model_copy(update={"blocking": new_blocking})
    decision = PolicyDecision(
        rule_name="uniform_heavy_blocking",
        rationale=(
            f"avg_block_size={avg_block:.1f} (uniform-heavy: p99/avg ratio "
            f"low) with mass_above={sp.mass_above_threshold:.2f} and "
            f"mass_borderline={sp.mass_in_borderline:.2f} — blocking "
            f"creates ambiguous candidates. Switching to "
            f"{new_field!r} ({new_type}, cardinality "
            f"{dp.cardinality_ratio[new_field]:.2f})"
        ),
        config_diff={
            "blocking.strategy": "static",
            "blocking.keys[0].fields": [new_field],
        },
    )
    return new_cfg, decision


@targets("blocking_no_blocks")
def rule_blocking_field_null_heavy(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Fires when blocking on a single field whose null_rate > 0.10.
    Records with null/missing blocking values can't appear in any block,
    capping recall structurally.

    Action: convert to multi-pass with a second key on a low-null
    high-cardinality field.
    """
    if _near_dup_locked(current):
        return None
    if current.blocking is None or not current.blocking.keys:
        return None
    # Only fire on single-pass, single-key blocking
    if (current.blocking.strategy == "multi_pass"
            and len(current.blocking.passes or []) > 1):
        return None
    if len(current.blocking.keys) > 1:
        return None
    primary_key = current.blocking.keys[0]
    if not primary_key.fields:
        return None
    primary_field = primary_key.fields[0]

    blocking_null_rate = profile.data.null_rate.get(primary_field, 0.0)
    if blocking_null_rate <= 0.10:
        return None

    # Find a low-null high-cardinality alternate
    used = _existing_blocking_fields(current)
    candidates = [
        (col, profile.data.cardinality_ratio.get(col, 0.0))
        for col in profile.data.cardinality_ratio
        if col not in used
        and profile.data.null_rate.get(col, 1.0) < 0.05
        and 0.05 <= profile.data.cardinality_ratio.get(col, 0.0) <= 0.95
    ]
    candidates.sort(key=lambda kv: -kv[1])
    if not candidates:
        return None
    second_field = candidates[0][0]

    existing_keys = list(current.blocking.keys or [])
    new_pass = BlockingKeyConfig(fields=[second_field], transforms=["lowercase"])
    new_blocking = current.blocking.model_copy(update={
        "strategy": "multi_pass",
        "passes": existing_keys + [new_pass],
    })
    new_cfg = current.model_copy(update={"blocking": new_blocking})
    decision = PolicyDecision(
        rule_name="blocking_field_null_heavy",
        rationale=(
            f"blocking field {primary_field!r} has null_rate="
            f"{blocking_null_rate:.2f} > 0.10; adding multi-pass on "
            f"low-null alternate {second_field!r}"
        ),
        config_diff={
            "blocking.strategy": "multi_pass",
            "blocking.passes[+]": [second_field],
        },
    )
    return new_cfg, decision


_FUZZY_GRADED_SCORERS = frozenset({
    "jaro_winkler", "levenshtein", "token_sort", "soundex_match",
    "embedding", "record_embedding", "ensemble", "dice", "jaccard", "qgram",
})


@targets("scoring_nothing_above_threshold")
def rule_select_probabilistic_matchkey(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """#491: let the iterative controller select a *probabilistic* matchkey on
    the data shape where it actually helps — a wide fuzzy-only weighted matchkey
    whose linear weighting can't separate matches from non-matches.

    CONSERVATIVE trigger. Over-firing regresses NCVR / Febrl3 / DQbench, so all
    of the following must hold:

    (a) ``current`` has a ``weighted`` matchkey with >= 3 fields whose scorers
        are graded/fuzzy (anything in VALID_SCORERS except ``exact``). A small
        (1-2 field) matchkey doesn't have enough evidence channels for the EM
        weighting to beat a hand-tuned weighted sum.
    (b) Scoring is recall-limited: very little mass reaches the threshold AND
        the score distribution is near-unimodal (poor match/non-match
        separation). This reuses the same ``mass_above_threshold`` /
        ``dip_statistic`` signals ``rule_unimodal_scoring`` and
        ``rule_recall_gap_suspected`` read — a low dip is the "scores don't
        separate" signal; low above-threshold mass is the "recall is being
        left on the table" signal.
    (c) ``current`` has NO ``exact`` matchkey. An exact anchor already provides
        a high-precision recall path; flipping the fuzzy key to probabilistic
        on top of it is the over-firing case the benchmark gate guards against.

    Action: swap that weighted matchkey to ``probabilistic`` via
    ``MatchkeyTypeSwap`` (EM-weighted log-likelihood comparison) so the field
    agreement weights are learned rather than fixed.
    """
    from goldenmatch.core.config_edits import MatchkeyTypeSwap

    # (c) No exact matchkey anywhere.
    if any(mk.type == "exact" for mk in (current.matchkeys or [])):
        return None

    # (a) A weighted matchkey with >= 3 graded fuzzy (non-exact) fields.
    target_mk = None
    for mk in (current.matchkeys or []):
        if mk.type != "weighted":
            continue
        fuzzy_fields = [
            f for f in (mk.fields or [])
            if f.scorer is not None and f.scorer in _FUZZY_GRADED_SCORERS
        ]
        if len(fuzzy_fields) >= 3:
            target_mk = mk
            break
    if target_mk is None:
        return None

    # (b) Recall-limited scoring: poor separation (low dip) AND little mass above
    # threshold, with pairs actually scored (so the signal is real).
    sp = profile.scoring
    recall_limited = (
        sp.n_pairs_scored > 0
        and sp.dip_statistic < 0.02
        and sp.mass_above_threshold < 0.15
    )
    if not recall_limited:
        return None

    new_cfg = MatchkeyTypeSwap(
        matchkey=target_mk.name, target_type="probabilistic"
    ).apply(current)
    if new_cfg is None:
        return None

    decision = PolicyDecision(
        rule_name="select_probabilistic_matchkey",
        rationale=(
            f"weighted matchkey {target_mk.name!r} has "
            f"{len([f for f in (target_mk.fields or []) if f.scorer in _FUZZY_GRADED_SCORERS])} "
            f"graded fuzzy fields, no exact anchor, and scoring is recall-limited "
            f"(dip_statistic={sp.dip_statistic:.4f} < 0.02, "
            f"mass_above_threshold={sp.mass_above_threshold:.3f} < 0.15); "
            f"swapping to probabilistic (EM-learned field weights)"
        ),
        config_diff={f"matchkeys[{target_mk.name}].type": "probabilistic"},
    )
    return new_cfg, decision


@targets("scoring_no_candidates")
def rule_recall_gap_suspected(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Fires when the random-pair probe finds a non-trivial fraction of
    non-blocked pairs that score above threshold — signal that blocking is
    excluding real matches.

    Also fires on a secondary signal: when blocking is over-tight (very high
    reduction ratio, perfect or near-perfect mass_above_threshold, and very
    few candidates relative to the sample size). This catches the pathology
    where blocking on an identifier column (e.g. soc_sec_id) is so restrictive
    that it misses true matches with different/corrupted ID values, even though
    the scored candidates all match (mass == 1.0).

    Action: convert single-pass blocking to multi-pass by adding an orthogonal
    second pass on the highest-cardinality non-null user column not already
    in blocking.
    """
    if _near_dup_locked(current):
        return None
    sp = profile.scoring
    if current.blocking is None:
        return None
    # Already multi-pass with >1 pass — don't re-fire
    if (current.blocking.strategy == "multi_pass"
            and len(current.blocking.passes or []) > 1):
        return None

    # Signal 1: random-pair probe rate exceeds threshold
    probe_fires = (
        sp.random_pair_above_threshold_rate is not None
        and sp.random_pair_above_threshold_rate >= 0.05
    )

    # Signal 2: over-tight blocking — perfect precision with very few candidates.
    # mass_above_threshold == 1.0 means every scored pair matched (no false candidates),
    # combined with candidates_compared being tiny relative to sample size and
    # a very high reduction ratio — hallmark of an over-restrictive identifier key.
    n_rows = profile.data.n_rows
    tight_blocking_fires = (
        sp.mass_above_threshold >= 1.0
        and sp.candidates_compared > 0
        and n_rows > 0
        and sp.candidates_compared < n_rows * 0.5
        and profile.blocking.reduction_ratio > 0.995
    )

    if not probe_fires and not tight_blocking_fires:
        return None

    used = _existing_blocking_fields(current)
    # Pick the highest-cardinality column not already used and with low null rate.
    # Prefer name-type columns for the tight-blocking case (add a phonetic pass).
    name_type_cols = [
        col for col in profile.data.cardinality_ratio
        if col not in used
        and profile.data.null_rate.get(col, 1.0) < 0.20
        and 0.05 <= profile.data.cardinality_ratio.get(col, 0.0) <= 0.95
        and profile.data.column_types.get(col) in ("name", "text")
    ]
    all_candidates = [
        (col, profile.data.cardinality_ratio.get(col, 0.0))
        for col in profile.data.cardinality_ratio
        if col not in used
        and profile.data.null_rate.get(col, 1.0) < 0.20
        and 0.05 <= profile.data.cardinality_ratio.get(col, 0.0) <= 0.95
    ]
    all_candidates.sort(key=lambda kv: -kv[1])
    if not all_candidates:
        return None

    # For the tight-blocking case, prefer a name-type column so we get a
    # phonetic blocking pass that covers records with variant spellings.
    if tight_blocking_fires and name_type_cols:
        # Pick the name column with the highest cardinality
        second_field = sorted(
            name_type_cols,
            key=lambda c: -profile.data.cardinality_ratio.get(c, 0.0),
        )[0]
        transforms = ["soundex"]  # soundex for phonetic recall
    else:
        second_field = all_candidates[0][0]
        transforms = ["lowercase"]

    existing_keys = list(current.blocking.keys or [])
    new_pass = BlockingKeyConfig(fields=[second_field], transforms=transforms)
    new_blocking = current.blocking.model_copy(update={
        "strategy": "multi_pass",
        "passes": existing_keys + [new_pass],
    })
    new_cfg = current.model_copy(update={"blocking": new_blocking})

    if probe_fires:
        rationale = (
            f"random_pair_above_threshold_rate={sp.random_pair_above_threshold_rate:.3f} "
            f"> 0.05 — blocking may exclude real matches; "
            f"adding multi-pass on {second_field!r}"
        )
    else:
        rationale = (
            f"mass_above_threshold={sp.mass_above_threshold:.3f}==1.0 with "
            f"candidates_compared={sp.candidates_compared} < n_rows*0.5 ({n_rows * 0.5:.0f}) "
            f"and rr={profile.blocking.reduction_ratio:.4f}>0.995 — "
            f"blocking too tight (identifier key may miss perturbed values); "
            f"adding multi-pass on {second_field!r}"
        )

    decision = PolicyDecision(
        rule_name="recall_gap_suspected",
        rationale=rationale,
        config_diff={
            "blocking.strategy": "multi_pass",
            "blocking.passes[+]": [second_field],
        },
    )
    return new_cfg, decision


def _llm_api_key_available() -> bool:
    """True when at least one supported LLM provider key is set in env."""
    import os
    return bool(
        os.environ.get("OPENAI_API_KEY")
        or os.environ.get("ANTHROPIC_API_KEY")
    )


def rule_enable_llm_scorer(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Enable per-pair LLM scoring (LLMScorerConfig) when there's a meaningful
    borderline mass and an API key is available.

    The hand-tuned DQbench adapter explicitly enables LLMScorerConfig with
    candidate_lo=0.60 / candidate_hi=0.90 / auto_threshold=0.90 — this rule
    auto-applies the same settings whenever the controller observes that
    a non-trivial fraction of scored pairs land in the borderline band.

    Silent no-op when no API key is set (key check via env). Bounded cost:
    BudgetConfig(max_calls=500, max_cost_usd=1.0).
    """
    sp = profile.scoring
    # Need real signal: scoring profile must have run at least once
    if sp.candidates_compared == 0:
        return None
    # Borderline-heavy threshold: 10% of scored pairs in [threshold-0.1, threshold+0.1]
    if sp.mass_in_borderline < 0.10:
        return None
    if not _llm_api_key_available():
        return None
    # Already enabled? Don't re-fire.
    if current.llm_scorer is not None and current.llm_scorer.enabled:
        return None

    from goldenmatch.config.schemas import BudgetConfig, LLMScorerConfig

    new_cfg = current.model_copy(update={
        "llm_scorer": LLMScorerConfig(
            enabled=True,
            candidate_lo=0.60,
            candidate_hi=0.90,
            auto_threshold=0.90,
            budget=BudgetConfig(max_calls=500, max_cost_usd=1.0),
        ),
    })
    decision = PolicyDecision(
        rule_name="enable_llm_scorer",
        rationale=(
            f"mass_in_borderline={sp.mass_in_borderline:.3f} > 0.10 with "
            f"LLM API key available; enabling per-pair LLM scoring on "
            f"pairs scoring 0.60-0.90 (auto-accept above 0.90, "
            f"budget=$1.00 / 500 calls)"
        ),
        config_diff={
            "llm_scorer.enabled": True,
            "llm_scorer.candidate_lo": 0.60,
            "llm_scorer.candidate_hi": 0.90,
            "llm_scorer.auto_threshold": 0.90,
        },
    )
    return new_cfg, decision


@targets("scoring_nothing_above_threshold")
def rule_corruption_normalize(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory,
    ctx: IndicatorContext | None = None,
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """v1.10: when blocking column has high corruption + identity prior,
    add normalize-standardization. One-shot via standardization-already-exists
    check (so it doesn't fire repeatedly on the same column).

    Spec: §Components rule firing conditions.
    """
    if ctx is None:
        return None
    from goldenmatch.core.complexity_profile import HealthVerdict
    if profile.health() == HealthVerdict.GREEN:
        return None
    if current.blocking is None or not current.blocking.keys:
        return None
    blocking_col = current.blocking.keys[0].fields[0]
    cp = ctx.column_priors.get(blocking_col)
    if cp is None:
        return None
    if cp.corruption_score <= 0.4 or cp.identity_score <= 0.6:
        return None
    new_cfg, rationale = _with_normalize_standardization(current, blocking_col)
    if new_cfg == current:
        return None    # already has standardization for this column
    decision = PolicyDecision(
        rule_name="corruption_normalize",
        rationale=rationale,
        config_diff={},
    )
    return new_cfg, decision


@targets("scoring_no_candidates")
def rule_cross_blocking_disagreement(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory,
    ctx: IndicatorContext | None = None,
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """v1.10: when iter ≥ 1, profile RED, mass_above < 0.1, and cross-blocking
    overlap with an orthogonal key is low (< 0.3), propose adding a multi-pass.

    Spec: §Components rule firing conditions.
    """
    if _near_dup_locked(current):
        return None
    if ctx is None:
        return None
    if len(history.entries) < 1:
        return None
    from goldenmatch.core.complexity_profile import HealthVerdict
    if profile.health() != HealthVerdict.RED:
        return None
    if profile.scoring.mass_above_threshold >= 0.1:
        return None
    if current.blocking is None or not current.blocking.keys:
        return None
    blocking_col = current.blocking.keys[0].fields[0]
    from goldenmatch.core.frame import to_frame as _tf_ac2
    df_cols = list(_tf_ac2(ctx._df).columns) if ctx._df is not None else []
    ortho = _orthogonal_key(current, df_cols)
    if ortho is None:
        return None
    overlap = ctx.cross_blocking_overlap(blocking_col, ortho.fields[0])
    if overlap is None or overlap >= 0.3:
        return None
    new_cfg, rationale = _with_multi_pass(current, ortho)
    if new_cfg == current:
        return None
    decision = PolicyDecision(
        rule_name="cross_blocking_disagreement",
        rationale=f"cross_blocking_overlap={overlap:.2f}; {rationale}",
        config_diff={},
    )
    return new_cfg, decision


@targets("scoring_no_candidates")
def rule_sparse_match_expand(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory,
    ctx: IndicatorContext | None = None,
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """v1.13 (#125): real ExpandSample(2.0). Signals the controller to
    resample with double the sample cap before the next iteration, AND
    lowers the threshold as a hedge in case re-sample alone doesn't
    surface enough matches.

    Pre-v1.13 (v1.10-v1.12): only lowered the threshold (proxy).
    """
    if ctx is None:
        return None
    if not ctx.sparsity_verdict.is_sparse:
        return None
    if len(history.entries) > 1:
        return None
    if ctx.has_fired("rule_sparse_match_expand"):
        return None
    new_cfg, rationale = _with_lower_threshold(current, delta=0.10)
    if new_cfg == current:
        return None
    ctx.mark_fired("rule_sparse_match_expand")
    decision = PolicyDecision(
        rule_name="sparse_match_expand",
        rationale=(
            f"sparse_sample (n_true_pairs={ctx.sparsity_verdict.estimated_n_true_pairs}); "
            f"{rationale}; ExpandSample(2.0)"
        ),
        config_diff={},
        expand_sample=2.0,  # #125: controller intercepts + resamples
    )
    return new_cfg, decision


_DEMOTE_CARD_THRESHOLD = 0.99
_DEMOTE_MIN_REMAINING_FIELDS = 2


@targets("matchkey_collapsed_field")
def rule_matchkey_collapsed_field(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Answer `MatchkeyProfile.red_reason() == "matchkey_collapsed_field"`.

    A field whose post-transform cardinality is 0.0 has ONE distinct value, so
    every pair scores identically on it: it carries weight and contributes no
    discrimination, diluting the fields that do.

    Both rules that read `profile.matchkey.per_field` before this one --
    `rule_unimodal_scoring` and `rule_matchkey_demote_high_cardinality_field` --
    sort by HIGHEST cardinality. Neither handles this end, so the RED verdict was
    reported and never acted on.

    Declines rather than emptying the matchkey: a matchkey with no fields scores
    nothing, which is worse than a weak field, and returning None lets the policy
    advance to a rule that can help.
    """
    mk = _first_weighted_mk(current)
    if mk is None or not mk.fields:
        return None
    collapsed = {
        name
        for name, fs in profile.matchkey.per_field.items()
        if fs.post_transform_cardinality_ratio == 0.0
    }
    if not collapsed:
        return None
    keep = [f for f in mk.fields if f.field not in collapsed]
    if len(keep) == len(mk.fields) or not keep:
        return None
    dropped = sorted({f.field for f in mk.fields if f.field in collapsed})
    new_mk = mk.model_copy(update={"fields": keep})
    new_cfg = current.model_copy(update={
        "matchkeys": [new_mk if m is mk else m for m in (current.matchkeys or [])]
    })
    return new_cfg, PolicyDecision(
        rule_name="matchkey_collapsed_field",
        rationale=(
            f"matchkey field(s) {dropped} hold a single distinct value after "
            f"transforms, carrying weight with no discrimination; dropping them"
        ),
        config_diff={"matchkeys[0].fields": [f.field for f in keep]},
    )


@targets("blocking_no_blocks")
def rule_matchkey_demote_high_cardinality_field(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory,
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Demote a weighted-matchkey field whose post_transform_cardinality_ratio
    is > 0.99 (essentially every value distinct -- email-like uniqueness).

    Background: v23 QIS telemetry (2026-05-29) showed `matchkey` sub-profile
    YELLOW from iter 0 to iter 4 without any rule addressing it. The
    `MatchkeyProfile.health()` verdict is YELLOW when any field has
    cardinality > 0.95.

    Threshold > 0.99 (not > 0.95) is deliberately tighter than the health
    verdict's: naturally-discriminating fuzzy fields (corrupted names,
    addresses) sit at 0.95-0.98 cardinality and ARE useful for fuzzy
    matching even though they're highly distinct. Only true unique
    identifiers (email = first.last@example.com, sequential IDs) reach
    0.99+; those are the ones that contribute near-zero match signal and
    should be demoted. DQbench T3 clean-compat regression (PR #578 v1)
    fired at the 0.95 threshold, removing useful name fields and pushing
    cluster count from ~165 to 250.

    Safety:
      - Cardinality > 0.99 (not the > 0.95 health threshold).
      - Requires at least 2 fields remaining after demotion so the
        matchkey keeps discriminative power.
      - Weighted matchkeys only (exact matchkeys have different cardinality
        semantics; > 0.99 there means "fingerprint-quality").
      - Picks the HIGHEST-cardinality field when multiple qualify
        (deterministic).
    """
    # Chao1-corrected cardinality: when the sample carries singleton +
    # doubleton counts, estimate full-data cardinality. v24 telemetry showed
    # raw sample cardinality > 0.99 for QIS fields that are actually 0.20
    # at full scale (2M clusters * 5 rows, controller sample ~3K -> almost
    # every sampled value is unique). Without this correction the rule
    # misfired on `first_name`. With Chao1, only fields that ARE uniquely
    # identifying at the bench's actual row count cross the threshold.
    # data.effective_n_rows = n_full_rows when controller threaded it
    # through; falls back to n_rows when not (e.g., non-controller emission
    # paths where n_rows IS the full data).
    n_full_rows = profile.data.effective_n_rows
    for mk in current.matchkeys or []:
        if mk.type != "weighted":
            continue
        candidates: list[tuple[str, float]] = []
        field_names = {f.field for f in (mk.fields or [])}
        for name, fs in profile.matchkey.per_field.items():
            if name not in field_names:
                continue
            effective_card = fs.estimated_full_cardinality(n_full_rows)
            if effective_card > _DEMOTE_CARD_THRESHOLD:
                candidates.append((name, effective_card))
        if not candidates:
            continue
        if len(mk.fields or []) - 1 < _DEMOTE_MIN_REMAINING_FIELDS:
            continue
        candidates.sort(key=lambda kv: (-kv[1], kv[0]))
        target_field, target_card = candidates[0]
        new_fields = [f for f in (mk.fields or []) if f.field != target_field]
        new_mk = mk.model_copy(update={"fields": new_fields})
        new_matchkeys = [new_mk if m is mk else m for m in (current.matchkeys or [])]
        new_cfg = current.model_copy(update={"matchkeys": new_matchkeys})
        decision = PolicyDecision(
            rule_name="matchkey_demote_high_cardinality_field",
            rationale=(
                f"matchkey '{mk.name}' field '{target_field}' "
                f"chao1_estimated_full_cardinality={target_card:.3f} > "
                f"{_DEMOTE_CARD_THRESHOLD} (essentially unique at "
                f"n_full_rows={n_full_rows:,}); removing from matchkey "
                f"fields (NE retention handled separately by auto-config)"
            ),
            config_diff={
                f"matchkeys[{mk.name}].fields": f"removed:{target_field}",
            },
        )
        return new_cfg, decision
    return None


_ANCHOR_NAME_SCORERS = {"name_freq_weighted_jw", "given_name_aliased_jw"}
_ANCHOR_IDENTITY_MIN = 0.75
_ANCHOR_MASS_MIN = 0.95
_ANCHOR_RAISED_THRESHOLD = 0.9


def _precision_anchor_trigger(
    cfg: GoldenMatchConfig,
    profile: ComplexityProfile,
    ctx: IndicatorContext | None,
) -> tuple[MatchkeyConfig, str] | None:
    """Evaluate the five #1319 trigger conditions (see
    ``rule_precision_anchor_threshold_raise`` for the full rationale).

    Returns ``(target_weighted_mk, anchor_field)`` when ALL five hold,
    else None. Single source of truth: the rule delegates here for its
    trigger, and ``precision_anchor_would_fire`` re-exposes it as the
    labels-free precision-collapse detector the commit stage uses.
    """
    if ctx is None:
        return None
    if profile.scoring.mass_above_threshold < _ANCHOR_MASS_MIN:
        return None
    target = None
    for mk in cfg.matchkeys or []:
        if mk.type != "weighted" or not mk.fields:
            continue
        if any(f.scorer not in _ANCHOR_NAME_SCORERS for f in mk.fields):
            continue
        if mk.threshold is None or mk.threshold >= _ANCHOR_RAISED_THRESHOLD:
            continue
        if not any(f.tf_freqs for f in mk.fields):
            continue
        target = mk
        break
    if target is None:
        return None
    for mk in cfg.matchkeys or []:
        if mk.type != "exact":
            continue
        for f in mk.fields or []:
            if f.field is None:
                continue
            prior = ctx.column_priors.get(f.field)
            if prior is not None and prior.identity_score >= _ANCHOR_IDENTITY_MIN:
                return target, f.field
    return None


def precision_anchor_would_fire(
    cfg: GoldenMatchConfig,
    profile: ComplexityProfile,
    ctx: IndicatorContext | None,
) -> bool:
    """True when the #1319 over-merge trigger shape holds on ``cfg`` +
    ``profile`` (all five conditions of
    ``rule_precision_anchor_threshold_raise``; ``ctx is None`` -> False).

    Used by the controller's commit stage as a labels-free
    precision-collapse detector (``pick_committed(demote_suspect=...)``):
    commit must not prefer an entry the rule would still flag.
    """
    return _precision_anchor_trigger(cfg, profile, ctx) is not None


@targets("scoring_unimodal")
def rule_precision_anchor_threshold_raise(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory,
    ctx: IndicatorContext | None = None,
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Raise a name-only weighted matchkey's threshold to 0.9 on the #1207
    over-merge shape (#1319).

    Background: on null-sparse multi-source person data (#1207 observation
    2), the controller commits a config whose weighted matchkey scores
    names only, and identical common full names over-merge distinct people.
    The 2026-07-15 measurement pass quantified it on a crafted 2600-row
    common-name/strong-email fixture: precision 0.009 at the committed 0.8
    threshold pre-#1782 (0.0305 with #1782's tf_freqs threading live), all
    15,058 same-name-stranger pairs merged. With the threshold raised to
    0.9 the same fixture measures P 0.987 / R 1.0 -- recall stays free
    because the controller's own exact_email matchkey anchors every true
    duplicate.

    The trigger is the CONFIG SHAPE, not the mass signal alone: the healthy
    NCVR run (P 0.96) also reads ``mass_above_threshold = 1.0``, so mass is
    necessary but not sufficient. NCVR is excluded by the shape condition
    instead -- its weighted matchkey carries address/gender scorers, not
    name-class scorers only.

    Triggers when ALL of:

    - ``profile.scoring.mass_above_threshold >= 0.95`` (pathology gate).
    - A weighted matchkey whose fields ALL carry a name-class scorer
      (membership in ``_ANCHOR_NAME_SCORERS`` -- rules don't receive the
      column classifier's output; scorer names are the config-visible
      proxy, and auto-config assigns these scorers exactly to name fields).
    - An exact matchkey with a field whose ``ctx.column_priors`` entry has
      ``identity_score >= 0.75`` coexists (the strong-identifier recall
      anchor that makes the raise safe; without it the raise could cost
      recall and the rule must not fire). This assumes the anchor is
      disjoint from the over-merging name columns: an exact matchkey on
      the name column itself would satisfy the check, but in practice the
      priors classifier does not score name columns >= 0.75, which is
      what keeps the assumption safe.
    - ANY of the weighted matchkey's name fields carries ``tf_freqs`` (the
      #1318 downweight must be live for the raise to separate same-name
      strangers; identical names WITHOUT the table score 1.0 and clear any
      threshold < 1, so firing would be pure recall risk for typo'd dups
      with zero precision gain).
    - That weighted matchkey's ``threshold < 0.9``.

    Single-shot remedy: threshold -> 0.9 (the measured operating point).
    Convergence is by construction -- after firing, the ``threshold < 0.9``
    condition is false, so the rule fires at most once (no incremental
    steps burning controller budget, the #1654/#1680 lesson; the
    measurement shows intermediate points don't help -- 0.85 left P at
    0.03).

    History: supersedes the parked B1 rule on
    ``feat/1207-pr2b-precision-anchor`` -- that rule's designed shape
    (demote/promote) was never emitted by the real controller, so it could
    never fire. This rule triggers on what the controller actually commits.

    Note the policy's implicit gate: ``HeuristicRefitPolicy.decide()``
    returns None on an overall-GREEN profile (autoconfig_policy.py), so
    this rule structurally cannot fire on healthy commits -- the crafted
    fixture measures overall_health YELLOW.
    """
    trigger = _precision_anchor_trigger(current, profile, ctx)
    if trigger is None:
        return None
    target, anchor_field = trigger
    new_mk = target.model_copy(update={"threshold": _ANCHOR_RAISED_THRESHOLD})
    new_matchkeys = [new_mk if m is target else m for m in (current.matchkeys or [])]
    new_cfg = current.model_copy(update={"matchkeys": new_matchkeys})
    name_fields = ", ".join(f.field or "" for f in target.fields)
    decision = PolicyDecision(
        rule_name="precision_anchor_threshold_raise",
        rationale=(
            f"#1319 over-merge shape: mass_above_threshold="
            f"{profile.scoring.mass_above_threshold:.2f} >= {_ANCHOR_MASS_MIN} "
            f"with name-only weighted matchkey '{target.name}' "
            f"(fields: {name_fields}) at threshold {target.threshold}; "
            f"strong-id exact anchor '{anchor_field}' keeps recall free; "
            f"tf_freqs live on the name fields; raising threshold to "
            f"{_ANCHOR_RAISED_THRESHOLD} (measured operating point)"
        ),
        config_diff={
            f"matchkeys[{target.name}].threshold":
                f"{target.threshold} -> {_ANCHOR_RAISED_THRESHOLD}",
        },
    )
    return new_cfg, decision


@targets("blocking_skewed")
def rule_blocking_adaptive_on_p99_outlier(
    profile: ComplexityProfile, current: GoldenMatchConfig, history: RunHistory,
) -> tuple[GoldenMatchConfig, PolicyDecision] | None:
    """Promote ``strategy=static`` to ``adaptive`` on a heavy-tailed block
    distribution.

    The cheapest fix for an oversized-bucket pathology (Smith surname
    block, dominant zip code, etc.) is recursive sub-partitioning at
    runtime — which ``adaptive`` strategy gives you via blocker.py's
    ``_sub_block`` / ``_auto_split_block`` paths. Picking a different
    blocking key entirely (``rule_blocking_too_coarse``) is the
    fallback for when adaptive sub-partitioning isn't enough — but
    static→adaptive is strictly less invasive and should be tried first.

    Triggers when:

    - ``block_sizes_p99 > 10 * block_sizes_p50`` (the same heavy-tail
      signal ``rule_blocking_too_coarse`` watches).
    - ``block_sizes_p99 >= 1000`` (absolute size gate — adaptive
      sub-partitioning only buys something when the oversize tail
      actually exceeds what the scorer can chew through. Sub-1000-row
      blocks are fine in-memory; promoting strategy on those just
      preempts the existing rule chain without measurable gain).
    - ``current.blocking.strategy == "static"`` (no point promoting
      multi_pass / canopy / etc. — those have their own logic).
    - ``current.blocking.keys`` non-empty (don't fire on degenerate
      configs).

    Sits **before** ``rule_blocking_too_coarse`` in DEFAULT_RULES so the
    cheap promotion lands first; the key-swap rule still fires on the
    next iteration if adaptive alone doesn't bound the tail.
    """
    if _near_dup_locked(current):
        return None
    if current.blocking is None or current.blocking.strategy != "static":
        return None
    if not current.blocking.keys:
        return None
    bp = profile.blocking
    if bp.block_sizes_p50 == 0:
        return None
    if bp.block_sizes_p99 < 1000:
        return None
    if bp.block_sizes_p99 <= 10 * bp.block_sizes_p50:
        return None

    new_blocking = current.blocking.model_copy(update={"strategy": "adaptive"})
    new_cfg = current.model_copy(update={"blocking": new_blocking})
    decision = PolicyDecision(
        rule_name="blocking_adaptive_on_p99_outlier",
        rationale=(
            f"block_sizes p99={bp.block_sizes_p99} >> p50={bp.block_sizes_p50}; "
            f"promoting strategy=static -> adaptive so oversized blocks are "
            f"recursively sub-partitioned at runtime instead of swapping keys"
        ),
        config_diff={"blocking.strategy": "adaptive"},
    )
    return new_cfg, decision


DEFAULT_RULES = [
    rule_blocking_field_null_heavy,        # 1  structural: high-null blocking field (runs first)
    rule_blocking_singleton_trap,          # 2  structural: candidates_compared == 0
    rule_blocking_key_swap,                # 3  structural: mass_above==0 with prior decision
    rule_blocking_adaptive_on_p99_outlier, # 4  NEW 2026-05-14: promote static->adaptive on heavy tail (cheaper than key swap)
    rule_blocking_too_coarse,              # 5  structural: p99 outlier (skewed distribution)
    rule_uniform_heavy_blocking,           # 6  structural: uniform-large blocks
    rule_corruption_normalize,             # 7  NEW v1.10: normalize on high-corruption blocking col
    rule_unimodal_scoring,                 # 9  tuning: dip statistic low
    rule_low_reduction_ratio,              # 10 structural: too-tight blocking
    rule_cross_blocking_disagreement,      # 11 NEW v1.10: multi-pass on low cross-blocking overlap
    rule_cluster_giant,                    # 11b cluster: one cluster swallowed the frame
    rule_low_transitivity,                 # 12 tuning: transitivity low
    rule_no_matches,                       # 13 tuning: nothing matches
    rule_matchkey_collapsed_field,         # 13b matchkey: a field collapsed to one value
    rule_matchkey_demote_high_cardinality_field,  # 14 NEW 2026-05-29: matchkey YELLOW from uniquely-identifying field
    rule_select_probabilistic_matchkey,    # NEW #491: wide fuzzy-only weighted mk + recall-limited + no exact anchor -> probabilistic
    rule_recall_gap_suspected,             # 15 tuning: random pair probe high OR over-tight signature (kept after the structural rules; only the precision-raise + sparse-expand threshold rules follow)
    rule_precision_anchor_threshold_raise, # 17 NEW #1319: raise name-only weighted threshold on the over-merge shape (before sparse-expand's loosen)
    rule_sparse_match_expand,              # 16 NEW v1.10: lower threshold proxy for sparse datasets (kept last)
    # NOTE: rule_enable_llm_scorer is intentionally NOT in DEFAULT_RULES.
    # LLM scorer decoration happens post-iteration via
    # AutoConfigController._maybe_decorate_with_llm_scorer(), which runs once
    # after the controller commits a config so it never competes with structural
    # rules for the iteration budget.
]

#: The table `autoconfig-core` owns (`refit/rules.rs::DEFAULT_RULES`, same
#: order). `HeuristicRefitPolicy` routes to the core only when its rule list is
#: exactly this one; any other list runs the Python loop over that list. Adding,
#: removing or reordering a rule here means the same change in the core, or the
#: refit parity test fails.
CORE_OWNED_RULES: tuple[Callable[..., Any], ...] = tuple(DEFAULT_RULES)
