"""RunHistory + audit-trail dataclasses for AutoConfigController.

Spec: docs/superpowers/specs/2026-05-06-autoconfig-introspective-controller-design.md
      §Types & contracts § "RunHistory".
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from goldenmatch.core.complexity_profile import ComplexityProfile, HealthVerdict, StopReason
from goldenmatch.core.execution_plan import ExecutionPlan

#: Mirrors `complexity_profile._CAP_SATURATION_FRACTION`: the saturation
#: tiebreak speaks only where the over-merge detector itself fires.
_SATURATION_TIEBREAK_FLOOR = 0.5


@dataclass
class PolicyDecision:
    """Audit-trail record of one rule firing.

    #125: ``expand_sample`` is an out-of-band controller signal — when
    set to a positive factor, the controller resamples ``df`` with
    ``sample_cap *= factor`` before the next iteration. Used by
    ``rule_sparse_match_expand`` to actually grow the sample
    (replacing the v1.10 lower-threshold proxy). Default ``None`` =
    no expansion requested.
    """
    rule_name: str
    rationale: str
    config_diff: dict[str, Any]
    expand_sample: float | None = None
    #: RED conditions this rule declares it answers, from the `@targets`
    #: decorator and stamped by the policy so rules never repeat themselves.
    #: Records what the action was MEANT to fix, not just what it changed.
    targets: tuple[str, ...] = ()
    #: Dotted path into the ComplexityProfile this action expects to move, e.g.
    #: "cluster.transitivity_rate". With `predicts_direction`, this is what lets
    #: a rule check whether its OWN last action worked instead of re-applying it
    #: blindly -- the failure that had `rule_low_transitivity` walk a threshold
    #: to its floor on every iteration while the metric fell (#2717, and #195 at
    #: 2M before it). None means the rule made no prediction, which is read as
    #: "no evidence" rather than "it failed".
    predicts: str | None = None
    #: "up" when the rule expects `predicts` to increase, "down" to decrease.
    predicts_direction: str = "up"


@dataclass
class ErrorRecord:
    """Captured exception from a sample iteration that crashed."""
    exception_type: str
    traceback_summary: str


@dataclass
class HistoryEntry:
    """One iteration's record in the controller's audit trail.

    Invariant: ``error`` is the sole discriminant for success vs failure.

    - **Success path:** ``error is None`` and ``profile`` is a real
      ``ComplexityProfile`` (the iteration's measurement).
    - **Failure path:** ``error`` is set (an ``ErrorRecord``) and
      ``profile`` is the module-level ``_RED_PROFILE`` sentinel
      (defined in ``autoconfig_controller.py``) — never ``None``, but
      also not a real measurement. The sentinel is used only so that
      type-checkers see ``profile: ComplexityProfile`` rather than
      ``ComplexityProfile | None``.

    The controller's iteration loop and ``_assemble_v0_history_entry``
    (the post-loop virtual-v0 append site) both maintain this invariant.

    ``RunHistory.pick_committed()``'s filter is
    ``e.error is None and e.profile is not None``. The ``profile is not
    None`` clause is defensive — under the invariant it's always true on
    the success path — but guards against accidental misuse if a future
    code path ever passes ``profile=None``.
    """
    iteration: int
    config: Any                # GoldenMatchConfig at runtime; Any to avoid import cycle
    profile: ComplexityProfile
    decision: PolicyDecision | None
    error: ErrorRecord | None
    wall_clock_ms: int


@dataclass
class RunHistory:
    entries: list[HistoryEntry] = field(default_factory=list)
    full_vs_sample_drift: float | None = None
    elapsed: timedelta = field(default_factory=lambda: timedelta(0))
    prior_runs: list[Any] = field(default_factory=list)  # v2 hook for Learning Memory
    stop_reason: StopReason | None = None
    execution_plan: ExecutionPlan | None = None

    @property
    def iteration(self) -> int:
        return len(self.entries)

    @property
    def decisions(self) -> list[PolicyDecision]:
        return [e.decision for e in self.entries if e.decision is not None]

    @property
    def errors(self) -> list[ErrorRecord]:
        return [e.error for e in self.entries if e.error is not None]

    def is_oscillating(self) -> bool:
        """Same (config_hash, decision_hash) pair appears ≥2× in last 4 iters."""
        window = self.entries[-4:]
        if len(window) < 4:
            return False
        sigs = []
        for e in window:
            cfg_h = hash(repr(e.config))
            dec_h = hash(e.decision.rule_name) if e.decision else 0
            sigs.append((cfg_h, dec_h))
        return any(c >= 2 for c in Counter(sigs).values())

    def profile_distance_to_prev(self) -> float:
        """L1 distance between last two profiles' normalized signal vectors.
        Returns +inf when fewer than 2 entries (no prior to compare to)."""
        if len(self.entries) < 2:
            return float("inf")
        a = self.entries[-1].profile.normalized_signal_vector()
        b = self.entries[-2].profile.normalized_signal_vector()
        return sum(abs(x - y) for x, y in zip(a, b))

    def pick_committed(
        self,
        precision_collapse_floor: float | None = None,
        use_zero_label_confidence: bool = False,
        demote_suspect: Callable[[HistoryEntry], bool] | None = None,
    ) -> HistoryEntry | None:
        """Pick the entry to commit. Returns None ONLY if every entry
        errored or has no profile — otherwise returns the best entry by
        lexicographic key, where RED entries are last resort but still
        beat 'no commit at all.'

        Replaced ``cheapest_healthy()`` in v1.9. Commits a best-effort
        entry whenever any iteration produced a usable profile, even if
        that profile is RED. The user-visible health verdict on the
        returned entry tells them what they got.

        Lex key: ``(health_rank + demoted, -mass_separation, iteration)``
        where ``health_rank`` is 0/1/2 for GREEN/YELLOW/RED,
        ``mass_separation = mass_above_threshold - mass_in_borderline``,
        and ``demoted`` is 1 when ``demote_suspect`` flags the entry
        (0 otherwise; always 0 when ``demote_suspect`` is None).

        Filter: ``e.error is None and e.profile is not None`` (per the
        ``HistoryEntry`` invariant — guards the sentinel-mismatch case
        defensively).

        ``precision_collapse_floor`` (added v1.9 amendment): when set, RED
        entries whose ``profile.scoring.mass_above_threshold`` exceeds the
        floor are demoted in the lex key (rank=3 instead of 2). This
        protects against the "everything matches" pathology. Typical
        value: 0.9. Disabled by default to preserve backward compat.

        ``use_zero_label_confidence`` (zero-label Phase 2, env-gated via
        ``GOLDENMATCH_AUTOCONFIG_ZERO_LABEL_COMMIT``): when True and an entry's
        profile carries a ``zero_label`` profile, the secondary tiebreaker
        becomes ``-zero_label.overall_confidence`` instead of ``-mass_separation``.
        This commits the config whose unlabeled ER structure is most plausible
        rather than the one that merely inflates ``mass_above_threshold`` (the
        bias ``-mass_separation`` has). ``overall_confidence`` already bakes in
        the everything-matches / no-matches / cluster-collapse guards, so this
        is defense-in-depth alongside ``precision_collapse_floor`` (which still
        applies). Default False -> identical behavior to before (no change).

        ``demote_suspect`` (#1319): optional labels-free precision-collapse
        detector evaluated per entry. Flagged entries get ``+1`` added to
        their health rank in every branch of the lex key, so a non-suspect
        entry of equal health/separation beats a suspect one, while a
        genuinely healthier suspect still wins (YELLOW+1 ties RED+0 and the
        iteration tiebreak resolves it). Mirrors the
        ``precision_collapse_floor`` philosophy: commit must not prefer an
        entry the precision-anchor rule would still flag. Default None ->
        byte-identical behavior. Known rank-3 collision: a demoted RED
        entry (2+1) shares rank with a non-demoted collapse-floor entry
        (3) but keeps its ``-sep`` tiebreaker while the collapse branch
        neutralises sep to 0.0, so the demoted RED can now outrank the
        collapsed entry — both are last-resort entries that v0 outranks
        in practice, accepted as-is. The callable must not raise on any
        surviving entry; exceptions propagate out of ``pick_committed``.
        """
        if (precision_collapse_floor is not None
                and not (0.0 <= precision_collapse_floor <= 1.0)):
            raise ValueError(
                f"precision_collapse_floor must be in [0, 1]; got "
                f"{precision_collapse_floor!r}"
            )
        # M3: autoconfig-core owns this pick. The lex key below is the
        # pure-Python reference. A `demote_suspect` the core can evaluate itself
        # (the controller's precision-anchor detector, tagged with its ctx)
        # routes too; any other callable stays here.
        _anchor = getattr(demote_suspect, "precision_anchor_ctx", None)
        if demote_suspect is None or _anchor is not None:
            from goldenmatch.core.autoconfig_refit_core import (
                NOT_ROUTED,
                core_pick_committed,
            )

            routed = core_pick_committed(
                self,
                precision_collapse_floor=precision_collapse_floor,
                use_zero_label_confidence=use_zero_label_confidence,
                demote_precision_anchor=_anchor is not None,
                ctx=_anchor[0] if _anchor is not None else None,
            )
            if routed is not NOT_ROUTED:
                return routed
        survivors = [
            e for e in self.entries
            if e.error is None and e.profile is not None
        ]
        if not survivors:
            return None

        def key(e: HistoryEntry) -> tuple[int, float, float, int]:
            verdict = e.profile.health()
            rank = {
                HealthVerdict.GREEN: 0,
                HealthVerdict.YELLOW: 1,
                HealthVerdict.RED: 2,
            }[verdict]
            demoted = 1 if (demote_suspect is not None and demote_suspect(e)) else 0
            sp = e.profile.scoring
            sep = sp.mass_above_threshold - sp.mass_in_borderline
            # #2663: this guard asks "did EVERYTHING match?", and
            # `mass_above_threshold` cannot answer it -- it is 1.0 whenever
            # anything matched at all (see ScoringProfile.admitted_fraction).
            # So every RED entry that found any pairs was demoted as
            # precision-collapsed, v0 (which found none) won, and the run
            # returned a confident empty result on data that was ~30%
            # duplicates. Use the real admitted fraction where the scorer
            # supplied one; keep the old field where it did not, so an
            # uncounted route behaves exactly as before rather than changing
            # verdict on evidence nobody collected.
            _collapse_signal = (
                sp.admitted_fraction
                if sp.admitted_fraction is not None
                else sp.mass_above_threshold
            )
            if (precision_collapse_floor is not None
                    and verdict == HealthVerdict.RED
                    and _collapse_signal > precision_collapse_floor):
                # Precision-collapsed regime ("everything matches"). Within
                # this regime, `-sep` is mechanically biased toward lower
                # thresholds: a lower threshold narrows the borderline band,
                # which mechanically increases sep without the model actually
                # separating anything better. Tiebreaking on -sep then makes
                # the controller commit whichever iteration lowered the
                # threshold most, even when nothing's being merged on the
                # real data.
                #
                # Fix: in the collapsed regime, neutralise sep (set tiebreaker
                # to 0.0) so the lex order falls through to iteration. v0
                # (iteration=-1) wins among collapsed candidates, which is
                # the right "safest fallback" behaviour — at worst we commit
                # the user's input config and emit a warning, instead of a
                # threshold-lowered variant that produces a degenerate
                # dedupe on the real data.
                #
                # See issue #195 / scale-audit 2M-degeneration for the bug
                # this addresses: at 2M, low_transitivity fired 3x lowering
                # threshold 0.80 -> 0.65; precision_collapse_floor demoted
                # all entries to rank=3; the pre-fix tiebreaker picked the
                # most-lowered iteration; downstream pipeline produced 2,570
                # clusters vs the ~145K v0 would have produced.
                rank = 3
                # Every discriminating slot neutralised: the collapsed
                # regime deliberately falls through to `iteration` so v0
                # wins, and the saturation term must not reopen that.
                return (rank + demoted, 0.0, 0.0, e.iteration)
            # ── the mirror guard: DEGENERATE-EMPTY (#2663) ──────────────────
            #
            # The collapse guard above catches "everything merged". This
            # catches the opposite and equally degenerate outcome: a config
            # that merged NOTHING -- every record its own cluster. It is the
            # worst shape of wrong answer, because it looks like a clean run.
            #
            # Measured on `orgs_hard` (845 rows, 1,055 true duplicate pairs):
            # v0 produced 845 clusters -- zero merges -- while iteration 3
            # produced 607, and v0 won every tiebreak, so `dedupe_df` reported
            # no duplicates on data that is ~30% duplicates.
            #
            # Why THIS signal rather than a cluster-shape one: measured, no
            # cluster metric separates the good entry from a genuinely
            # over-merged one. orgs_hard's correct iteration 3 and
            # anchor_person_match's over-merged iteration 1 are near-identical
            # on every one (giant 0.0154 vs 0.0156, oversized 0 for both,
            # measured_bridge_risk 0.0 for both, transitivity 0.005 vs 0.085).
            # "Did it merge anything at all" is the one thing that does
            # separate them, and it is the actual pathology:
            #
            #     orgs_hard    n_rows 845, v0 -> 845 clusters (0 merges)  BAD
            #     anchor       n_rows 706, v0 -> 400 clusters (306 merges) GOOD
            #
            # Deliberately NOT a health-rank change: it only breaks ties
            # between entries of the SAME health, so a healthier config still
            # wins on rank. And when EVERY entry is empty -- data that
            # genuinely has no duplicates -- all are demoted equally and the
            # ordering is exactly as before. It can only ever prefer a config
            # that found something over one that found nothing.
            cp = e.profile.cluster
            _n_rows = e.profile.data.n_rows
            _found_nothing = (
                _n_rows > 0
                and cp.n_clusters > 0
                and cp.n_clusters >= _n_rows
            )
            _empty_demote = 1 if _found_nothing else 0
            # Zero-label Phase 2: prefer the most-plausible unlabeled structure
            # over the -sep heuristic (which is biased toward lower thresholds).
            # Over-merge saturation, CLIPPED: discriminates only while the
            # cluster size cap is being hit, and is 0.0 (silent) otherwise.
            #
            # Measured over 72 scored configs (docs/measurements/): within the
            # saturated region smaller `cluster_size_max` is monotonically
            # better on all three dedupe lanes --
            #     Abt-Buy   cmax 100->F1 .045, 90->.072, 73->.087, 56->.141
            #     Amz-Ggl   cmax 100->.038, 98->.041, 59->.110, 54->.115
            #     NCVR      cmax 100->.016, 99->.064, 95->.076
            # -- while BELOW the bar the relationship inverts (Amazon-Google's
            # optimum is cmax 18 at F1 0.221; cmax 8 scores 0.110). An unclipped
            # "smaller is better" term would pick the worse config there, which
            # is exactly how the `-sep` tiebreak regressed Abt-Buy (#2748).
            # Clipping confines the term to the region where the evidence is
            # unambiguous.
            #
            # Silent by construction where it cannot know: `max_cluster_size` is
            # 0 on the linkage lanes (no cluster profile is emitted for
            # `match_df`) and on profiles predating the field.
            _sat = 0.0
            _cp = e.profile.cluster
            _cap = getattr(_cp, "max_cluster_size", 0) or 0
            if _cap > 0:
                _ratio = _cp.cluster_size_max / _cap
                if _ratio >= _SATURATION_TIEBREAK_FLOOR:
                    _sat = _ratio
            if use_zero_label_confidence and e.profile.zero_label is not None:
                return (
                    rank + demoted + _empty_demote,
                    -e.profile.zero_label.overall_confidence,
                    _sat,
                    e.iteration,
                )
            return (rank + demoted + _empty_demote, -sep, _sat, e.iteration)

        return min(survivors, key=key)


def _read_metric(profile: Any, dotted: str) -> float | None:
    """Read a dotted path like "cluster.transitivity_rate" off a profile."""
    node: Any = profile
    for part in dotted.split("."):
        node = getattr(node, part, None)
        if node is None:
            return None
    return float(node) if isinstance(node, (int, float)) else None


def rule_effect_was_negative(
    history: RunHistory, rule_name: str, *, margin: float = 0.0
) -> bool:
    """Did `rule_name`'s own last action fail to move what it predicted?

    Generalises the check `rule_low_transitivity` hand-rolled: a rule that
    cannot tell whether its lever works will keep pulling it. On Abt-Buy that
    rule fired on all four iterations, walking the threshold 0.70 -> 0.50 while
    transitivity fell 0.200 -> 0.138, and the run committed v0 regardless.

    False when the rule has not fired, when it declared no prediction, or when
    the metric is unreadable. Absence of evidence is not evidence of failure --
    a rule must not mute itself on a missing measurement.

    Only the rule's OWN prior decisions count: another rule's change says
    nothing about whether THIS lever moves THIS metric.
    """
    for i in range(len(history.entries) - 1, -1, -1):
        decision = history.entries[i].decision
        if decision is None or decision.rule_name != rule_name:
            continue
        if not decision.predicts:
            return False
        before = _read_metric(history.entries[i].profile, decision.predicts)
        after = _read_metric(history.entries[-1].profile, decision.predicts)
        if before is None or after is None:
            return False
        if decision.predicts_direction == "down":
            return after >= before - margin
        return after <= before + margin
    return False
