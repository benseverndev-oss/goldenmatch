# Auto-config decisions: one owner per family

**Date:** 2026-12-16
**Status:** Proposed. Plan step 6, phase 2 of `2026-12-16-rust-source-of-truth-remaining-work-design.md` (section 8).
**Frame:** `context-network/architecture/one-product-two-engines.md` §3.3, §4, §5, §10 (decision 0047)
**Input:** the cross-engine fixture from phase 1 (PR #3456, merged as 41e5fca73)

## 1. What this decides

Which auto-config decisions move into `autoconfig-core`, which stay on the host with the
core deciding from host-measured inputs, what crosses the boundary, and the order of the
migration PRs. Each PR closes one slice of the fixture's `KNOWN` list
(`packages/typescript/goldenmatch/tests/parity/autoconfig-conformance.parity.test.ts:305`).

The frame already assigns the owner: "Deterministic auto-config decisions: Rust planning
core" (§10 table). Auto-config is control, not compute (§5), so the stated motivation for
every move here is **semantic single-sourcing**, not speed. Cost still gets measured, per
the plan's "never ship an unmeasured routing change".

## 2. What the fixture says

The test compares 21 decision families on 8 seeded datasets. Five already conform
(`budget`, `v0.refused`, `v0.negative_evidence`, `committed.refused`, `controller.errors`).
Sixteen diverge. Reading the fixture data against the code shows that several of the 16
are downstream of others, which sets the migration order:

| Divergence | Root cause (evidence) | Downstream families |
|---|---|---|
| TS controller GREEN where Python is RED | TS never measures the signals. `_blockingFromResult` hard-codes every block-size percentile to 1 (`autoconfigController.ts:482-503`) and `_clusterFromResult` sets `transitivityRate: 1.0` (`autoconfigController.ts:522`). Python computes transitivity from in-cluster triples (`_profile_helpers.py:49`, called at `cluster.py:596`) and RED-flags it below 0.85 (`complexity_profile.py:693`) | `controller.health`, `controller.stop_reason`, most of `controller.decisions` (no blocking or transitivity rule can fire on fake inputs) |
| TS runs a smaller rule set | `autoConfigureRowsIterate` uses `DEFAULT_RULES_V1_7_V1_8`, 7 rules (`autoconfig.ts:635-638`, list at `autoconfigRules.ts:790`); Python runs `DEFAULT_RULES` (`autoconfig_rules.py:1788`), which includes `recall_gap_suspected` and `uniform_heavy_blocking` | `controller.decisions` |
| Long free text | Python's data classifier types it `description` (`autoconfig.py:354-358`, same rule in the core at `classify.rs:472`); TS reaches the core only when `enableAutoconfigWasm()` was called (`profiler.ts:295-315`), and its pure heuristic types `description` by column name only (`profiler.ts:120`) | `classify`, the biblio half of `*.matchkeys.weights` (Python gives description weight 1.5, `autoconfig.py:1903-1907`) |
| Scorer and transforms | Python upgrades `token_sort` on noise-prone types (`autoconfig.py:1731`, applied at :1954), routes short codes to `qgram` (`:1746`, :1946), and prepends `legal_form_strip` / `address_normalize` when the refdata pack is present (`refdata/autoconfig_hooks.py:136-190`). TS ports only the name-scorer swap (`autoconfig.ts:55`) | `*.matchkeys.fields` |
| Composite exact matchkeys | `exact_identity`, `phonetic_identity`, `exact_identity_name` (`autoconfig.py:2195-2285`); TS builds one exact key per column (`autoconfig.ts:286`) | `*.matchkeys.set` (person, biblio) |
| Domain features | Python detects the domain and extracts `__` columns (`autoconfig.py:5594-5615`), then builds matchkeys from `_DOMAIN_SCORER_MAP` (`:1372`, :5672-5716). TS detects but does not extract, and its `DOMAIN_EXTRACTED_COLS` has 3 of Python's 12 entries (`packages/typescript/goldenmatch/CLAUDE.md`, Config-types invariants) | product slice of `set` / `fields` / `weights`; biblio `__title_key__` blocking |
| GoldenCheck exclusions | Six detectors (`quality_exclusions.py:166-503`) run before the controller (`autoconfig.py:5292-5392`); TS has none | `committed.exclusions`; product `committed.matchkeys.fields`; sparse_person `committed.blocking` |
| Blocking builder | Python's `build_blocking` (`autoconfig.py:3998`) measures candidate keys on the sample (`_sample_block_and_distinct`, :4169) and emits multi-pass; TS picks one exact key or the name passes (`autoconfig.ts:395-517`) | `v0.blocking`, `committed.blocking`, **and `committed.negative_evidence`** (below) |
| Weighted threshold | Python composes the ladder (`_adaptive_threshold`, `autoconfig.py:1783`), the null / length nudge (:5855-5872) and a rescale when blocking makes a field constant (`_drop_uninformative_blocking_fields`, :1453-1503, applied at :5992). TS ports the first two only (`autoconfig.ts:303`, :538-566) | `*.matchkeys.threshold` |

**Negative evidence is a blocking divergence, not an NE one.** Both engines gate NE on
"column not in `blocking.keys`" (`autoconfig_negative_evidence.py:132-139`,
`autoconfigNegativeEvidence.ts:312-323`, the same rule since #3388). On person_medium
Python's blocking key is `phone` (fixture `person_medium.json`, `expected.v0.config.blocking`),
so `phone` is excluded; TS blocks on `zip`, so `phone` passes and gets promoted. The NE gate
moves to the core for single-sourcing, but the divergence closes with blocking.

## 3. Boundary rules

1. **JSON, one call per decision.** Every input below is plan-sized (column profiles,
   a few scalars per candidate key, at most 1,000 sample values per column). JSON in and
   out, the shape `native/src/autoconfig.rs` and `autoconfigWasm.ts` already use. No
   family needs Arrow: nothing bulk crosses, because each host keeps the frame and
   sends measurements (frame §4: "smallest stable primitive everywhere else").
2. **The host measures, the core decides.** Anything that reads the frame (group-by block
   sizes, `n_unique`, FD scores, refdata pack presence, LLM calls, domain feature
   extraction) stays host-side and crosses as a scalar or a flag. The precedent is the
   strong-ID union: the core proposes passes (`assemble_strong_id_union`,
   `select_blocking.rs:101`), the host measures coverage, the core finalizes
   (`finalize_strong_id_union`, :208).
3. **Env knobs resolve on the host.** Python gates many decisions on `GOLDENMATCH_*`
   flags (for example `_noise_aware_scorers_enabled`, `autoconfig.py:1604`). The core takes
   a resolved options object; TS passes the defaults. The core reads no environment.
4. **Fallbacks stay exact (D5).** Python keeps its pure path behind
   `GOLDENMATCH_NATIVE=0`; the TS lean core (`goldenmatch/core`, no wasm) keeps a pure-TS
   port. Both are fixed toward the core in the same PR and pinned by the core's golden
   vectors.
5. **The controller loop stays host.** Sampling, running the pipeline per iteration and
   the wall-clock budget are orchestration with IO (frame §10). What moves is what the
   loop asks: the health verdict, the refit decision and the commit pick.

## 4. Per family: owner, inputs, boundary, cost

Cost classes: **S** = one JSON call per auto-config (the strong-ID union measured about
20 us for two wasm calls, `parity/thesis_conformance.yaml:718-720`); **S/iter** = one
call per controller iteration; **host** = new host-side measurement, priced in the PR.

| Family (KNOWN keys) | Pure? | Owner after | Inputs that cross | Cost |
|---|---|---|---|---|
| Health verdict (`controller.health`, `controller.stop_reason`) | Rollup pure; the signals need data | Rollup: `autoconfig-core`. Transitivity: `cluster-core` (cluster statistics are compute, frame §5) | Rollup: the `ComplexityProfile` sub-profiles (block-size percentiles, `transitivity_rate`, cluster sizes, score histogram, mass above threshold, `n_rows`). Transitivity: cluster members plus in-cluster pair scores and the threshold (sample-sized) | S/iter; TS gains real block and triple measurement (host) |
| Refit rules (`controller.decisions`) | Yes, given the profile and indicators | `autoconfig-core` (`decide_refit`, plus `pick_committed`) | `ComplexityProfile`, the current config, the indicator map (indicators that need the frame are computed by the host; a missing one makes its rule no-op, the TS behavior at `autoconfigRules.ts:801-805`), the history entries | S/iter |
| Classification (`classify`) | Yes; already in the core | `autoconfig-core::classify_columns` (exists) | Already defined: `ColumnStats` (`classify.rs:53`) | S; the change is the TS default reaching it |
| Field scorer and transforms (`*.matchkeys.fields`, `*.matchkeys.weights`) | Yes, given two host facts | `autoconfig-core` (`decide_fields`) | Column profiles (name, col_type, confidence, null rate, cardinality, avg length, sample values for the short-code test); host flags: refdata packs available (`surnames`, `given_names`, `business`, `addresses`), the group-attribute demotion verdict per exact column (`should_demote_attribute_field`, `autoconfig.py:1977`, reads the frame), `multi_source`, resolved knobs. The TF table (`value_frequencies`, :2132) stays host: the core marks the field, the host attaches it | S |
| Composite matchkeys (`*.matchkeys.set`, person and biblio) | Yes, given one count | `autoconfig-core` | Profiles plus sample `n_unique` per date column (the phonetic anchor test, `autoconfig.py:2242-2245`) | S |
| Domain (product slice of `set` / `fields` / `weights`) | Detection pure (column names, `domain.py:87`); extraction is per-row compute | Detection and the matchkey choice: `autoconfig-core`. Extraction: host (a later kernel would take Arrow, since it is a bulk column transform) | Column names; the list of extracted `__` columns with their profiles | S; extraction parity in TS is host work |
| Exclusions (`committed.exclusions`) | Yes, given stats and a sample | `autoconfig-core` | Per column: the detector `ColumnProfile` (`quality_exclusions.py:65`: cardinality, null rate, distinct count, dtype, mean length) and up to 1,000 non-null sample values (:438); force include / exclude lists; source-correlated exclusions computed by the host (`autoconfig.py:3039`) | S, payload tens of KB |
| Blocking builder (`v0.blocking`, `committed.blocking`) | Decision pure; candidate cost needs data | `autoconfig-core`, two-phase like the strong-ID union | Phase 1 in: profiles, `n_rows_full`, native-scoring flag, knobs; out: candidate keys. Host measures each candidate on the sample (max group size, distinct groups, null rate; Python does this today, :4169-4182). Phase 2 in: measurements; out: `BlockingConfig`, including the learned-blocking and adaptive promotions (:4784, :5831). LLM key suggestion and GoldenCheck `blocking_risk` stay host and cross as optional inputs | S x2; host group-bys are already paid in Python, new in TS |
| Negative evidence (`committed.negative_evidence`) | Yes, given host facts | `autoconfig-core` | Config, column priors (`identity_score`), per-column sample cardinality, FD confidence (`fd_identity_scores`, host, `autoconfig_negative_evidence.py:193-195`), row-key and numeric-id flags (`_is_row_key` :68, `_looks_like_numeric_id` :89; need the full frame) | S |
| Weighted threshold (`*.matchkeys.threshold`) | Yes | `autoconfig-core` | Matchkeys, fuzzy-field profiles, the final blocking config (for the constant-field rescale), `full_n_distinct` per field (for `_drop_constant_scored_fields`, :1508) | S |

Not in `KNOWN` but named in the plan: the discriminative veto (`autoconfig_discriminative.py`,
no TS port at all) and the three tuners. The fixture does not exercise them. Each gets a
fixture dataset that triggers it before it moves; they follow the table below.

## 5. Migration order

One family per PR. Each PR (a) adds the decision to `autoconfig-core` with golden vectors
emitted from pure Python, (b) routes Python through the native shim with the pure path
kept, (c) routes TS through `autoconfig-wasm` and fixes the pure-TS fallback toward
Python, (d) shrinks `KNOWN` to the measured result, and (e) re-blesses the fixture only if
Python output moved, which would itself be a finding.

| PR | Family | Closes in KNOWN (expected) | Why this position |
|---|---|---|---|
| M0 | Quality dispatch (no decision moves) | none | Every later PR needs a before/after F1 run (section 6) |
| M1 | Health signals: TS measures real block sizes and transitivity; `transitivity_rate` moves to `cluster-core` (already default-on in TS batteries, `thesis_conformance.yaml:63`) | `controller.health`, `controller.stop_reason` (person_small, person_medium, biblio_small) | **Highest user impact, smallest change.** TS zero-config `dedupe()` runs this controller (`api.ts:238`) and raises GM-W002 only on RED (`autoconfigConfidence.ts:42-54`), so TS users get no low-confidence warning on data Python flags. TS's rollup already matches (`complexityProfile.ts:310`); only the inputs are fake |
| M2 | Classification: TS default reaches `classify_columns` | `classify`; biblio slice of `*.matchkeys.weights` | Logic already owned; the change is routing plus the batteries registration (decision AC-1) |
| M3 | Refit rules, health rollup, commit pick into the core; TS runs Python's `DEFAULT_RULES` | `controller.decisions` for person and biblio | Needs M1's honest profile; company and product rules read blocking signals and close with M7 |
| M4 | Field scorer and transforms | `*.matchkeys.fields` for person and biblio; company needs AC-4 | Pure, per-column, low risk; large share of the scorer effect on F1 |
| M5 | Composite matchkeys | `*.matchkeys.set` for person and biblio | Small, additive (OR'd matchkeys) |
| M6 | Exclusions | `committed.exclusions`; sparse_person `committed.blocking`; product `committed.matchkeys.fields` | Self-contained detectors; one-sided today (TS runs none) |
| M7 | Blocking builder, two-phase | `v0.blocking`, `committed.blocking`, `committed.negative_evidence`, company and product `controller.decisions` | Largest and riskiest; goes after the cheap wins and after M6 so exclusions feed it |
| M8 | Negative-evidence gate into the core | none new (closed by M7); single-sources the gate | Depends on M7 |
| M9 | Weighted threshold | `*.matchkeys.threshold` for biblio and person_medium | The rescale reads the final blocking (M7) |
| M10 | Domain detection and matchkeys; TS extractor parity | product slice of `set` / `fields` / `weights` / `threshold`; biblio `__title_key__` blocking | Needs TS host extraction work first |

After M10, `KNOWN` should be empty and the ledger entry `autoconfig-matchkey-decisions-no-owner`
(`parity/thesis_conformance.yaml:737`) closes.

## 6. Quality gate per PR

Python is the reference, so a routing PR must not move Python output; TS is expected to
move toward Python. The gate checks both directions.

1. **Fixture.** `KNOWN` shrinks by the slice and gains nothing. A new divergence fails the
   test as it stands (exact comparison both ways).
2. **Kernel reached.** A parity test counts core calls on the default path (Python native
   on, TS batteries) and fails at zero; one deliberate mutation of the Rust decision is
   caught, then reverted (the plan's standard).
3. **CI anchors.** The `quality_gate` job (`ci.yml:1356`, blocking via `ci-required`, :5318)
   runs the harness anchors. Its filter (`.github/filters.yml:492-522`) does not list
   `quality_exclusions.py`, `domain.py`, `complexity_profile.py`, `_profile_helpers.py`,
   `refdata/autoconfig_hooks.py` or `cluster-core`; each PR adds the paths it routes, or
   the gate does not fire on the change it should check.
4. **One-off scale run (M0 builds it).** CI no longer runs a scale quality gate
   (`context-network/operations/quality-gates.md`, retired 2026-12-06). M0 adds a
   `workflow_dispatch`-only workflow (no schedule, no push trigger) on `large-new-64GB`
   that runs `python -m scripts.autoconfig_quality report` on the design corpus
   (`scripts/autoconfig_quality/README.md`: person, household_hardneg, cotenant_hardneg,
   febrl3, febrl4, ncvr_synthetic, historical_50k, dblp_acm, dblp_scholar, amazon_google),
   reusing the dataset fetch in `fs-cut-rule-matrix.yml`, with
   `GOLDENMATCH_AUTOCONFIG_MEMORY=0`, `ARROW_DEFAULT_MEMORY_POOL=system` and
   `_RJEM_MALLOC_CONF`. It runs base and head and prints F1, precision and recall per
   dataset for both strategies, plus a TS `goldenmatch-js evaluate` pass on the datasets
   that fit a Node process (febrl3, ncvr_synthetic, person). Each PR dispatches it once and
   pastes the table in the PR body. **Any Python F1 change is a finding** (a porting bug
   until shown otherwise). TS F1 changes are expected and reported per dataset.

## 7. Risks and open decisions

**AC-1. Does the TS batteries entry register `autoconfig-wasm` by default?** It is
`opt_in` today (`thesis_conformance.yaml:68`) because the inlined wasm is about 1.5 MB raw
(`_wasm/autoconfigWasmBytes.ts:2`) and would take `core/index` from 734 KB to 2.4 MB if
imported statically (`packages/typescript/goldenmatch/CLAUDE.md`). Without it, every TS
migration here is reachable only by callers who opt in, which is the latent-second-source
class T1 forbids. *Recommendation:* register it in the batteries entry (`src/index.ts`,
which already carries score, cluster, FS, survivorship and identity), keep `goldenmatch/core`
lean, and decide in M2 from the measured bundle size and import time, per D4.

**AC-2. May `transitivity_rate` change Python's sampled triples?** Python samples with
`random.Random(seed)` for clusters above 20 members or above 1,000 triples
(`_profile_helpers.py:82-91`); a Rust owner cannot reproduce CPython's Mersenne Twister
draws without porting it. Exhaustive enumeration (clusters of 20 or fewer, the common
case) stays identical. *Recommendation:* accept a defined Rust PRNG for the sampled branch,
call it "numerically equivalent" with the tolerance stated, and let M0's dispatch show the
F1 effect; if any dataset's committed config changes, stop and bring the numbers back.

**AC-3. Does the lean core keep an exact pure-TS blocking builder?** D5 says lean-core
fallbacks stay exact. `build_blocking` is about 800 lines of Python (`autoconfig.py:3998-4782`);
a third hand copy is the cost D5 accepted, but it is the largest. *Recommendation:* keep D5
and write the pure-TS fallback as a direct port of the Rust (not of Python), pinned by the
same golden vectors, so there is one design and two transcriptions.

**AC-4. What does TS emit when Python would add a refdata transform it cannot run?** TS has
no `legal_form_strip` or `address_normalize` transform (neither appears in
`packages/typescript/goldenmatch/src`), so company fields cannot match Python even with a
shared decision. *Recommendation:* the core decides from the host's "packs available" flag;
TS reports none until the transforms are ported (goldenflow-core is the natural owner), and
`KNOWN` keeps company under `*.matchkeys.fields` with that stated reason. Porting the
transforms is a separate, compute-side item.

**AC-5. Should the controller loop itself move?** *Recommendation:* no. It samples, runs
the pipeline and enforces a wall-clock budget, which is host orchestration (frame §5, §10).
Moving the verdict, refit and commit pick gives one owner for every decision the loop
makes without pulling IO into the core.

**AC-6. Is `_legacy_auto_configure_v0` the right name for the controller's seed?** The
docstring says "kept for historical reference" (`autoconfig.py:5518`), yet the controller
calls it as iteration zero (`autoconfig_controller.py:1835`) and the fixture's `v0` stage
compares it. *Recommendation:* rename it when M4 touches it, so the next reader does not
skip the function every v0 family depends on.

**Risk: TS output changes.** M1 makes TS fire `low_transitivity` and similar rules it never
fired, so TS configs and match results change for real users, toward Python. That is the
point, but it ships as a behavior change: each PR body states which datasets moved and by
how much, and the TS release notes say so.

**Risk: inputs that look pure but read the frame.** Several helpers inside
`build_matchkeys` read `df` (the phonetic anchor, the demotion verdict, TF tables). A port
that drops one of them as "pure" silently changes Python's decision. The golden vectors
must be emitted from Python runs on real frames (the fixture datasets), not from
hand-built profiles.
