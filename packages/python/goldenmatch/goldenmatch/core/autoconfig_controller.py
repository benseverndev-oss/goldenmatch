"""AutoConfigController — iterative auto-config with stage-emitted profiles.

Spec: docs/superpowers/specs/2026-05-06-autoconfig-introspective-controller-design.md
      §New: AutoConfigController, §Sample selection, §Pipeline integration.
"""
from __future__ import annotations

import hashlib
import logging
import os
import time
import traceback
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from goldenmatch._polars_lazy import pl
from goldenmatch.config.schemas import BlockingConfig, GoldenMatchConfig
from goldenmatch.core._docs import AGENT_DOCS_HINT
from goldenmatch.core.autoconfig_determinism import over_budget
from goldenmatch.core.autoconfig_history import RunHistory
from goldenmatch.core.bench import stage
from goldenmatch.core.complexity_profile import (
    ColumnPrior,
    ComplexityProfile,
    DataProfile,
    HealthVerdict,
    SparsityVerdict,
    StopReason,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from goldenmatch.core.autoconfig_history import HistoryEntry
    from goldenmatch.distributed.record_store import PreparedRecordStore
from goldenmatch.core.autoconfig_memory import AutoConfigMemory, profile_signature
from goldenmatch.core.autoconfig_policy import RefitPolicy

logger = logging.getLogger(__name__)

# Sentinel: forces RED via DataProfile.health() when n_rows == 0.
_RED_PROFILE: ComplexityProfile = ComplexityProfile(data=DataProfile(n_rows=0))

# Confidence gate threshold (Phase 3 of controller-budget-pathology spec).
# Back-projected from the 500K -> ~26 min measured wall on synthetic
# surname fixtures: committing a RED config on a large input produces
# degenerate full-data dedupe. 100K is the safe upper bound below which
# the pipeline still completes in a tolerable wall-clock window.
REFUSE_AT_N: int = 100_000

# F2 (spec 2026-06-22): row-count ceiling under which the lower planning-effort
# tiers (fast/normal) measure blocking on the full frame instead of extrapolating.
# The vectorized static fast path makes measurement ~6 ms @ 1M / ~49 ms @ 10M, so
# this ceiling is a budget backstop for the rare config that falls through to the
# slow build_blocks path, NOT a cost limit on the fast path itself. thinking/
# einstein ignore the ceiling (their wall budget absorbs a slow measurement).
_MEASURE_BLOCKING_MAX_ROWS_LOWER_TIER: int = 20_000_000


def _should_measure_blocking(
    *, planning_effort: str, distributed: bool, is_static: bool, n_rows: int
) -> bool:
    """F2 gate (spec 2026-06-22): should the planner reason over a FULL-frame
    measured blocking profile instead of the linearly-extrapolated sample one?

    - Distributed always extrapolates (a full-frame pass defeats its
      no-materialization invariant).
    - thinking/einstein always measure — their wall budget absorbs the slow
      ``build_blocks`` fallback for non-static / oversized-split configs.
    - fast/normal measure only when a cheap vectorized path applies AND the
      frame is under the budget-backstop ceiling, so a huge frame that would hit
      the slow fallback can't blow the tight wall.

    ``is_static`` now means "a vectorized path applies", which covers
    ``multi_pass`` as well as ``static``. multi_pass is N static passes
    (``_build_multi_pass_blocks`` delegates each to ``_build_static_blocks``),
    and ``_fast_multi_pass_block_sizes`` vectorizes them per pass -- measured
    1,094 ms vs 15,953 ms on the 8-pass person@100K plan, byte-identical
    profile.

    This is the load-bearing case, not an incremental one: multi_pass is the
    common zero-config shape (#1207 per-identifier union), so before this the
    zero-config path ALWAYS extrapolated from a ~6K sample. On person@100K that
    extrapolation returns an all-zero blocking profile, which rolls up RED and
    refuses, and feeds `reduction_ratio=0.0` to `rule_low_reduction_ratio` --
    which then rewrites the blocking plan on evidence nobody collected. The
    measured profile for the same config is `reduction_ratio=0.9757`, GREEN.
    """
    if distributed:
        return False
    if planning_effort in ("thinking", "einstein"):
        return True
    return is_static and n_rows <= _MEASURE_BLOCKING_MAX_ROWS_LOWER_TIER

# ContextVar populated at every exit path of AutoConfigController.run()
# (including KeyboardInterrupt) so callers can inspect RunHistory after
# either normal return or exception.  Stores RunHistory directly
# (unlike autoconfig._LAST_CONTROLLER_RUN which stores (profile, history)).
_LAST_CONTROLLER_RUN: ContextVar[RunHistory | None] = ContextVar(
    "_LAST_CONTROLLER_RUN", default=None
)


class IndicatorContext:
    """v1.10: per-run object threading indicators through the policy/rule chain.

    Memoizes lazy indicator calls by (function_name, args). Tracks
    one-shot rule firings for guards like rule_sparse_match_expand.

    Spec: docs/superpowers/specs/2026-05-08-autoconfig-indicators-design.md
          §Architecture #2.

    Fast-mode: when GOLDENMATCH_AUTOCONFIG_INDICATOR_BUDGET=fast, the two
    expensive lazy methods (full_pop_matchkey_hits, cross_blocking_overlap)
    return None unconditionally — preserves v1.9 wall-clock at the cost of
    indicator-driven gains. (Wired in Task 6.1.5; current Phase 3 omits the
    fast-mode guard — Task 6.1.5 adds it.)
    """

    def __init__(
        self,
        df: pl.DataFrame,
        column_priors: dict[str, ColumnPrior],
        sparsity_verdict: SparsityVerdict,
    ) -> None:
        self._df = df
        self._column_priors = column_priors
        self._sparsity_verdict = sparsity_verdict
        self._memo: dict[tuple[Any, ...], Any] = {}
        self._fired: set[str] = set()

    @property
    def column_priors(self) -> dict[str, ColumnPrior]:
        return self._column_priors

    @property
    def sparsity_verdict(self) -> SparsityVerdict:
        return self._sparsity_verdict

    def _is_fast_mode(self) -> bool:
        import os
        return os.environ.get("GOLDENMATCH_AUTOCONFIG_INDICATOR_BUDGET", "").lower() == "fast"

    def full_pop_matchkey_hits(self, blocking_col: str) -> int | None:
        if self._is_fast_mode():
            return None
        from goldenmatch.core.indicators import estimate_full_pop_hits
        key = ("full_pop_matchkey_hits", blocking_col)
        if key not in self._memo:
            self._memo[key] = estimate_full_pop_hits(self._df, blocking_col)
        return self._memo[key]

    def cross_blocking_overlap(self, key_a: str, key_b: str) -> float | None:
        if self._is_fast_mode():
            return None
        from goldenmatch.core.indicators import compute_cross_blocking_overlap
        a, b = sorted([key_a, key_b])
        key = ("cross_blocking_overlap", a, b)
        if key not in self._memo:
            self._memo[key] = compute_cross_blocking_overlap(self._df, a, b)
        return self._memo[key]

    def has_fired(self, rule_name: str) -> bool:
        return rule_name in self._fired

    def mark_fired(self, rule_name: str) -> None:
        self._fired.add(rule_name)


def _call_policy_propose(
    policy: Any,
    profile: Any,
    current: Any,
    history: Any,
    ctx: Any,
) -> Any:
    """Call policy.propose with ctx if its signature accepts it; else 3-arg.
    Preserves backward compat for custom policies that pre-date v1.10."""
    import inspect
    params = inspect.signature(policy.propose).parameters
    if "ctx" in params:
        return policy.propose(profile, current, history, ctx=ctx)
    return policy.propose(profile, current, history)


# #131: stratified-sampling helpers. Mid-cardinality column picker +
# Polars-native stratified sampler. Both module-level so tests can
# unit-test them without spinning up a full AutoConfigController.

# Stratification-key cardinality band. Below MIN, too few distinct
# values to stratify usefully; above MAX, too many strata (every
# stratum gets ~1 row, no signal).
_STRAT_MIN_DISTINCT = 10
_STRAT_MAX_DISTINCT = 500

# Column-name regex preference: blocking-shaped columns make better
# strat keys than arbitrary mid-card columns. Used as a tiebreak.
_STRAT_NAME_PREFERENCE = (
    "zip", "postal", "state", "region", "country", "city",
    "phone_area", "area_code",
)


def _pick_stratification_key(df: pl.DataFrame) -> str | None:
    """Pick the most-informative mid-cardinality column for stratification.

    Picks columns with 10–500 distinct values AND ratio < 0.5 (so
    strata aren't singletons). Prefers blocking-shaped names (zip,
    state, etc) as tiebreak. Returns None when no column qualifies —
    caller falls back to uniform random.

    W3e: cardinality probes route through the Frame seam.
    """
    from goldenmatch.core.frame import to_frame

    frame = to_frame(df)
    n_rows = frame.height
    if n_rows <= 0:
        return None
    candidates: list[tuple[str, int, int]] = []  # (name, distinct, preference_rank)
    for col in frame.columns:
        if col.startswith("__"):  # skip internal bookkeeping
            continue
        try:
            n_distinct = int(frame.column(col).n_unique())
        except Exception:  # pragma: no cover -- defensive
            continue
        if not (_STRAT_MIN_DISTINCT <= n_distinct <= _STRAT_MAX_DISTINCT):
            continue
        # Skip columns where most rows are unique. partition_by on a
        # near-unique column produces N singleton strata; the inner loop's
        # `alloc >= stratum.height` branch returns all of them, defeating
        # the sample cap.
        if n_distinct / n_rows > 0.5:
            continue
        # Lower preference_rank = better match. -1 = name matched preferences.
        rank = -1 if any(p in col.lower() for p in _STRAT_NAME_PREFERENCE) else 0
        candidates.append((col, n_distinct, rank))
    if not candidates:
        return None
    # Sort: preference-rank ASC (preferred names first), then by
    # distinct count DESC (more strata = finer stratification, up to cap).
    candidates.sort(key=lambda x: (x[2], -x[1]))
    return candidates[0][0]


def _stratified_sample(
    df: pl.DataFrame,
    strat_key: str,
    target_n: int,
    *,
    min_per_stratum: int = 10,
    seed: int = 0,
) -> pl.DataFrame:
    """Sample ``target_n`` rows stratified by ``strat_key``.

    Allocates rows proportionally to stratum size, with a minimum
    floor (``min_per_stratum``) so rare strata get representation
    even when proportional allocation would round them to 0. If the
    sum of floors exceeds target_n (very many small strata), each
    stratum gets ``target_n // n_strata`` rows.

    W3e: seam-routed. group_partitions' first-appearance order matches the
    old partition_by maintain_order (pinned by its W2d fixture); sample
    carries the seam's statistical (per-backend) contract.
    """
    from goldenmatch.core.frame import concat_frames, to_frame

    frame = to_frame(df)
    strata = [part for _key, part in frame.group_partitions(strat_key)]
    n_strata = len(strata)
    if n_strata == 0:
        return frame.sample(min(target_n, frame.height), seed=seed, shuffle=True).native
    # Proportional allocation with floor.
    total = frame.height
    allocations: list[int] = []
    for stratum in strata:
        proportional = max(int(stratum.height * target_n / total), min_per_stratum)
        allocations.append(min(proportional, stratum.height))
    # If the floor blew the budget, fall back to even allocation.
    if sum(allocations) > target_n * 1.5:
        per_stratum = max(target_n // n_strata, 1)
        allocations = [min(per_stratum, s.height) for s in strata]
    samples = []
    for stratum, alloc in zip(strata, allocations):
        if alloc >= stratum.height:
            samples.append(stratum)
        elif alloc > 0:
            samples.append(stratum.sample(alloc, seed=seed, shuffle=True))
    return concat_frames(samples).native if samples else frame.head(target_n).native


class ConfigValidationError(Exception):
    """Raised when input data is unworkable for ER (empty, all-null, etc.)."""


class ControllerNotConfidentError(Exception):
    """Raised when AutoConfigController committed a RED-health config on
    a large input (df.height >= REFUSE_AT_N). Carries the failing
    sub-profile + a DOCS_URL so the caller can recover programmatically.

    Spec: docs/superpowers/specs/2026-05-16-controller-budget-vs-
    blocking-discovery-design.md §Design / Confidence gate.

    The exception deliberately does NOT carry a "suggested config"
    because the only material the controller has to suggest from is
    config_v0 + the priors that produced the RED commit -- handing those
    back as a suggestion is a footgun (looks authoritative; isn't).
    """

    DOCS_URL = (
        "https://github.com/benseverndev-oss/goldenmatch/blob/main/"
        "docs/explicit-config.md"
    )

    def __init__(
        self,
        *,
        n_rows: int,
        failing_sub_profile: str,
        stop_reason: str,
    ) -> None:
        self.n_rows = n_rows
        self.failing_sub_profile = failing_sub_profile
        self.stop_reason = stop_reason
        super().__init__(
            f"AutoConfigController committed a RED config on a "
            f"{n_rows}-row input (failing sub-profile: {failing_sub_profile}, "
            f"stop_reason: {stop_reason}). Running this config would produce "
            f"degenerate dedupe; passing it back instead of running. "
            f"Options: pass an explicit GoldenMatchConfig, lower the matchkey "
            f"threshold, or re-call with allow_red_config=True (runs the "
            f"degenerate config anyway) / confidence_required=False. See "
            f"{self.DOCS_URL}. {AGENT_DOCS_HINT}"
        )


# Priority order for failing-sub-profile diagnostics: root causes
# upstream first. Spec §Design / Confidence gate.
_SUBPROFILE_PRIORITY_ORDER = ("data", "blocking", "scoring", "matchkey", "cluster")


def _carries_own_blocking_plan(blocking: BlockingConfig | None) -> bool:
    """True when this config's blocking plan lives OUTSIDE ``keys`` (#2488).

    ``token``/``lsh``/``simhash``/``perceptual``/``canopy`` carry their plan in a
    dedicated config block, and ``learned``/``ann``/``sorted_neighborhood``
    derive theirs at run time. For all of them an empty ``keys`` is the normal,
    valid shape -- several validators actively REJECT ``keys`` -- so it must not
    be read as "no blocking configured".
    """
    from goldenmatch.config.schemas import KEYS_DRIVEN_BLOCKING_STRATEGIES

    if blocking is None:
        return False
    return getattr(blocking, "strategy", None) not in KEYS_DRIVEN_BLOCKING_STRATEGIES


def _blocking_is_keyless(blocking: BlockingConfig | None) -> bool:
    """True when the committed config really has NO blocking plan.

    Was ``not blocking.keys``, which is only correct for the keys-driven
    strategies. On a ``strategy="token"`` config -- empty ``keys`` by
    construction -- it read as degenerate, flipped the failing sub-profile to
    `blocking`, and sent the estimator off to measure the matchkey fields
    instead (#2488).
    """
    if blocking is None:
        return True
    if getattr(blocking, "keys", None):
        return False
    return not _carries_own_blocking_plan(blocking)


def _identify_failing_subprofile(profile: ComplexityProfile) -> str:  # pyright: ignore[reportUnusedFunction]
    """Walk the ComplexityProfile sub-profiles in priority order; return
    the name of the first one reporting RED. Returns '' when none are
    RED (defensive -- the confidence gate's RED precondition guarantees
    at least one will be).

    Priority order [data, blocking, scoring, matchkey, cluster] surfaces
    upstream causes first: if data is RED, blocking RED is a consequence;
    if blocking is RED, scoring RED is a consequence; etc.
    """
    n_rows = profile.data.n_rows
    health_calls = {
        "data": lambda: profile.data.health(),
        "blocking": lambda: profile.blocking.health(n_rows=n_rows),
        "scoring": lambda: profile.scoring_health(),
        "matchkey": lambda: profile.matchkey.health(),
        "cluster": lambda: profile.cluster.health(n_rows=n_rows),
    }
    for name in _SUBPROFILE_PRIORITY_ORDER:
        if health_calls[name]() == HealthVerdict.RED:
            return name
    return ""


def _assemble_v0_history_entry(
    sample: pl.DataFrame,
    reference: pl.DataFrame | None,
    config_v0: GoldenMatchConfig,
    history: RunHistory,
    controller: AutoConfigController,
) -> HistoryEntry | None:
    """Build a synthetic HistoryEntry (iteration=-1) for config_v0.

    Strategy:
    1. If history.entries[0].config == config_v0, re-stamp that entry with
       iteration=-1 and decision=None (avoids a second pipeline run when
       iter-0 already profiled v0).
    2. Otherwise, run config_v0 through the pipeline-sample path and wrap
       the result as a new HistoryEntry(iteration=-1).
    3. On any exception: return None (don't crash the controller).
    """
    from goldenmatch.core.autoconfig_history import HistoryEntry
    try:
        # Fast path: iter-0 already profiled config_v0 — re-stamp it.
        if (history.entries
                and history.entries[0].error is None
                and history.entries[0].config == config_v0):
            e0 = history.entries[0]
            return HistoryEntry(
                iteration=-1,
                config=e0.config,
                profile=e0.profile,
                decision=None,
                error=None,
                wall_clock_ms=e0.wall_clock_ms,
            )

        # Slow path: run config_v0 through the sample pipeline.
        import time

        from goldenmatch.core.profile_emitter import profile_capture
        t0 = time.time()
        with profile_capture() as emitter:
            controller._run_pipeline_sample(sample, reference, config_v0)
        profile_v0 = controller._assemble_profile(
            emitter, df=sample, iteration=-1,
            reference=reference, config=config_v0,
        )
        return HistoryEntry(
            iteration=-1,
            config=config_v0,
            profile=profile_v0,
            decision=None,
            error=None,
            wall_clock_ms=int((time.time() - t0) * 1000),
        )
    except Exception as exc:
        logger.warning(
            "auto-config: could not build v0 virtual history entry "
            "(%s: %s); pick_committed will select from regular iterations only — "
            "committed config may be worse than v0",
            type(exc).__name__, exc,
        )
        return None


def _first_subprofile_at(profile: ComplexityProfile, verdict: HealthVerdict) -> str | None:
    """The first sub-profile (canonical order, as ``_first_red_subprofile``)
    whose health is ``verdict``; ``"rollup"`` if none is but the rollup is;
    ``None`` for GREEN. Names the check behind the run summary's confidence line."""
    if verdict == HealthVerdict.GREEN:
        return None
    n_rows = profile.data.n_rows
    checks = [
        ("data", profile.data.health()),
        ("domain", profile.domain.health()),
        ("matchkey", profile.matchkey.health()),
        ("blocking", profile.blocking.health(n_rows=n_rows)),
        ("scoring", profile.scoring_health()),
        ("cluster", profile.cluster.health(n_rows=n_rows)),
    ]
    for name, health in checks:
        if health == verdict:
            return name
    return "rollup"


def _first_red_subprofile(profile: ComplexityProfile) -> str:
    """Return the name of the first sub-profile in canonical declaration
    order whose health() is RED. Used by the WARNING log on commit-RED.

    Canonical order: data, domain, matchkey, blocking, scoring, cluster.
    Returns 'rollup' if no individual sub-profile is RED but the rollup is.
    """
    n_rows = profile.data.n_rows
    checks = [
        ("data", profile.data.health()),
        ("domain", profile.domain.health()),
        ("matchkey", profile.matchkey.health()),
        ("blocking", profile.blocking.health(n_rows=n_rows)),
        ("scoring", profile.scoring_health()),
        ("cluster", profile.cluster.health(n_rows=n_rows)),
    ]
    for name, health in checks:
        if health == HealthVerdict.RED:
            return name
    return "rollup"


@dataclass
class ControllerBudget:
    max_iterations: int = 3
    max_seconds: float = 30.0
    sample_size_default: int = 2000
    sample_skip_below: int = 5000
    converge_epsilon: float = 0.05
    drift_threshold: float = 0.30

    @classmethod
    def for_dataset(cls, n_rows: int, effort: str = "normal") -> ControllerBudget:
        """Calibrate budget + sample size to the input row count AND effort tier.

        Spec §Design / ControllerBudget.for_dataset. Sqrt-scaling above
        100K preserves expected dup-pair density in the sample within an
        order of magnitude as N grows from 100K -> 1M. Cap at 20K so
        sample-iteration cost stays bounded above 1M.

        Row count is a poor predictor of iteration COST -- measured 2026-08-25,
        two lanes in this same ``< 5_000`` tier cost ~0.9s and ~4.5s per
        iteration, and before #2747 capped an unbounded bridge measurement the
        spread was 16x (#2756). Deliberately left as-is: see the note on the
        budget cut in `run` for why the obvious repair was measured, built, and
        then abandoned.

        Row-count base (the ``normal`` tier; n_rows -> max_seconds,
        sample_size_default, max_iterations):
          - <5K        -> 15s, 2K, 3  (sample_skip_below bypasses sampling)
          - 5K-100K    -> 30s, 2K, 3  (historical defaults; preserves 100K bench)
          - 100K-1M    -> 60s, int(sqrt(n) * 20) capped at 20K, 4
          - >=1M       -> 120s, 20K, 5

        ``effort`` is the second dimension (spec 2026-06-06 §Phase 0):
        ``normal`` is identity (back-compat); ``fast`` collapses to a single
        pass; ``thinking``/``einstein`` spend the freed engine cycles on a
        larger sample, more iterations, and a longer wall budget.
        """
        if n_rows < 5_000:
            base = cls(max_seconds=15.0)
        elif n_rows < 100_000:
            base = cls()  # historical defaults
        elif n_rows < 1_000_000:
            sample = min(int((n_rows**0.5) * 20), 20_000)
            # max_iterations=4: non-load-bearing for #715 (iteration sample masks
            # the at-scale blocking blow-up) but a correct-direction budget scale.
            base = cls(sample_size_default=sample, max_seconds=60.0, max_iterations=4)
        else:
            # max_iterations=5: same rationale as 100K-1M tier above.
            base = cls(sample_size_default=20_000, max_seconds=120.0, max_iterations=5)
        return base._scaled_for_effort(effort, n_rows)

    def _scaled_for_effort(self, effort: str, n_rows: int) -> ControllerBudget:
        """Apply the planning-effort tier on top of the row-count base budget.

        Spec 2026-06-06 §Phase 0. ``normal`` is identity (today's calibration,
        so default callers are byte-for-byte unchanged); ``fast`` collapses to a
        single pass with a tight wall; ``thinking``/``einstein`` are the breadth
        lever — bigger sample, more iterations, longer budget — affordable now
        that block scoring is ~5x cheaper.
        """
        effort = (effort or "normal").strip().lower()
        if effort == "fast":
            return replace(
                self,
                max_iterations=1,
                max_seconds=min(self.max_seconds, 15.0),
            )
        if effort in ("thinking", "einstein"):
            mult, extra_iters, secs_mult = (
                (2, 2, 3.0) if effort == "thinking" else (4, 4, 6.0)
            )
            new_sample = min(self.sample_size_default * mult, 100_000)
            if n_rows > 0:
                new_sample = min(new_sample, n_rows)
            return replace(
                self,
                sample_size_default=new_sample,
                max_iterations=self.max_iterations + extra_iters,
                max_seconds=self.max_seconds * secs_mult,
            )
        return self  # normal / unknown → unchanged (back-compat)


_PLANNING_EFFORTS: tuple[str, ...] = ("fast", "normal", "thinking", "einstein")


def resolve_planning_effort(effort: str | None = None) -> str:
    """Resolve the planning-effort tier from an explicit value or the env.

    Precedence: explicit ``effort`` arg → ``GOLDENMATCH_PLANNING_EFFORT`` env →
    ``"normal"``. Unknown values fall back to ``"normal"`` so a typo never
    silently changes behavior. Spec 2026-06-06 §Phase 0.
    """
    if effort is None:
        effort = os.environ.get("GOLDENMATCH_PLANNING_EFFORT")
    if not effort:
        return "normal"
    effort = effort.strip().lower()
    return effort if effort in _PLANNING_EFFORTS else "normal"


def _zero_label_commit_enabled() -> bool:
    """Whether the controller commits by zero-label confidence.

    Default ON since v1.22 (issue #489 — DQbench composite non-regression at
    91.04+). When True and a candidate carries a ``zero_label`` profile,
    ``RunHistory.pick_committed`` breaks ties on ``-overall_confidence`` instead
    of ``-mass_separation``. Opt out by setting
    ``GOLDENMATCH_AUTOCONFIG_ZERO_LABEL_COMMIT=0`` to restore the legacy
    ``-mass_separation`` tiebreaker.
    """
    return os.environ.get("GOLDENMATCH_AUTOCONFIG_ZERO_LABEL_COMMIT", "1") != "0"


class AutoConfigController:
    """Drives iterative refit: pathological-input gates, sampling, policy loop, finalize."""

    def __init__(
        self,
        policy: RefitPolicy,
        budget: ControllerBudget,
        memory: AutoConfigMemory | None = None,
    ) -> None:
        self.policy = policy
        self.budget = budget
        self._memory = memory
        # {matchkey_name: {"link_threshold": float, "source": str}} from the most
        # recent sample pipeline run (#2637). Empty for non-probabilistic runs.
        self._last_fs_link_thresholds: dict[str, dict] = {}

    # ---- Public entry point ------------------------------------------------
    def run(
        self,
        df: Any,  # pl.DataFrame | ray.data.Dataset (Phase 2)
        *,
        reference: pl.DataFrame | None = None,
        v0_kwargs: dict | None = None,
        skip_finalize: bool = False,
        confidence_required: bool = True,
        allow_red_config: bool = False,
        planning_effort: str = "normal",
        throughput: Any | None = None,
        fused_match_allowed: bool = False,
    ) -> tuple[GoldenMatchConfig, ComplexityProfile, RunHistory]:
        """Run iterative auto-config.

        Returns (committed_config, full_data_profile, history). Pathological
        inputs short-circuit before the loop:
          - empty df → ConfigValidationError("no data to configure on")
          - all-null cols → ConfigValidationError("no usable columns")
          - n_rows == 1 → v0 + YELLOW + history empty
          - 1 user column → v0 + YELLOW + history empty

        Phase 2: ``df`` may also be a ``ray.data.Dataset``. When it is, the
        controller materializes a small (5K-row) Polars sample for the
        pathological gates and ``_initial_config``, uses
        ``take_sample_distributed`` for the iteration sample, and routes the
        full-df indicator calls through the dispatch shims in
        ``core/indicators.py`` (which themselves collect a bounded sample on
        the distributed path). The iteration loop itself is unchanged — it
        always consumes Polars samples.
        """
        # --- Phase 2: distributed branch detection --------------------------
        from goldenmatch.core.frame import to_frame  # arrow-port: seam coercions
        from goldenmatch.distributed._utils import is_ray_dataset
        distributed = is_ray_dataset(df)

        if distributed:
            from goldenmatch.distributed.sample import take_sample_distributed as _tsd
            # Materialize a 5K-row sample for gates + _initial_config.
            # Never collects the full dataset on the driver.
            init_sample: pl.DataFrame = _tsd(df, sample_cap=5000)
            n_rows: int = df.count()  # type: ignore[union-attr]
            _df_for_gates = init_sample
        else:
            from goldenmatch.core.frame import to_frame as _to_frame_gate

            _df_for_gates = df  # type: ignore[assignment]
            # Arrow-port: route the pathological gates through the Frame seam so a
            # bare pa.Table (zero-config polars-free path) is not subscripted with
            # df[col] (crashes) -- byte-identical for the polars backend.
            n_rows = _to_frame_gate(df).height  # type: ignore[union-attr]
            init_sample = df  # type: ignore[assignment]  # alias; never collected twice
        # Stash the full dataset row count for _assemble_profile() so per-
        # iteration profiles carry data.n_full_rows. Chao1 extrapolation in
        # MatchkeyProfile.health() and rule_matchkey_demote_high_cardinality_field
        # depend on this being the FULL data count, not the sample size.
        self._current_run_full_n_rows = n_rows

        # Pathological gates ------------------------------------------------
        # Arrow-port: coerce to the Frame seam once so the gate ops (.height,
        # .columns, per-column drop_nulls) run polars-free on a pa.Table. On the
        # distributed path _df_for_gates is a polars sample; to_frame is
        # idempotent so the polars backend is byte-identical.
        from goldenmatch.core.frame import to_frame as _to_frame_gate2

        _gate_frame = _to_frame_gate2(_df_for_gates)
        if _gate_frame.height == 0:
            raise ConfigValidationError("no data to configure on")

        user_cols = [c for c in _gate_frame.columns if not c.startswith("__")]
        if not user_cols:
            raise ConfigValidationError("no usable columns")

        # Check all-null defensively across user columns
        all_null = True
        for col in user_cols:
            if len(_gate_frame.column(col).drop_nulls()) > 0:
                all_null = False
                break
        if all_null:
            raise ConfigValidationError("no usable columns (all values null)")

        # Single non-empty column or single row → return v0 yellow, skip loop
        if n_rows == 1 or len(user_cols) == 1:
            v0 = self._initial_config(
                init_sample,
                reference=reference,
                v0_kwargs=v0_kwargs,
                n_rows_full=n_rows,
            )
            yellow_profile = self._yellow_sentinel_profile(n_rows, user_cols)
            return v0, yellow_profile, RunHistory()

        # Stage timings, added to localize a 5M Linux hang: controller.run was
        # the hidden hang site after PRs #310-#314 attacked the wrong layers.
        # They were bare stdout prints, so every zero-config run -- a user's
        # first `dedupe_df` or `goldenmatch dedupe` -- printed a dozen internal
        # timing lines. Debug-level now: enable the
        # goldenmatch.core.autoconfig_controller logger to see them again.
        _diag_t0 = time.time()
        def _diag(msg: str) -> None:
            logger.debug(
                "[controller.run n_rows=%d] t=%.1fs: %s", n_rows, time.time() - _diag_t0, msg
            )
        _diag("entry")

        # Iteration loop (Task 4.2)
        # Phase 2: distributed path uses init_sample for _initial_config and
        # take_sample_distributed for the iteration sample. Polars path unchanged.
        # RSS instrumentation (PR #548 follow-up): wrap each pre-iteration
        # full-df indicator call with a stage(...) so the bench harness can
        # attribute the controller's RSS contribution per call site. 1M and
        # 5M bench data showed the entire peak (11.5 GB / 54.5 GB respectively)
        # is established BEFORE the iteration loop starts -- but the previous
        # instrumentation only saw the cumulative number, not which of these
        # 5 calls drove it. Each wrapper is single-call, single-threaded, so
        # the hot-path tax warning in core/bench.py doesn't apply here.
        if distributed:
            from goldenmatch.distributed.sample import take_sample_distributed as _tsd2
            with stage("controller_pre_initial_config"):
                config_v0 = self._initial_config(
                    init_sample,
                    reference=reference,
                    v0_kwargs=v0_kwargs,
                    n_rows_full=n_rows,
                )
            _diag("_initial_config done (distributed)")
            with stage("controller_pre_take_sample"):
                sample: pl.DataFrame = _tsd2(df, sample_cap=20_000)
                sample_ref: pl.DataFrame | None = None  # stratified by reference: Phase 3
            _diag(f"take_sample_distributed done (sample.height={sample.height})")
        else:
            with stage("controller_pre_initial_config"):
                config_v0 = self._initial_config(
                    df,
                    reference=reference,
                    v0_kwargs=v0_kwargs,
                    n_rows_full=n_rows,
                )  # type: ignore[arg-type]
            _diag("_initial_config done")
            with stage("controller_pre_take_sample"):
                sample, sample_ref = self._take_sample(df, reference=reference)  # type: ignore[arg-type]
            _diag(f"_take_sample done (sample.height={to_frame(sample).height})")
        history = RunHistory()
        config_n = config_v0
        start = time.time()

        # Task 6.1: eager indicator compute — runs once, before the iteration loop,
        # on the full df (not the sample) so blocking cardinality/overlap signals
        # are representative.
        # Phase 2: route through dispatch shims so the distributed path collects
        # a bounded sample internally rather than materializing the full dataset.
        from goldenmatch.core.indicators import (
            dispatch_compute_column_priors,
            dispatch_estimate_sparse_match_signal,
        )
        with stage("controller_pre_compute_column_priors"):
            column_priors = dispatch_compute_column_priors(df)
        _diag("compute_column_priors done")

        # v1.11: eager NE promotion — runs before the iteration loop so that
        # identity-prior columns (phone, address, etc.) are added as negative
        # evidence on weighted matchkeys before the first iteration profiles them.
        # For the distributed path, use the init_sample (already a Polars frame).
        from goldenmatch.core.autoconfig_negative_evidence import promote_negative_evidence
        _ne_df = init_sample if distributed else df  # type: ignore[assignment]
        with stage("controller_pre_promote_negative_evidence"):
            config_v0 = promote_negative_evidence(
                config_v0, _ne_df, column_priors, full_frame=not distributed
            )
        _diag("promote_negative_evidence done")
        config_n = config_v0

        # Throughput tier (#1083/#1086): the GoldenCheck quality scan does O(N^2)
        # per-cell fuzzy-value profiling (Levenshtein clustering of column values),
        # which is pathological on long document text and stalls the sample
        # pipeline. The sketch-then-verify throughput tier does not consume per-cell
        # quality findings, so disable the scan on the working config — covering
        # every sample iteration AND the final committed run (config_n is config_v0).
        if getattr(throughput, "enabled", False):
            from goldenmatch.config.schemas import QualityConfig
            if config_v0.quality is None:
                config_v0.quality = QualityConfig(mode="disabled")
            else:
                config_v0.quality.mode = "disabled"
            # Quality-weighted survivorship calls the SAME O(N^2) GoldenCheck
            # cell_quality fuzzy profiler (pipeline.py compute_quality_scores) on
            # the doc-text column — disable it too on the throughput path.
            if config_v0.golden_rules is not None:
                config_v0.golden_rules.quality_weighting = False

        exact_columns: list[str] = []
        for mk in config_v0.get_matchkeys():
            if mk.type == "exact":
                for f in mk.fields:
                    if f.field is not None:
                        exact_columns.append(f.field)
        # S2b: make the sparse-match floor pair-count-aware. The corrected
        # blocking pair count isn't assembled until finalize, so measure it
        # cheaply here from v0's blocking (post-F1 fast static path ~6ms@1M).
        # None on the distributed path / non-static / failure -> fixed-50 floor.
        sparse_estimated_pairs: int | None = None
        if not distributed:
            try:
                from goldenmatch.core.blocker import measure_blocking_profile
                _smp = measure_blocking_profile(df, config_v0)
                if _smp is not None:
                    sparse_estimated_pairs = _smp.estimated_pair_count
            except Exception:
                sparse_estimated_pairs = None
        with stage("controller_pre_estimate_sparse_match_signal"):
            sparsity_verdict = dispatch_estimate_sparse_match_signal(
                df, exact_columns=exact_columns, estimated_pairs=sparse_estimated_pairs
            )
        _diag(f"estimate_sparse_match_signal done (exact_cols={len(exact_columns)})")
        # IndicatorContext requires a Polars DataFrame for lazy indicator calls.
        # On the distributed path we supply the init_sample (already materialized).
        _ctx_df = init_sample if distributed else df  # type: ignore[assignment]
        ctx = IndicatorContext(
            df=_ctx_df,
            column_priors=column_priors,
            sparsity_verdict=sparsity_verdict,
        )

        # Phase 3: Component 1 -- one PreparedRecordStore shared across all
        # iterations within this controller.run() call. Phase 2's pipeline-side
        # branch reads/writes via the kwarg threaded through _run_pipeline_sample
        # and _finalize. All 5 iterations share the same DuckDB handle so iter
        # 2-5 hit the disk store instead of re-running prep steps.
        _prep_store: PreparedRecordStore | None = None
        if config_v0.prepared_record_store:
            from goldenmatch.distributed.record_store import PreparedRecordStore as _PRS
            base_dir = os.environ.get("GOLDENMATCH_PREPARED_RECORD_STORE_DIR")
            persist = os.environ.get(
                "GOLDENMATCH_PREPARED_RECORD_STORE_PERSIST", "0"
            ).lower() in ("1", "true", "yes")
            store_path = (
                Path(base_dir) / "goldenmatch_prepared.duckdb"
                if base_dir is not None
                else None
            )
            if store_path is not None:
                _prep_store = _PRS(path=store_path, cleanup=not persist)
            else:
                _prep_store = _PRS(cleanup=not persist)

        try:
            _diag("entering iteration loop")
            for iteration in range(self.budget.max_iterations + 1):
                # DO NOT restart this clock after iteration 0 (#2756, measured
                # and abandoned). The argument for it is sound: iteration 0 is
                # the mandatory measurement pass, so charging it against the
                # budget that caps OPTIONAL adaptation means an expensive frame
                # spends its whole allowance on the one iteration it had no
                # choice about, and commits v0 by construction. It is worth
                # F1 0.1097 -> 0.1490 on Amazon-Google dedupe.
                #
                # It is also unshippable, and the two facts are the same fact.
                # On a host slow enough for the budget to bind, this cut is what
                # makes the controller CHEAP -- one adaptive iteration and stop.
                # Restarting the clock makes it do a bounded but much larger
                # amount of work on exactly the machine least able to afford it.
                # Measured on the arrow-parity `shared-email-switchboard` shape:
                # 2 pipeline passes and 6.1s became 4 and 15.8s once the budget
                # bound, and under `-n auto` that killed a CI worker on five
                # consecutive runs. An absolute 2x ceiling was tried and did not
                # save it -- it bounds each run, and that test makes two.
                #
                # Frugality-under-load and adaptation-under-load are the same
                # knob pointed in opposite directions. Anything that reopens
                # this has to answer for the contended host, not just the lane.
                # `scripts/controller_budget_cost.py` reproduces both sides.
                #
                # #2532: the wall-clock stop makes the committed config a
                # function of host speed and load -- how many iterations get
                # explored depends on how busy the machine is. Anything that
                # PINS controller output must therefore run with
                # GOLDENMATCH_AUTOCONFIG_DETERMINISTIC=1, which drops this cut
                # and leaves max_iterations as the only stopping rule.
                if over_budget(start, self.budget.max_seconds) and iteration > 0:
                    history.stop_reason = StopReason.BUDGET_TIME
                    break
                iter_start = time.time()
                _diag(f"iter {iteration} start")
                try:
                    from goldenmatch.core.profile_emitter import profile_capture
                    # RSS attribution per-iter: unique stage names so the bench
                    # dict captures one ru_maxrss row per iteration (not the
                    # last-write-wins clobber pattern). This is how we confirm
                    # the "growing 1.84 GB per iter" leak hypothesis: if each
                    # iter's value steps up by ~the same amount, that's a leak
                    # in _run_pipeline_sample state retention.
                    with stage(f"controller_iter_{iteration:02d}_pipeline_sample"):
                        with profile_capture() as emitter:
                            if _prep_store is not None:
                                self._run_pipeline_sample(
                                    sample, sample_ref, config_n,
                                    _prep_store=_prep_store,
                                )
                            else:
                                self._run_pipeline_sample(sample, sample_ref, config_n)
                    _diag(f"iter {iteration} _run_pipeline_sample done in {time.time()-iter_start:.1f}s")
                    profile_n = self._assemble_profile(
                        emitter, df=sample, iteration=iteration,
                        reference=sample_ref, config=config_n,
                    )
                    # Measure blocking on the FULL frame for THIS iteration's
                    # own config, not just at commit time (>=REFUSE_AT_N) or
                    # post-commit for planner backend selection. Below
                    # REFUSE_AT_N, profile_n.blocking was always the
                    # sample-extrapolated all-zero default for a multi_pass
                    # config -- the same unmeasured shape that caused the
                    # zero-config recall incident, just never surfaced
                    # because refusal never fires below 100K rows (#2663).
                    # `_should_measure_blocking`'s own row ceiling (20M) is
                    # the real cost gate here; REFUSE_AT_N was never about
                    # cost, so it is not repeated on this call site.
                    #
                    # ONLY fills an ABSENT profile (`n_blocks == 0`). An earlier
                    # version replaced unconditionally, which CLOBBERS a
                    # populated one -- and a populated blocking profile is a
                    # real observation from the run that just happened, not a
                    # worse version of this measurement. It broke
                    # `test_stop_reason_budget_iterations_when_max_iter_reached`
                    # and `..._oscillating_when_policy_loops`, which inject
                    # deliberately-RED profiles (`reduction_ratio=0.01`) to
                    # drive the loop and had them silently overwritten with a
                    # healthy measurement, ending the loop at GREEN. Those
                    # tests were right. The defect was always ABSENCE, so
                    # absence is what this fills -- narrower and more correct.
                    _blk_cfg_n = getattr(config_n, "blocking", None)
                    _is_static_n = (
                        _blk_cfg_n is not None
                        and getattr(_blk_cfg_n, "strategy", "static")
                        in ("static", "multi_pass")
                    )
                    if profile_n.blocking.n_blocks == 0 and _should_measure_blocking(
                        planning_effort=planning_effort,
                        distributed=distributed,
                        is_static=_is_static_n,
                        n_rows=n_rows,
                    ):
                        try:
                            from goldenmatch.core.blocker import (
                                measure_blocking_profile,
                            )
                            _measured_n = measure_blocking_profile(df, config_n)
                        except Exception:
                            logger.debug(
                                "Per-iteration blocking measurement failed; "
                                "keeping the extrapolated profile.",
                                exc_info=True,
                            )
                            _measured_n = None
                        if _measured_n is not None:
                            import dataclasses as _dc_iter  # noqa: PLC0415
                            profile_n = _dc_iter.replace(
                                profile_n, blocking=_measured_n,
                            )
                    wall_ms = int((time.time() - iter_start) * 1000)
                    from goldenmatch.core.autoconfig_history import HistoryEntry
                    history.entries.append(HistoryEntry(
                        iteration=iteration, config=config_n, profile=profile_n,
                        decision=None, error=None, wall_clock_ms=wall_ms,
                    ))
                except KeyboardInterrupt:
                    history.elapsed = timedelta(seconds=time.time() - start)
                    history.stop_reason = StopReason.CANCELLED
                    _LAST_CONTROLLER_RUN.set(history)
                    raise
                except Exception as exc:
                    from goldenmatch.core.autoconfig_history import ErrorRecord, HistoryEntry
                    tb_lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
                    tb_summary = "".join(tb_lines[:5] + tb_lines[-3:])[:2000]
                    history.entries.append(HistoryEntry(
                        iteration=iteration, config=config_n, profile=_RED_PROFILE,
                        decision=None,
                        error=ErrorRecord(
                            exception_type=type(exc).__name__,
                            traceback_summary=tb_summary,
                        ),
                        wall_clock_ms=int((time.time() - iter_start) * 1000),
                    ))
                    continue

                # Stop check (M3: owned by autoconfig-core; the block below is
                # the pure-Python reference it is held equal to).
                from goldenmatch.core.autoconfig_refit_core import (
                    NOT_ROUTED as _NOT_ROUTED,
                )
                from goldenmatch.core.autoconfig_refit_core import core_stop_check

                _core_stop = core_stop_check(
                    history, iteration, self.budget.converge_epsilon,
                )
                if _core_stop is not _NOT_ROUTED:
                    if _core_stop is not None:
                        history.stop_reason = _core_stop
                        break
                elif profile_n.health() == HealthVerdict.GREEN:
                    # Tier 1a override: even when GREEN, don't exit early on iter 0
                    # if the profile shows a "too tight" blocking signal: perfect precision
                    # (mass_above_threshold == 1.0) with very few candidates relative to
                    # the sample size suggests blocking is over-restricting recall.
                    # Allow the policy to check recall-aware rules before committing.
                    sp = profile_n.scoring
                    bp = profile_n.blocking
                    # NOTE: deliberately NOT named `n_rows` -- that's the
                    # function-level FULL df height the RED-refuse gate
                    # (REFUSE_AT_N) compares against after the loop.
                    # Rebinding it here to the sample height silently
                    # disabled the at-scale refuse whenever the loop broke
                    # through this GREEN branch (#1319 P2.5 found the shadow).
                    _sample_n_rows = profile_n.data.n_rows
                    _suspicious_tight_blocking = (
                        iteration == 0
                        and sp.mass_above_threshold >= 1.0
                        and sp.candidates_compared > 0
                        and _sample_n_rows > 0
                        and sp.candidates_compared < _sample_n_rows * 0.5
                        and bp.reduction_ratio > 0.995
                    )
                    if not _suspicious_tight_blocking:
                        history.stop_reason = StopReason.GREEN
                        break
                    # Fall through to policy check — if no rule fires, the policy
                    # returns None and we break naturally below.
                # Convergence guard: only break when the profile is unchanged AND
                # the previous iteration fired no rule (decision=None).  When a rule
                # DID fire but the profile is still the same (e.g. rule_no_matches
                # lowered the threshold but the blocking key still produces the same
                # candidates), we must still call the policy so a follow-up rule
                # (rule_blocking_key_swap) can try a different axis of change.
                if (
                    _core_stop is _NOT_ROUTED
                    and history.profile_distance_to_prev() < self.budget.converge_epsilon
                ):
                    prev_entry = history.entries[-2] if len(history.entries) >= 2 else None
                    if prev_entry is None or prev_entry.decision is None:
                        history.stop_reason = StopReason.CONVERGED
                        break
                if _core_stop is _NOT_ROUTED and history.is_oscillating():
                    history.stop_reason = StopReason.OSCILLATING
                    break

                # Ask policy for next config (ctx built pre-loop in Task 6.1)
                config_next = _call_policy_propose(self.policy, profile_n, config_n, history, ctx)
                if config_next is None:
                    history.stop_reason = StopReason.POLICY_SATISFIED
                    break
                if config_next == config_n:
                    history.stop_reason = StopReason.POLICY_NO_PROGRESS
                    break
                config_n = config_next

                # #125: ExpandSample intercept. If the rule that fired
                # this iteration set ``expand_sample``, resample df with
                # a larger sample cap before the next iteration. Capped
                # at 5x the initial cap; beyond that the rule's
                # diminishing returns don't justify the wall-clock.
                _last_entry = history.entries[-1] if history.entries else None
                _last_decision = _last_entry.decision if _last_entry else None
                _expand_factor = (
                    getattr(_last_decision, "expand_sample", None)
                    if _last_decision is not None else None
                )
                if _expand_factor is not None and not distributed:
                    from goldenmatch.core.frame import to_frame as _tf_exp

                    _factor = float(_expand_factor)
                    _sample_height = _tf_exp(sample).height  # arrow-port
                    if not hasattr(self, "_initial_sample_cap"):
                        self._initial_sample_cap = _sample_height  # type: ignore[has-type]
                    new_cap = int(_sample_height * _factor)
                    if new_cap <= 5 * self._initial_sample_cap:
                        # Bump budget + resample. Polars path only;
                        # distributed sample shape is fixed at take time.
                        self.budget.sample_size_default = new_cap
                        sample, sample_ref = self._take_sample(
                            df, reference=reference,  # type: ignore[arg-type]
                        )
                        _diag(
                            f"ExpandSample({_factor}x): resampled to "
                            f"height={_tf_exp(sample).height}",  # arrow-port
                        )
                    else:
                        _diag(
                            f"ExpandSample({_factor}x): capped at 5x initial "
                            f"({5 * self._initial_sample_cap})",
                        )
        finally:
            history.elapsed = timedelta(seconds=time.time() - start)
            if _prep_store is not None:
                _prep_store.close()

        # Natural loop exhaustion (loop completed without break)
        if history.stop_reason is None:
            history.stop_reason = StopReason.BUDGET_ITERATIONS

        # Append config_v0 as a synthetic virtual entry (iteration=-1) so
        # pick_committed() can fall back to v0 when all real iterations are
        # worse (e.g. the precision-collapse pathology: iter-3 RED with
        # mass_above=1.0 would otherwise beat v0's healthier profile).
        v0_entry = _assemble_v0_history_entry(
            sample, sample_ref, config_v0, history, self,
        )
        if v0_entry is not None:
            history.entries.append(v0_entry)

        # Pick committed config. Zero-label Phase 2: commit by zero-label
        # confidence instead of the -mass_separation tiebreaker (default ON,
        # see _zero_label_commit_enabled).
        # #1319: the precision-anchor rule's trigger is a labels-free
        # precision-collapse detector; when the rule fired this run, commit
        # must not prefer an entry the rule would still flag (mirrors
        # precision_collapse_floor). Otherwise pass None (byte-identical).
        _demote_suspect: Callable[[HistoryEntry], bool] | None = None
        if any(
            d.rule_name == "precision_anchor_threshold_raise"
            for d in history.decisions
        ):
            from goldenmatch.core.autoconfig_rules import precision_anchor_would_fire

            def _demote_precision_suspect(e: HistoryEntry) -> bool:
                return precision_anchor_would_fire(e.config, e.profile, ctx)

            # Tells pick_committed this is the precision-anchor detector, which
            # autoconfig-core evaluates itself (M3) from the entry configs + ctx.
            _demote_precision_suspect.precision_anchor_ctx = (ctx,)  # type: ignore[attr-defined]
            _demote_suspect = _demote_precision_suspect
        best_entry = history.pick_committed(
            precision_collapse_floor=0.9,
            use_zero_label_confidence=_zero_label_commit_enabled(),
            demote_suspect=_demote_suspect,
        )
        if best_entry is None:
            # Every iteration errored — no usable profile produced. Fall back to v0.
            n_errored = sum(1 for e in history.entries if e.error is not None)
            n_red = sum(
                1 for e in history.entries
                if e.profile.health() == HealthVerdict.RED and e.error is None
            )
            logger.error(
                "auto-config controller: every iteration errored (n_errored=%d, "
                "n_red=%d, stop_reason=%s); falling back to v0 + RED sentinel. "
                "Inspect _LAST_CONTROLLER_RUN.get() for tracebacks.",
                n_errored,
                n_red,
                history.stop_reason.name if history.stop_reason else "unset",
            )
            _LAST_CONTROLLER_RUN.set(history)
            # Confidence gate (followup to Phase 3 of controller-budget spec):
            # the all-iterations-errored path is the same user-facing
            # pathology as a RED committed entry -- caller would run the
            # full pipeline on the _RED_PROFILE sentinel and produce
            # degenerate output. Refuse loudly at scale.
            #
            # #715 reopened: the _RED_PROFILE sentinel is a genuine give-up,
            # so refuse unless allow_red_config=True restores warn-and-run.
            # The refuse keeps the REFUSE_AT_N threshold -- below it, small-N
            # runs are cheap and stay warn-and-run (the deliberate design).
            if n_rows >= REFUSE_AT_N and not allow_red_config:
                raise ControllerNotConfidentError(
                    n_rows=n_rows,
                    failing_sub_profile="data",  # n_errored=all means data path itself failed
                    stop_reason=(
                        history.stop_reason.name if history.stop_reason else "unset"
                    ),
                )
            return config_v0, _RED_PROFILE, history

        # RED-refuse gate (reconciled #715-reopened + Phase 3 confidence gate
        # + #417 degenerate-blocking guard into a SINGLE raise site).
        #
        # Invariant: a committed RED config raises ControllerNotConfidentError
        # when ``n_rows >= REFUSE_AT_N and not allow_red_config``. A non-RED
        # config never raises here. Below REFUSE_AT_N a committed RED entry
        # warn-and-runs (cheap; the existing deliberate design).
        #
        # #715 reopened: the RED-refuse keeps the REFUSE_AT_N threshold but
        # drops confidence_required from the gate. confidence_required=False
        # NO LONGER bypasses the RED-refuse (that was the reporter's bug);
        # allow_red_config=True is now the SINGLE escape hatch that restores
        # warn-and-run at scale. The legacy
        # ``confidence_required and n_rows >= REFUSE_AT_N`` gate is replaced
        # by ``n_rows >= REFUSE_AT_N and not allow_red_config``.
        #
        # This site supersedes the old Phase-3 RED-health raise here AND the
        # RED-keyed branches of the #417 guard below: it runs FIRST, so any
        # committed-RED entry at scale is refused here with the most-specific
        # failing_sub_profile. The #417 guard below stays for its NON-RED
        # blocking-degenerate estimator role (gated, as before, on
        # confidence_required + REFUSE_AT_N).
        #
        # confidence_required still gates the #417 NON-RED degenerate-blocking
        # guard below -- a caller passes confidence_required=False to keep
        # warn-and-run on NON-RED degenerate blocking.
        _committed_red = best_entry.profile.health() == HealthVerdict.RED
        if (
            _committed_red
            and n_rows >= REFUSE_AT_N
            and not allow_red_config
            and _identify_failing_subprofile(best_entry.profile) == "blocking"
        ):
            # Do not refuse on EXTRAPOLATED blocking evidence when measuring is
            # cheap. The profile driving this decision comes from a ~6K sample
            # (6,324 rows for a 100K frame); the full-frame measurement of the
            # same config costs ~1.1s and is exact.
            #
            # It is not a marginal difference. person@100K, the 8-pass
            # zero-config plan: the sample profile arrives as all zeros
            # (reduction_ratio 0.0, n_blocks 0) and rolls up RED, while the
            # measured profile is reduction_ratio 0.9757 / n_blocks 84,350 --
            # GREEN. Refusing there is refusing on the DEFAULT VALUE of a field
            # nobody populated.
            #
            # The same all-zero default also reaches `rule_low_reduction_ratio`
            # (0.0 < 0.5), which is why zero-config's blocking plan was being
            # rewritten on evidence that was never collected.
            #
            # Only runs when blocking is the failing sub-profile (nothing else
            # is re-evidenced here) and when a vectorized path applies, so the
            # refusal path can't take on the slow per-block loop.
            _blk_cfg = getattr(best_entry.config, "blocking", None)
            if _should_measure_blocking(
                planning_effort=planning_effort,
                distributed=distributed,
                is_static=(
                    _blk_cfg is not None
                    and getattr(_blk_cfg, "strategy", "static")
                    in ("static", "multi_pass")
                ),
                n_rows=n_rows,
            ):
                try:
                    from goldenmatch.core.blocker import (  # noqa: PLC0415
                        measure_blocking_profile,
                    )
                    _measured = measure_blocking_profile(df, best_entry.config)
                except Exception:
                    logger.debug(
                        "Pre-refusal blocking measurement failed; keeping the "
                        "extrapolated verdict.", exc_info=True,
                    )
                    _measured = None
                if _measured is not None:
                    import dataclasses as _dc  # noqa: PLC0415

                    _remeasured = _dc.replace(
                        best_entry.profile, blocking=_measured,
                    )
                    if _remeasured.health() != HealthVerdict.RED:
                        logger.info(
                            "auto-config: sample-extrapolated blocking read RED "
                            "(reduction_ratio=%.4f, n_blocks=%d) but the measured "
                            "full-frame profile is %s (reduction_ratio=%.4f, "
                            "n_blocks=%d) -- committing instead of refusing.",
                            best_entry.profile.blocking.reduction_ratio,
                            best_entry.profile.blocking.n_blocks,
                            _remeasured.health().name,
                            _measured.reduction_ratio, _measured.n_blocks,
                        )
                        best_entry = _dc.replace(
                            best_entry, profile=_remeasured,
                        )
                        _committed_red = False
        if _committed_red and n_rows >= REFUSE_AT_N and not allow_red_config:
            # Report the ACTUAL failing sub-profile (priority-ordered). Only
            # when blocking is genuinely the failing cause AND the committed
            # config has no blocking keys does the downstream sync degenerate
            # to a single mega-block -- surface THAT as the blocking-degenerate
            # stop_reason (#417). A data-RED config with empty default keys is
            # a data failure, not a blocking one.
            failing = _identify_failing_subprofile(best_entry.profile)
            _blocking = best_entry.config.blocking
            _no_blocking_keys = _blocking_is_keyless(_blocking)
            if failing == "blocking" and _no_blocking_keys:
                _stop_reason = StopReason.BLOCKING_DEGENERATE.name
            else:
                _stop_reason = (
                    history.stop_reason.name if history.stop_reason else "unset"
                )
            # ``_LAST_CONTROLLER_RUN`` here is the CONTROLLER-LOCAL ContextVar
            # defined at the top of this file (line ~45), NOT the
            # ``(profile, history)`` tuple ContextVar in ``autoconfig.py``.
            # Mirror the existing pattern (line 456, line 549) that sets it
            # right before each return.
            _LAST_CONTROLLER_RUN.set(history)  # surface history before raise
            raise ControllerNotConfidentError(
                n_rows=n_rows,
                failing_sub_profile=failing,
                stop_reason=_stop_reason,
            )

        # #408: blocking-degenerate gate. Independent of the RED-health
        # check above -- a config can score GREEN/YELLOW on the matchkey
        # sub-profile (good identity signal) AND still commit a blocking
        # strategy that produces singleton blocks (e.g. NPI matchkey AND
        # NPI blocking key). The downstream sync would scan every row
        # without producing useful candidate pairs.
        #
        # Gated on n_rows >= REFUSE_AT_N (same threshold as the existing
        # RED-health guard) so small test fixtures + ad-hoc small dedupes
        # don't trip the gate. Sub-100K-row runs are inherently
        # degenerate-shaped (any blocking strategy looks "thin" because
        # the data is small) but they're also cheap to run regardless,
        # so we let them through silently as today.
        #
        # Estimate avg block size on the sample, scale to full population.
        # Trigger only when confidence_required (default True) -- caller
        # opts out via confidence_required=False to keep today's
        # "warn-and-run" behavior on degenerate blocking.
        #
        # #715 reopened: this guard now handles ONLY the NON-RED
        # degenerate-blocking case. Every committed-RED entry (including
        # RED + no-blocking-keys) is already decided by the reconciled
        # RED-refuse gate ABOVE -- which either raised (default) or, when
        # allow_red_config=True, deliberately let the RED config through to
        # warn-and-run. Re-raising here on a RED entry would (a) double-gate
        # and (b) ignore allow_red_config. So skip this block entirely when
        # the committed profile is RED.
        if confidence_required and n_rows >= REFUSE_AT_N and not _committed_red:
            from goldenmatch.core.blocking_candidates import (
                degenerate_guard_max_avg_block_size,
                degenerate_guard_threshold,
                estimate_avg_block_size,
            )
            _blocking = best_entry.config.blocking
            _profile_red = best_entry.profile.health() == HealthVerdict.RED
            # #417 follow-up: catch the "no blocking configured" case.
            # An empty blocking.keys or `blocking is None` at >= REFUSE_AT_N
            # ships a config that downstream sync interprets as a single
            # mega-block (key='1', size=n_rows). The original guard's
            # precondition required keys to be non-empty BEFORE running the
            # estimator -- exactly the case the guard exists for.
            #
            # Gated on profile health RED to match the existing health
            # gate's intent: trust the profile's GREEN/YELLOW signal even
            # if config.blocking looks degenerate (the profile measured
            # real block-size distribution from the iteration sample;
            # config.blocking might be empty because the matchkey path
            # didn't need it).
            _no_blocking_keys = _blocking_is_keyless(_blocking)
            if _no_blocking_keys and _profile_red:
                logger.warning(
                    "BLOCKING_DEGENERATE guard fired: committed config has "
                    "no blocking keys at n_rows=%d (>= REFUSE_AT_N=%d) "
                    "AND profile is RED. Downstream sync would scan every "
                    "row as one block. Pass an explicit GoldenMatchConfig "
                    "with blocking.keys or re-call with "
                    "confidence_required=False. See #417.",
                    n_rows, REFUSE_AT_N,
                )
                _LAST_CONTROLLER_RUN.set(history)
                raise ControllerNotConfidentError(
                    n_rows=n_rows,
                    failing_sub_profile="blocking",
                    stop_reason=StopReason.BLOCKING_DEGENERATE.name,
                )

            # Keys are present -- run the estimator-based guard. (Or keys
            # absent but profile not RED -- existing trust-the-profile path.)
            # #417 v3: when blocking.keys is empty, the downstream
            # streaming sync derives effective blocking from
            # matchkeys[0].fields (the user reported this behavior
            # producing a mega-block when matchkey is a sparse identity
            # column like NPI). Inspect those fields here too so the
            # guard sees the real blocking shape, not just the
            # explicit config.blocking.keys.
            _block_fields: list[str] = []
            if _blocking is not None and getattr(_blocking, "keys", None):
                for _key in _blocking.keys:
                    if _key.fields:
                        _block_fields.extend(_key.fields)
            elif _profile_red and not _carries_own_blocking_plan(_blocking):
                # No explicit blocking.keys; fall back to matchkeys[0]
                # so we catch the implicit-blocking degenerate case.
                #
                # #2488: ONLY for keys-driven strategies. A `token`/`lsh`/
                # `simhash`/`perceptual` config legitimately has empty `keys`
                # (their validators reject `keys`), and estimating their block
                # size from the MATCHKEY fields measures a blocking plan that is
                # not the configured one -- which condemned a working token plan
                # on Amazon-Google.
                _mks = best_entry.config.get_matchkeys() or []
                if _mks and _mks[0].fields:
                    _block_fields = [
                        f.field for f in _mks[0].fields if f.field
                    ]

            if _block_fields:
                _avg_block_size = estimate_avg_block_size(
                    sample, _block_fields, n_rows,
                )
                _too_small = _avg_block_size < degenerate_guard_threshold()
                # #417: mega-block case. When every row hashes to the
                # same blocking key, avg_block_size == n_rows. Catch it
                # before the downstream sync wedges in O(n^2) scoring.
                _too_large = _avg_block_size > degenerate_guard_max_avg_block_size()
                if _too_small or _too_large:
                    logger.warning(
                        "BLOCKING_DEGENERATE guard fired: avg_block_size=%.1f "
                        "(too_small=%s, too_large=%s, fields=%s). See #417.",
                        _avg_block_size, _too_small, _too_large, _block_fields,
                    )
                    _LAST_CONTROLLER_RUN.set(history)
                    raise ControllerNotConfidentError(
                        n_rows=n_rows,
                        failing_sub_profile="blocking",
                        stop_reason=StopReason.BLOCKING_DEGENERATE.name,
                    )
            elif _blocking is not None and _blocking.keys and _profile_red:
                # Keys exist but every key has empty `fields` AND profile
                # is RED -- another degenerate shape.
                logger.warning(
                    "BLOCKING_DEGENERATE guard fired: blocking keys present "
                    "but every key has empty `fields` at n_rows=%d. See #417.",
                    n_rows,
                )
                _LAST_CONTROLLER_RUN.set(history)
                raise ControllerNotConfidentError(
                    n_rows=n_rows,
                    failing_sub_profile="blocking",
                    stop_reason=StopReason.BLOCKING_DEGENERATE.name,
                )

        # Task 6.1: stamp committed profile with eager column_priors + indicators.
        import dataclasses

        from goldenmatch.core.complexity_profile import IndicatorsProfile

        blocking_col: str | None = None
        if best_entry.config.blocking and best_entry.config.blocking.keys:
            _bk = best_entry.config.blocking.keys[0]
            if _bk.fields:
                blocking_col = _bk.fields[0]

        full_pop_hits = (
            ctx._memo.get(("full_pop_matchkey_hits", blocking_col))
            if blocking_col else None
        )
        cross_blocking_overlap_val: float | None = None
        for _mk, _mv in ctx._memo.items():
            if _mk[0] == "cross_blocking_overlap":
                cross_blocking_overlap_val = _mv
                break

        _stamped_data = dataclasses.replace(
            best_entry.profile.data,
            column_priors=column_priors,
        )
        _stamped_indicators = IndicatorsProfile(
            full_pop_matchkey_hit_rate=(
                float(full_pop_hits) if full_pop_hits is not None else None
            ),
            cross_blocking_overlap=cross_blocking_overlap_val,
        )
        _stamped_profile = dataclasses.replace(
            best_entry.profile,
            data=_stamped_data,
            indicators=_stamped_indicators,
        )
        # Zero-label Phase 2 (env-gated, optional): measure perturbation
        # stability of the committed config on the sample and attach it to the
        # zero_label profile. Adds compute (extra sample re-runs), so off by
        # default; fail-soft (None when not perturbable / errored).
        if (os.environ.get("GOLDENMATCH_AUTOCONFIG_ZERO_LABEL_STABILITY", "0") == "1"
                and _stamped_profile.zero_label is not None):
            _stab = self._perturbation_stability(
                best_entry.config, sample, sample_ref, _stamped_profile,
            )
            if _stab is not None:
                _stamped_profile = dataclasses.replace(
                    _stamped_profile,
                    zero_label=dataclasses.replace(
                        _stamped_profile.zero_label, perturbation_stability=_stab,
                    ),
                )
        best_entry = dataclasses.replace(best_entry, profile=_stamped_profile)
        if best_entry.iteration >= 0 and best_entry.iteration < len(history.entries):
            history.entries[best_entry.iteration] = best_entry
        elif best_entry.iteration < 0:
            # v0 virtual entry (iteration=-1) lives at the END of
            # history.entries (appended above after the iteration loop).
            # Find it by attribute and replace in-place so downstream
            # consumers of history.pick_committed() see the column_priors-
            # stamped profile. Without this, a v0 commit (PR #197 fix for
            # issue #195) leaves an unstamped profile in history and any
            # caller that re-runs pick_committed() gets a profile with no
            # column_priors / no indicators populated.
            for _i, _e in enumerate(history.entries):
                if _e.iteration == best_entry.iteration:
                    history.entries[_i] = best_entry
                    break

        committed_health = best_entry.profile.health()
        iter_label = "v0" if best_entry.iteration == -1 else str(best_entry.iteration)
        if committed_health == HealthVerdict.RED:
            failing = _first_red_subprofile(best_entry.profile)
            logger.warning(
                "auto-config committed best-effort RED config "
                "(iter=%s, stop_reason=%s, failing_subprofile=%s); "
                "downstream pipeline will run but output may be low-precision",
                iter_label,
                history.stop_reason.name if history.stop_reason else "unset",
                failing,
            )
        elif committed_health == HealthVerdict.YELLOW:
            logger.info(
                "auto-config committed YELLOW config "
                "(iter=%s, stop_reason=%s)",
                iter_label,
                history.stop_reason.name if history.stop_reason else "unset",
            )
        # health == GREEN: silent success

        # The user-facing verdict (ADR 0071): the run summary's "Confidence:" line,
        # and a GM-W002 notice when the controller could not reach a config it trusts.
        try:
            from goldenmatch.output.contract.run import notice, record_confidence

            _level = {
                HealthVerdict.GREEN: "green",
                HealthVerdict.YELLOW: "amber",
                HealthVerdict.RED: "red",
            }[committed_health]
            record_confidence(
                _level, _first_subprofile_at(best_entry.profile, committed_health)
            )
            if committed_health == HealthVerdict.RED:
                notice("GM-W002")
        except Exception:  # noqa: BLE001 - reporting must never break auto-config
            logger.debug("could not record the auto-config verdict", exc_info=True)

        # Post-iteration: decorate committed config with LLM scorer if appropriate.
        # This runs ONCE, outside the iteration loop, so it never competes with
        # structural rules for the iteration budget.
        # #3014: only with the caller's opt-in. `llm_auto` (default False) is the
        # documented switch for auto-config enabling the LLM scorer; this used to
        # fire on an API key alone, so anyone with OPENAI_API_KEY set for any
        # reason got per-pair LLM calls -- and the bill -- without asking.
        committed_config = best_entry.config
        if (v0_kwargs or {}).get("llm_auto"):
            committed_config = self._maybe_decorate_with_llm_scorer(
                committed_config, best_entry.profile,
            )

        # #2637: write the RESOLVED FS link cutoff onto the committed config.
        self._stamp_resolved_link_thresholds(committed_config)

        # ── Controller v3 planner (phase 2): pick execution plan based on the
        # committed profile + runtime introspection. Phase 2 lands with an
        # empty rule list (no behavior change); phases 3-6 register rules.
        from goldenmatch.core.autoconfig_planner import apply_planner_rules
        from goldenmatch.core.autoconfig_planner_rules import DEFAULT_RULES
        from goldenmatch.core.cluster_profile import capture_cluster_profile
        from goldenmatch.core.distributed_routing_rules import (
            apply_distributed_routing,
            enforce_routing,
        )
        from goldenmatch.core.runtime_profile import capture_runtime_profile

        runtime = capture_runtime_profile()
        # Pick the blocking signal the planner reasons over. Spec 2026-06-06
        # §Phase 1 (measure, don't extrapolate): at thinking/einstein effort,
        # run real blocking on the FULL frame (the cheap op — scoring was the
        # bottleneck, not blocking) so the rung is chosen off measured pair
        # counts, killing the wrong-rung-on-skewed-data failure. normal/fast
        # (and the distributed path, where a full-frame blocking pass would
        # defeat the no-materialization invariant) keep the linear
        # extrapolation. Any measurement failure falls back to extrapolation.
        committed_profile = best_entry.profile
        measured_blocking = None
        # F2 (spec 2026-06-22): full-frame measurement is now cheap (F1's
        # vectorized static fast path: ~6 ms @ 1M, ~49 ms @ 10M), so default it on
        # for the common `normal` tier too — not just thinking/einstein. Previously
        # normal/fast fell back to linear extrapolation, which under-counts pairs by
        # the sampling fraction (up to ~500x at 10M) and under-provisions the
        # backend. Lower tiers measure only when the cheap fast path applies
        # (strategy="static") and the frame is under the budget-backstop ceiling;
        # thinking/einstein always measure (their wall budget absorbs the slow
        # build_blocks fallback for non-static / oversized-split configs).
        # Distributed always extrapolates (a full-frame pass would defeat its
        # no-materialization invariant). Any measurement failure falls back too.
        _blocking_cfg = getattr(committed_config, "blocking", None)
        # "static" here means "a vectorized block-size path applies", which now
        # includes multi_pass via `_fast_multi_pass_block_sizes` (N static
        # passes, vectorized per pass). multi_pass is the common zero-config
        # shape, so restricting this to plain static meant zero-config never
        # measured and always extrapolated from the sample.
        _is_static = (
            _blocking_cfg is not None
            and getattr(_blocking_cfg, "strategy", "static") in ("static", "multi_pass")
        )
        if _should_measure_blocking(
            planning_effort=planning_effort,
            distributed=distributed,
            is_static=_is_static,
            n_rows=n_rows,
        ):
            try:
                from goldenmatch.core.blocker import measure_blocking_profile
                measured_blocking = measure_blocking_profile(df, committed_config)
            except Exception:
                logger.debug(
                    "Phase-1 full-blocking measurement failed; "
                    "falling back to extrapolation.",
                    exc_info=True,
                )
                measured_blocking = None

        if measured_blocking is not None:
            profile_for_planner = dataclasses.replace(
                committed_profile, blocking=measured_blocking
            )
            logger.info(
                "auto-config(planning_effort=%s): measured %d candidate pairs on "
                "full data (%d rows) for plan selection instead of extrapolating.",
                planning_effort,
                measured_blocking.estimated_pair_count,
                n_rows,
            )
        elif committed_profile.meta.is_sample and committed_profile.meta.sample_size > 0:
            # Extrapolate the committed (sample) blocking profile to full-row
            # count so the planner rules see signals at full scale.
            blocking_full = committed_profile.blocking.extrapolate_to(
                n_rows_sample=committed_profile.meta.sample_size,
                n_rows_full=n_rows,
            )
            profile_for_planner = dataclasses.replace(committed_profile, blocking=blocking_full)
        else:
            profile_for_planner = committed_profile

        # Rule 7 (user_override) consumes ``context["user_backend"]``.
        # auto_configure_df does not yet expose a ``backend`` kwarg, so the
        # signal is always None here -- Rule 7 stays a no-op in production
        # until the kwarg lands. Threading the context now means the
        # infrastructure is in place and rule_user_override is unit-testable
        # in isolation.
        plan = apply_planner_rules(
            profile=profile_for_planner,
            runtime=runtime,
            n_rows_full=n_rows,
            rules=DEFAULT_RULES,
            context={"user_backend": None},
        )
        # Distributed-routing post-pass. Single-box by default (no Ray), so
        # behavior-preserving; it populates the per-stage routing trace and
        # refuses a slow-path override at scale unless allow_slow_path is set.
        cluster = capture_cluster_profile()
        plan = apply_distributed_routing(
            plan,
            runtime=runtime,
            cluster=cluster,
            n_rows_full=n_rows,
            estimated_pair_count=profile_for_planner.blocking.estimated_pair_count,
            routing_config=getattr(committed_config, "distributed_routing", None),
        )
        enforce_routing(
            plan,
            n_rows=n_rows,
            allow_slow_path=getattr(committed_config, "allow_slow_path", False),
        )
        # Throughput overlay (#1083): when throughput tier is enabled, override
        # committed blocking with sketch-based blocking and wrap the base plan.
        _throughput_cfg = getattr(throughput, "enabled", False) and throughput or None
        if _throughput_cfg and getattr(_throughput_cfg, "enabled", False):
            try:
                from goldenmatch.core.autoconfig import _throughput_blocking, profile_columns
                from goldenmatch.core.autoconfig_planner import apply_throughput_overlay
                from goldenmatch.core.throughput_verify import metric_and_signature_len
                _tp_profiles = profile_columns(init_sample)
                _tp_blk = _throughput_blocking(_tp_profiles, committed_config)
                committed_config.blocking = _tp_blk
                _tp_metric, _tp_siglen = metric_and_signature_len(_tp_blk)
                plan = apply_throughput_overlay(
                    plan, _throughput_cfg, metric=_tp_metric, signature_len=_tp_siglen
                )
            except Exception:
                logger.debug("Throughput overlay failed; skipping.", exc_info=True)
        plan.apply_to(committed_config)
        history.execution_plan = plan

        # Fused-match routing post-step (spec 2026-07-09). Runs AFTER the backend
        # plan is chosen (native OR Python) -- fused match is a whole-stage
        # short-circuit, orthogonal to backend selection; the chosen backend is
        # the fallback when fused declines. Deliberately NOT a DEFAULT_RULES rule:
        # the native autoconfig kernel short-circuits those, so a rule there would
        # be dead under native-default-on autoconfig. `needs_artifacts` folds the
        # caller-intent hint (`fused_match_allowed`, threaded from _api.py; absent
        # => default-deny) with the config-driven divergence gate.
        import dataclasses

        from goldenmatch.core.fused_routing import (
            config_needs_artifacts,
            maybe_route_fused_match,
        )
        _needs_art = (not fused_match_allowed) or config_needs_artifacts(committed_config)
        # Use the AUTHORITATIVE full-data row count, NOT the loop-local `n_rows`:
        # on the GREEN stop path `n_rows` is rebound to the SAMPLE height
        # (`profile_n.data.n_rows`, ~line 837), which would under-estimate classic
        # peak RSS and silently suppress routing on a large clean dataset that
        # greens on its sample -- exactly the capacity-survival target.
        # `_current_run_full_n_rows` is stashed once at run() entry (df.height /
        # df.count()) and never rebound. Same source line 1788 reads for profiles.
        _full_n_rows = getattr(self, "_current_run_full_n_rows", None) or n_rows
        if maybe_route_fused_match(
            config=committed_config,
            profile=profile_for_planner,
            runtime=runtime,
            n_rows=_full_n_rows,
            needs_artifacts=_needs_art,
        ):
            plan = dataclasses.replace(
                plan,
                use_fused_match=True,
                rule_name=(
                    f"{plan.rule_name}+fused_match_post_step"
                    if plan.rule_name
                    else "fused_match_post_step"
                ),
            )
            plan.apply_to(committed_config)
            history.execution_plan = plan

        # Fix 4: When skip_finalize=True (called from _api zero-config path),
        # OR when running on a distributed dataset (Phase 2: _finalize takes a
        # Polars DataFrame; distributing finalize is Phase 3),
        # skip the full-data _finalize run. Return the best sample profile.
        if skip_finalize or distributed:
            # Return the best sample profile in lieu of a full-data profile.
            # history.full_vs_sample_drift is left None (drift not computed).
            # For the distributed path, pass init_sample to _record_run so
            # profile_signature can build a shape hash from column names/dtypes.
            _record_df = init_sample if distributed else df  # type: ignore[assignment]
            self._record_run(_record_df, reference, best_entry, history)
            _LAST_CONTROLLER_RUN.set(history)
            return committed_config, best_entry.profile, history

        # Finalize on full data (Task 4.3)
        profile_full = self._finalize(committed_config, df, reference)  # type: ignore[arg-type]
        # Stamp full-data profile with eager column_priors + indicators too.
        _full_stamped_data = dataclasses.replace(
            profile_full.data,
            column_priors=column_priors,
        )
        profile_full = dataclasses.replace(
            profile_full,
            data=_full_stamped_data,
            indicators=_stamped_indicators,
        )
        # Carry the sample-measured zero-label perturbation_stability (set on the
        # committed sample profile under the env flag) onto the full-data profile
        # so it survives on the returned profile. No-op when not measured.
        _committed_zl = best_entry.profile.zero_label
        if (_committed_zl is not None
                and _committed_zl.perturbation_stability is not None
                and profile_full.zero_label is not None):
            profile_full = dataclasses.replace(
                profile_full,
                zero_label=dataclasses.replace(
                    profile_full.zero_label,
                    perturbation_stability=_committed_zl.perturbation_stability,
                ),
            )
        # Drift detection
        sample_vec = best_entry.profile.normalized_signal_vector()
        full_vec = profile_full.normalized_signal_vector()
        drift = sum(abs(a - b) for a, b in zip(sample_vec, full_vec))
        history.full_vs_sample_drift = drift

        self._record_run(df, reference, best_entry, history)  # type: ignore[arg-type]
        _LAST_CONTROLLER_RUN.set(history)
        return committed_config, profile_full, history

    # ---- Internals --------------------------------------------------------
    def _initial_config(
        self,
        df: pl.DataFrame,
        *,
        reference: pl.DataFrame | None,
        v0_kwargs: dict | None = None,
        n_rows_full: int | None = None,
    ) -> GoldenMatchConfig:
        """Return the starting config for the controller iteration loop.

        Consults cross-run memory first: if a previous successful run with the
        same data-shape signature exists, return that cached config directly
        (skipping the legacy heuristic).  Falls back to the legacy heuristic
        when no memory hit is found.

        ``v0_kwargs`` are threaded through to ``_legacy_auto_configure_v0`` so
        that callers of ``auto_configure_df(strict=True, llm_auto=True, ...)``
        have their kwargs honoured in the initial heuristic pass.

        Today's heuristic lives in core/autoconfig.py::auto_configure_df.
        Task 5.1 will refactor that function to call the controller; until
        then, we re-import and call it (it does not yet recurse via the
        controller).
        """
        # Tier 4: consult cross-run memory before falling back to legacy heuristic
        if self._memory is not None:
            mode = "match" if reference is not None else "dedupe"
            sig = profile_signature(df, mode=mode)
            hit = self._memory.lookup_best_with_date(sig)
            if hit is not None:
                cached, stored_at = hit
                logger.info(
                    "auto-config: using a remembered config from %s for this data "
                    "shape (signature %s); set GOLDENMATCH_AUTOCONFIG_MEMORY=0 to "
                    "re-derive it",
                    stored_at[:10], sig,
                )
                return cached

        # Late import to avoid circulars
        from goldenmatch.core.autoconfig import _legacy_auto_configure_v0 as _legacy

        kw = dict(v0_kwargs or {})
        # #410: thread the full-population row count into v0 so the
        # blocking-candidate gate (build_blocking) can Chao1-project
        # the sample's cardinality to full scale. Without this, v0
        # reads df.height (the SAMPLE's height) as total_rows and the
        # gate's Chao1 short-circuit fires (sample_n == full_n).
        if n_rows_full is not None and "n_rows_full" not in kw:
            kw["n_rows_full"] = n_rows_full

        # The legacy function does not (yet) accept a `reference` kwarg; for
        # match-mode we call it on the concatenated frame as a v0 stand-in.
        # Task 5.1 will plumb reference through properly; this is a
        # placeholder that produces a workable starting config.
        if reference is not None:
            try:
                from goldenmatch.core.frame import concat_frames, to_frame

                # relaxed=True == polars vertical_relaxed == arrow permissive;
                # .native keeps the current polars-in/polars-out contract while
                # making the site backend-agnostic for the boundary flip.
                merged = concat_frames(
                    [to_frame(df), to_frame(reference)], relaxed=True
                ).native
            except Exception:
                merged = df
            return _legacy(merged, **kw)
        return _legacy(df, **kw)

    def _take_sample(
        self, df: pl.DataFrame, *, reference: pl.DataFrame | None
    ) -> tuple[pl.DataFrame, pl.DataFrame | None]:
        """Uniform random sample with a deterministic seed derived from data shape.

        Below ``sample_skip_below`` rows → returns full data unchanged.
        Above that threshold → samples exactly ``sample_size_default`` rows.
        Seed = hash of (n_rows, column names) for reproducibility across runs
        with the same schema.

        Match mode samples target and reference independently with the same rules.

        # TODO(autoconfig-v2): replace with stratified sampling (e.g. by blocking-key
        # group) to ensure rare subgroups are represented in the sample and the
        # profile more faithfully reflects full-data behaviour.
        """
        target_sample = self._sample_one(df)
        ref_sample = self._sample_one(reference) if reference is not None else None
        return target_sample, ref_sample

    def _yellow_sentinel_profile(
        self, n_rows: int, user_cols: list[str]
    ) -> ComplexityProfile:
        """Build a ComplexityProfile that rolls up to YELLOW.

        Used for the pathological short-circuit paths (single-row, single-column)
        where no pipeline run occurred. Sub-profiles are set to their minimum
        non-RED values so the rollup is driven by the DataProfile verdict (YELLOW
        for n_cols==1 or uniform column types).
        """
        from goldenmatch.core.complexity_profile import (
            BlockingProfile,
            ScoringProfile,
        )
        # BlockingProfile: avoid RED by faking one block with good reduction
        blocking = BlockingProfile(
            n_blocks=max(n_rows, 1),
            total_comparisons=max(n_rows, 1),
            reduction_ratio=0.9,
            block_sizes_p50=1,
            block_sizes_p95=1,
            block_sizes_p99=1,
            block_sizes_max=1,
            singleton_block_count=0,
            oversized_block_count=0,
        )
        # ScoringProfile: avoid RED by providing non-zero mass/dip.
        # Set candidates_compared=1 as a nominal sentinel so ScoringProfile.health()
        # doesn't return RED on the "candidates_compared==0" guard.  The actual
        # scoring didn't run for these pathological-input short-circuit paths.
        scoring = ScoringProfile(
            n_pairs_scored=0,
            candidates_compared=1,
            dip_statistic=0.01,
            mass_above_threshold=0.01,
            mass_in_borderline=0.0,
        )
        return ComplexityProfile(
            data=DataProfile(
                n_rows=n_rows, n_cols=len(user_cols),
                column_types={c: "unknown" for c in user_cols},
            ),
            blocking=blocking,
            scoring=scoring,
        )

    def _sample_one(self, df: pl.DataFrame) -> pl.DataFrame:
        from goldenmatch.core.frame import to_frame as _tf

        _height = _tf(df).height  # arrow-port: pa.Table has no .height
        if _height < self.budget.sample_skip_below:
            return df
        seed = self._seed_for(df)
        n = min(self.budget.sample_size_default, _height)

        # #131: stratified sampling. When a mid-cardinality column is
        # available (typically zip, state, or similar blocking-shaped
        # column), stratify by it so rare values get representation.
        # Random sampling under-represents the long-tail on heavy-tailed
        # distributions, skewing the controller's cardinality estimates.
        if os.environ.get("GOLDENMATCH_AUTOCONFIG_SAMPLE_STRATEGY", "").lower() != "random":
            strat_key = _pick_stratification_key(df)
            if strat_key is not None:
                return _stratified_sample(
                    df, strat_key, n,
                    min_per_stratum=10, seed=seed,
                )

        # shuffle=False keeps row order; we want diverse coverage so
        # shuffle=True. (W3e: seam sample -- statistical per-backend contract.)
        from goldenmatch.core.frame import to_frame

        return to_frame(df).sample(n, seed=seed, shuffle=True).native

    def _seed_for(self, df: pl.DataFrame) -> int:
        """Hash of data shape for reproducible sampling."""
        from goldenmatch.core.frame import to_frame as _tf

        _f = _tf(df)  # arrow-port: .height/.columns via the seam
        key = f"{_f.height}|{','.join(_f.columns)}".encode()
        digest = hashlib.sha256(key).hexdigest()
        return int(digest[:8], 16)

    def _run_pipeline_sample(
        self,
        sample: pl.DataFrame,
        reference: pl.DataFrame | None,
        config: GoldenMatchConfig,
        *,
        _prep_store: PreparedRecordStore | None = None,
    ) -> None:
        """Run the lightweight pipeline (blocking → score → cluster) on the sample.

        Uses ``run_dedupe_df`` / ``run_match_df`` directly so the same instrumented
        stages run; the active ``profile_capture()`` collects sub-profiles.

        ``_prep_store``: when supplied (Phase 3 controller path), threaded through
        to ``run_dedupe_df`` so all iterations within one controller.run() call share
        the same DuckDB-backed prepared-record store. The caller (controller.run)
        owns the store lifecycle.
        """
        from goldenmatch.core.pipeline import run_dedupe_df, run_match_df

        # Arrow-native zero-config: route an ARROW sample's dedupe to the bucket
        # scorer (arrow-native, Polars-free) rather than the legacy fuzzy scorer
        # (`find_fuzzy_matches`/`_score_one_block`, which does `.to_dicts()` and is
        # not arrow-ported). bucket produces identical clusters at 1k-60k (#526)
        # and the controller sample is <=20K, so this is cluster-equivalent for
        # the sample profile. A polars / ray sample is untouched (byte-identical).
        config = self._maybe_bucket_route_arrow(sample, config)
        config = _silence_quality_announcement(config)
        if reference is None:
            _res = run_dedupe_df(sample, config=config, _prep_store=_prep_store)
        else:
            _res = run_match_df(sample, reference, config=config)
        # #2637: keep the RESOLVED FS link cutoff and its provenance from this
        # sample run. `_stamp_resolved_link_thresholds` writes it onto the
        # committed config so the cutoff stops being implicit. Reading it here
        # is the only place it is available: `resolve_thresholds` runs inside
        # the pipeline, after auto-config has already produced the config, so
        # nothing upstream can know the number.
        try:
            self._last_fs_link_thresholds = dict(
                (_res or {}).get("fs_link_thresholds") or {}
            )
        except Exception:  # noqa: BLE001 - telemetry must never fail a run
            self._last_fs_link_thresholds = {}

    def _stamp_resolved_link_thresholds(self, config: GoldenMatchConfig) -> None:
        """Write the resolved FS link cutoff onto the committed config (#2637).

        A probabilistic matchkey cuts on ``link_threshold``. Auto-config never
        set it, so the number was resolved three layers down at scoring time by
        ``resolve_thresholds`` (explicit > EM-calibrated > fixed default) and the
        config it handed back was SILENT about the single most consequential
        Fellegi-Sunter decision. Two costs, both measured in #2636:

        - ``mk.cutoff`` was ``None``, so ``_perturbable_matchkeys`` was empty and
          ``ThresholdShift`` returned ``None``. The healer's only FS-specific
          lever was inert on every auto-config FS config (verified on 4 of 4
          datasets), and ``threshold_perturbations`` yielded nothing, leaving
          ``perturbation_stability`` permanently unmeasured on this path.
        - the user in #2483 swept a field that does not cut and measured nothing,
          with no way to see that no decision had ever been made.

        Only ``calibrated`` is stamped. ``configured`` means the user set it
        and must not be overwritten; ``fallback`` means NOTHING decided the
        value, and stamping it is not behaviour-neutral -- see the note on
        ``stampable`` below, which cost pairwise precision 0.9308 vs 0.9992 at
        person@100K by pinning the cutoff to a sample-derived default and
        skipping the full-data refit.

        Silent no-op when the sample run recorded nothing (non-probabilistic
        configs, or a path that never reached FS scoring) -- a missing
        measurement must not invent a cutoff, which would be exactly the
        fabricated-default problem this exists to remove.
        """
        recorded = getattr(self, "_last_fs_link_thresholds", None)
        if not recorded:
            return
        from goldenmatch.core.probabilistic import (
            LINK_THRESHOLD_CALIBRATED,
        )
        # CALIBRATED only. Stamping a FALLBACK is stamping "nothing decided
        # this" as though it were a decision, and it is not behaviour-neutral:
        # once `link_threshold` is set the value counts as `configured`, so the
        # full-data run SKIPS the threshold refit (`reason:
        # explicit-link-threshold`) and is pinned to a number derived from a ~6K
        # sample.
        #
        # Measured, person@10K zero-config, identical in every other respect:
        #
        #     stamped fallback 0.50   P 0.9947  R 1.0000  F1 0.9973
        #     left None (refit runs)  P 1.0000  R 0.9979  F1 0.9990
        #
        # The second is byte-identical to the probabilistic lane. At 100K the
        # same pin costs precision 0.9308 vs 0.9992. A calibrated value IS a
        # real data-driven decision and is still stamped, so #2637's lever
        # (mk.cutoff reachable -> ThresholdShift / perturbation_stability live)
        # survives wherever a decision actually happened.
        stampable = (LINK_THRESHOLD_CALIBRATED,)
        for mk in config.get_matchkeys():
            if getattr(mk, "type", None) != "probabilistic":
                continue
            if mk.link_threshold is not None:
                continue  # user's own value; never overwrite
            entry = recorded.get(mk.name)
            if not isinstance(entry, dict):
                continue
            value = entry.get("link_threshold")
            if value is None:
                continue
            try:
                resolved = float(value)
            except (TypeError, ValueError):
                continue
            source = entry.get("source")

            # ALWAYS record what got used, whatever chose it. This field is a
            # RECORD, not a decision: `resolve_thresholds` never reads it, so
            # writing it cannot pin the cutoff or skip the full-data refit, and
            # the fallback half of #2637 closes without reopening the incident
            # the `calibrated`-only narrowing was added to fix. It is what makes
            # `mk.perturbation_basis` non-None, which is what puts
            # `ThresholdShift` and `perturbation_stability` back in reach on a
            # zero-config FS run -- inert on 4 of 4 datasets before this.
            mk.link_threshold_observed = resolved

            # And stamp the OPERATIVE field only when something about this data
            # actually decided the number.
            if source in stampable:
                mk.link_threshold = resolved
            logger.info(
                "auto-config: recorded resolved link_threshold=%.4f on matchkey "
                "%r (source=%s, operative=%s) so the cutoff is explicit and "
                "tunable (#2637)",
                resolved, mk.name, source, source in stampable,
            )

    @staticmethod
    def _maybe_bucket_route_arrow(
        sample: Any, config: GoldenMatchConfig
    ) -> GoldenMatchConfig:
        """Force ``backend='bucket'`` when ``sample`` is a bare Arrow table.

        The bucket scorer is the arrow-native, Polars-free scoring path; the
        legacy fuzzy scorer is not arrow-ported. No-op for polars / ray samples
        and when the config already targets bucket.
        """
        from goldenmatch.core.frame import (
            is_polars_dataframe,
            is_polars_lazyframe,
        )
        from goldenmatch.distributed._utils import is_ray_dataset

        if (
            config.backend == "bucket"
            or is_polars_dataframe(sample)
            or is_polars_lazyframe(sample)
            or is_ray_dataset(sample)
        ):
            return config
        return config.model_copy(update={"backend": "bucket"})

    def _perturbation_stability(
        self,
        config: GoldenMatchConfig,
        sample: pl.DataFrame,
        reference: pl.DataFrame | None,
        base_profile: ComplexityProfile,
    ) -> float | None:
        """Zero-label Phase 2 (env-gated, optional): re-run threshold ±0.05
        perturbations on the sample and measure profile drift -> stability in
        [0, 1]. Fail-soft (skips an erroring perturbation; returns None when
        nothing is perturbable). Adds compute, so the caller only invokes this
        under GOLDENMATCH_AUTOCONFIG_ZERO_LABEL_STABILITY=1. Uses iteration=-2
        so the random-pair probe (iteration >= 0) is skipped.
        """
        from goldenmatch.core.profile_emitter import profile_capture
        from goldenmatch.core.zero_label_confidence import (
            perturbation_stability,
            threshold_perturbations,
        )

        variants = threshold_perturbations(config)
        if not variants:
            return None
        profiles: list[ComplexityProfile] = []
        for pconf in variants:
            try:
                with profile_capture() as emitter:
                    self._run_pipeline_sample(sample, reference, pconf)
                profiles.append(self._assemble_profile(
                    emitter, df=sample, iteration=-2, reference=reference, config=pconf,
                ))
            except Exception:  # noqa: BLE001 - fail-soft diagnostic
                continue
        return perturbation_stability(base_profile, profiles)

    def _compute_recall_probe(
        self,
        sample: pl.DataFrame,
        config: GoldenMatchConfig,
        *,
        n_samples: int = 100,
    ) -> float | None:
        """Score N random pairs (i, j with i != j, uniform from the sample) using
        the first weighted matchkey's scoring logic. Returns the fraction whose
        weighted score is >= the matchkey's threshold.

        A high rate (e.g. > 0.05) suggests the blocking is excluding real matches:
        if random non-blocked pairs match, the blocking key is over-restricting.

        Returns None when no weighted matchkey is configured or the sample is
        too small to probe meaningfully.
        """
        import random

        from goldenmatch.core.scorer import score_field
        from goldenmatch.utils.transforms import apply_transforms

        weighted_mk = next(
            (mk for mk in (config.matchkeys or []) if mk.type == "weighted"), None,
        )
        if weighted_mk is None:
            return None
        from goldenmatch.core.frame import to_frame as _tf

        _sf = _tf(sample)  # arrow-port: seam .height + select_dicts (pa.Table has no .to_dicts)
        if _sf.height < 4:
            return None

        threshold = weighted_mk.threshold or 0.7
        rng = random.Random(self._seed_for(sample))
        n_rows = _sf.height
        rows = _sf.select_dicts(_sf.columns)

        above = 0
        total = 0
        attempts = 0
        target = min(n_samples, n_rows * (n_rows - 1) // 2)
        while total < target and attempts < target * 4:
            attempts += 1
            i = rng.randrange(n_rows)
            j = rng.randrange(n_rows)
            if i == j:
                continue
            weighted_sum = 0.0
            weight_sum = 0.0
            for f in (weighted_mk.fields or []):
                if f.scorer is None or f.field is None:
                    continue
                # Map composite/compound scorers to a single-pair-friendly fallback.
                # 'ensemble' is a block-level scorer (not supported by score_field);
                # use jaro_winkler as a close single-field proxy for the probe.
                _probe_scorer = f.scorer
                if _probe_scorer == "ensemble":
                    _probe_scorer = "jaro_winkler"
                val_i = apply_transforms(rows[i].get(f.field), f.transforms or [])
                val_j = apply_transforms(rows[j].get(f.field), f.transforms or [])
                try:
                    s = score_field(val_i, val_j, _probe_scorer)
                except (ValueError, Exception):
                    continue
                if s is None:
                    continue
                w = f.weight or 1.0
                weighted_sum += s * w
                weight_sum += w
            if weight_sum > 0:
                score = weighted_sum / weight_sum
                total += 1
                if score >= threshold:
                    above += 1
        return above / total if total else None

    def _assemble_profile(
        self,
        emitter: Any,
        *,
        df: pl.DataFrame,
        iteration: int,
        is_sample: bool = True,
        reference: pl.DataFrame | None = None,
        config: GoldenMatchConfig | None = None,
        full_n_rows: int | None = None,
    ) -> ComplexityProfile:
        """Build ComplexityProfile from emitter writes. Missing sub-profiles
        fall back to defaults computed from ``df`` (plus ``reference`` in match
        mode) so the rollup gets a real DataProfile.

        In match mode the DataProfile must reflect the *combined* target +
        reference frame because BlockingProfile is built over the combined
        frame.  Passing only the target sample causes ``n_rows`` to be ~half
        the true count, making ``rule_blocking_too_coarse``'s average block
        size calculation use the wrong denominator (Bug A).
        """
        import dataclasses

        from goldenmatch.core.complexity_profile import (
            BlockingProfile,
            ClusterProfile,
            DomainProfile,
            MatchkeyProfile,
            ProfileMeta,
            ScoringProfile,
        )
        from goldenmatch.core.frame import to_frame as _tf

        _df_height = _tf(df).height  # arrow-port: pa.Table has no .height

        data = emitter.data or self._compute_data_profile(df, reference=reference)
        # Stamp the full dataset row count when the caller knows it. Prefer
        # the explicit param; fall back to the controller's per-run stash
        # set at the entry of run() so iteration call sites don't all need
        # to thread it through. Chao1 in MatchkeyProfile.health() and
        # rule_matchkey_demote_high_cardinality_field need the full row
        # count to extrapolate sample cardinality correctly.
        effective_full_n_rows = (
            full_n_rows
            if full_n_rows is not None
            else getattr(self, "_current_run_full_n_rows", None)
        )
        if effective_full_n_rows is not None and data.n_full_rows != effective_full_n_rows:
            data = dataclasses.replace(data, n_full_rows=effective_full_n_rows)
        scoring = emitter.scoring or ScoringProfile()

        # Tier 1a: compute random-pair recall probe (only on real iterations, not the
        # finalize sentinel iteration=-1) and when a config is available.
        if iteration >= 0 and config is not None:
            probe_rate = self._compute_recall_probe(df, config)
            scoring = dataclasses.replace(scoring, random_pair_above_threshold_rate=probe_rate)

        profile = ComplexityProfile(
            data=data,
            domain=emitter.domain or DomainProfile(),
            matchkey=emitter.matchkey or MatchkeyProfile(),
            blocking=emitter.blocking or BlockingProfile(measured=False),
            scoring=scoring,
            cluster=emitter.cluster or ClusterProfile(),
            meta=ProfileMeta(
                iteration=iteration, is_sample=is_sample,
                sample_size=_df_height, n_rows_full=_df_height,
            ),
        )
        # Zero-label (ZeroER-inspired) confidence. Phase 1: observational only —
        # attached for reports/telemetry; NOT consumed by health() or
        # pick_committed() (commit selection is unchanged). See
        # docs/design/2026-05-25-zero-label-confidence-autoconfig-design.md.
        from goldenmatch.core.zero_label_confidence import compute_zero_label_confidence

        return dataclasses.replace(
            profile, zero_label=compute_zero_label_confidence(profile, config),
        )

    def _compute_data_profile(
        self, df: pl.DataFrame, reference: pl.DataFrame | None = None
    ) -> DataProfile:
        """Compute a real DataProfile from a DataFrame. Used as fallback when
        no pipeline stage emitted one (sample iterations don't go through
        the autoconfig column-profiling step).

        In match mode (``reference`` provided) the combined target+reference
        frame is used for statistics so that ``n_rows`` reflects the total
        record count seen by the blocking stage, not just the target half.
        If concatenation fails due to schema mismatch, falls back to target-only
        with a warning.
        """
        from goldenmatch.core.complexity_profile import DataProfile

        if reference is not None:
            try:
                from goldenmatch.core.frame import concat_frames, to_frame

                df = concat_frames(
                    [to_frame(df), to_frame(reference)], relaxed=True
                ).native
            except Exception as exc:
                logger.warning(
                    "match-mode n_rows fallback: concat target+reference failed (%s); "
                    "DataProfile will reflect target only",
                    exc,
                )

        from goldenmatch.core.frame import to_frame as _tf

        _f = _tf(df)  # arrow-port: seam .columns/.height
        user_cols = [c for c in _f.columns if not c.startswith("__")]
        n_rows = _f.height
        # W3c: shared seam-routed body with autoconfig._emit_data_profile
        # (the twins were byte-identical; mirror retired).
        from goldenmatch.core._profile_helpers import data_profile_column_stats

        (
            column_types,
            cardinality_ratio,
            null_rate,
            value_length_p50,
            value_length_p99,
        ) = data_profile_column_stats(df, user_cols)

        return DataProfile(
            n_rows=n_rows,
            n_cols=len(user_cols),
            column_types=column_types,  # pyright: ignore[reportArgumentType]  # runtime values match ColumnType literal set

            cardinality_ratio=cardinality_ratio,
            null_rate=null_rate,
            value_length_p50=value_length_p50,
            value_length_p99=value_length_p99,
        )

    def _finalize(
        self,
        config: GoldenMatchConfig,
        df: pl.DataFrame,
        reference: pl.DataFrame | None,
    ) -> ComplexityProfile:
        """Run the full pipeline on the full data with profile capture. Returns
        a ComplexityProfile reflecting actual full-data behavior. Drift vs the
        final sample profile is computed in run() and recorded on history.
        """
        from goldenmatch.core.profile_emitter import profile_capture
        with profile_capture() as emitter:
            self._run_pipeline_sample(df, reference, config)
        return self._assemble_profile(
            emitter, df=df, iteration=-1, is_sample=False,
            reference=reference, config=None,
        )

    def _maybe_decorate_with_llm_scorer(
        self,
        config: GoldenMatchConfig,
        profile: ComplexityProfile,
    ) -> GoldenMatchConfig:
        """If the committed profile is borderline-heavy AND an LLM API key is
        available, enable LLMScorerConfig on the committed config so the
        user-facing pipeline run uses per-pair LLM scoring on borderline pairs.

        This runs ONCE after the controller iteration loop commits, not inside
        the loop — so LLM decoration never competes with structural rules for
        the iteration budget. On DQbench, structural rules dominate every
        iteration; the old rule_enable_llm_scorer (position 10 in DEFAULT_RULES)
        never got a turn.

        Bounds (candidate_lo / candidate_hi / auto_threshold) track the weighted
        matchkey's threshold dynamically (Change B): with controller-lowered
        thresholds (~0.5 typical), the hardcoded 0.60–0.90 band was entirely
        above the score distribution and no LLM calls fired.
        """
        from goldenmatch.core.autoconfig_rules import _llm_api_key_available
        sp = profile.scoring
        # Only bail on a MEASURED zero (#2639). `candidates_compared` is 0
        # whenever scoring skipped its count loop -- which it does above 10,000
        # blocks -- so this early return was firing on every fine-grained shape
        # and the escalation was silently dead at exactly the scale it exists
        # for. When the count is unknown the `mass_in_borderline` check below
        # decides, and that one is computed over pairs that were actually
        # scored, so it cannot be satisfied by a run where nothing happened.
        if sp.candidates_counted and sp.candidates_compared == 0:
            return config
        if sp.mass_in_borderline < 0.10:
            return config
        if not _llm_api_key_available():
            return config
        if config.llm_scorer is not None and config.llm_scorer.enabled:
            return config

        # Find the weighted matchkey threshold
        weighted_mk = next(
            (mk for mk in (config.matchkeys or []) if mk.type == "weighted"),
            None,
        )
        if weighted_mk is None or weighted_mk.threshold is None:
            return config
        threshold = float(weighted_mk.threshold)

        # Adaptive bounds (Change 2, 2026-05-07):
        # When most of the above-threshold mass is borderline-confident (>0.5),
        # the LLM needs to inspect those high-scoring pairs to filter false
        # positives. Drop auto_threshold near 1.0 so the LLM sees them all.
        # Otherwise keep the standard band centered on the matchkey threshold.
        if sp.mass_in_borderline > 0.5:
            # Wide-open mode: LLM inspects almost everything above threshold.
            candidate_lo = max(0.0, threshold - 0.05)
            candidate_hi = 0.99    # very narrow auto-accept zone
            auto_threshold = 0.99
            mode = "wide"
        else:
            # Standard mode: straddle the threshold with more headroom above
            # (where pairs are more likely to be true matches worth verifying).
            candidate_lo = max(0.0, threshold - 0.10)
            candidate_hi = min(1.0, threshold + 0.20)
            auto_threshold = candidate_hi
            mode = "standard"

        from goldenmatch.config.schemas import BudgetConfig, LLMScorerConfig
        new_cfg = config.model_copy(update={
            "llm_scorer": LLMScorerConfig(
                enabled=True,
                candidate_lo=candidate_lo,
                candidate_hi=candidate_hi,
                auto_threshold=auto_threshold,
                budget=BudgetConfig(max_calls=500, max_cost_usd=1.0),
            ),
        })
        logger.info(
            "auto-config: enabling LLMScorerConfig (mode=%s) "
            "(mass_in_borderline=%.3f, threshold=%.2f, "
            "candidate_lo=%.2f, candidate_hi=%.2f, auto_threshold=%.2f)",
            mode, sp.mass_in_borderline, threshold,
            candidate_lo, candidate_hi, auto_threshold,
        )
        return new_cfg

    def _record_run(
        self,
        df: pl.DataFrame,
        reference: pl.DataFrame | None,
        best_entry: Any,
        history: RunHistory,
    ) -> None:
        """Persist the committed config to memory (if memory is configured).

        Only records when ``best_entry`` is not None (i.e. at least one
        healthy iteration completed). Only ``succeeded=True`` runs are
        retrievable via ``lookup_best``, so failed runs are stored but
        invisible to the cache lookup.
        """
        if self._memory is None or best_entry is None:
            return
        mode = "match" if reference is not None else "dedupe"
        sig = profile_signature(df, mode=mode)
        sp = best_entry.profile.scoring
        f1_proxy: float | None = None
        if sp.candidates_compared > 0:
            f1_proxy = sp.mass_above_threshold * (1.0 - sp.mass_in_borderline)
        succeeded = best_entry.profile.health() != HealthVerdict.RED
        try:
            self._memory.remember(
                sig,
                best_entry.config,
                succeeded=succeeded,
                n_iterations=history.iteration,
                f1_proxy=f1_proxy,
            )
            logger.debug(
                "auto-config: recorded run to memory (sig=%s, succeeded=%s, f1_proxy=%s)",
                sig, succeeded, f1_proxy,
            )
        except Exception as exc:
            logger.warning("auto-config: failed to record run to memory: %s", exc)


def _silence_quality_announcement(config: GoldenMatchConfig) -> GoldenMatchConfig:
    """Return ``config`` with the GoldenCheck scan set to ``silent`` for a sample run.

    Every auto-config iteration runs the pipeline on a sample, and each run's
    quality scan printed "GoldenCheck: scanning data quality..." -- six times for
    one ``gm.dedupe`` on a 12-row file (#2997), each describing a sample rather
    than the user's data. Fixes still apply, so the sample profile is unchanged;
    only the announcement is dropped. The caller's config is not mutated, so the
    committed config's real run still announces once. A disabled scan is left
    disabled.
    """
    from goldenmatch.config.schemas import QualityConfig

    quality = config.quality
    if quality is None:
        silenced = QualityConfig(mode="silent")
    elif quality.mode == "announced":
        silenced = quality.model_copy(update={"mode": "silent"})
    else:
        return config
    return config.model_copy(update={"quality": silenced})
