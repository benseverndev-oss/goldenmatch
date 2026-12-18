# Rust source of truth: the remaining work

**Date:** 2026-12-16
**Status:** Accepted 2026-12-16 (D1-D5 as recommended). Step 1 done with this doc.
**Frame:** `context-network/architecture/one-product-two-engines.md` (decision 0047), §2 and §11
**Follows:** `2026-12-15-identity-transition-core-design.md` (identity decisions, done)

## 1. Why this exists

The identity work moved resolve decisions and the manual operations into `identity-core`.
An audit on 2026-12-16 then asked what else breaks the frame's first decision test: *one
authoritative semantic owner per capability, Rust where a clean shared core exists, pure
Python and pure TS as classified, conformance-tested fallbacks.*

The answer: very little is a second source of truth by accident, but the **default path
often never reaches the owner**, and a handful of rules that change match results still
have two or more hand-written copies. The conformance ledger (`parity/thesis_conformance.yaml`)
records almost none of it: it still lists identity as open, and it tracks scorers and
transforms but not the larger algorithm families.

This plan covers six steps, in order. Each step names its PRs, its conformance level
(§3.3 of the frame), what gets measured, and the decisions it needs.

## 2. Audit findings this plan acts on

Verified against the code on 2026-12-16.

| # | Finding | Copies | Default path |
|---|---|---|---|
| F1 | Deterministic identity merge survivor | `identity/store.py` (oldest `created_at`, then smallest record id, then id) and `identity/snowflake_backend.py` `_union_find_remap` (smallest entity id). `tests/identity/test_snowflake_union_find_remap.py` pins the old rule | Python, rule depends on backend |
| F2 | Fellegi-Sunter EM training | Python `train_em` -> `_em_iterate`; TS `trainEM` (`pipeline.ts:112`); Rust `score-core::em_core::train_em_core`, unbound | Python and TS copies; the kernel is reached only by the opt-in counted trainer (`GOLDENMATCH_FS_EM_COUNTED`), a different estimator |
| F3 | Golden-record survivorship | Python `core/golden.py::merge_field`; Python polars path `core/survivorship/native.py`; Rust `native/src/golden.rs::golden_fused`; Rust `survivorship-core` (Spark jar only); TS `golden.ts`; identity rollup `identity/resolve.py::_survivor_value` | Python polars path for the common case; `golden_fused` otherwise |
| F4 | goldenpipe planner | Python `autoconfig_planner*.py`, `decisions.py`, `engine/resolver.py`; Rust `goldenpipe-core` (parity-tested) | Python always; `_planner_json.py` exists only for the parity gate |
| F5 | Rust coverage nothing calls | goldenflow dates (Py + TS), phone and phonetic (TS); goldenpipe repair (TS); goldencheck freshness, sequence, age, correlation, denial (TS); infermap Hungarian (TS); TS per-pair scorers `scoreField` / `scorePair`; TS strong-ID blocking union | Python / TS copies |
| F6 | Auto-config matchkey and threshold decisions | Python `core/autoconfig.py::build_matchkeys`, `_adaptive_threshold`, rules, policy, negative evidence, tuners, controller; TS `autoconfig.ts` and friends | Python and TS, no Rust owner, no end-to-end cross-engine fixture |

Not in scope here, recorded in step 1 as classified: static and token blocking (no clean
Rust core; `native/src/block.rs` is pyo3-only), PPRL bloom/CLK (`native/src/bloom.rs` is
pyo3-only, TS byte-pinned to Python), standardizers (divergent by decision 0046), infermap
score combination and alias lookup, EM variants (`train_em_continuous`,
`train_em_per_pass`, `estimate_m_from_labels`), identity stabilization. Declared not
violations: `phone_validate` (forced fallback, the kernel checks a different definition),
embedding scorers and SimHash blocking (model-backed), Python-only CLI and MCP surfaces.

## 3. Step 1: make the ledger tell the truth

**Goal.** `check_thesis_conformance.py --check` reflects the real risk surface, so the
rest of this plan closes ledger entries instead of prose.

**Changes (one PR, small).**
- Archive `identity-transitions-two-hand-implementations` (`status: resolved`), with
  evidence pointing at B1 to B5. Residuals become their own entries (F1, identity rollup).
- Add one entry per finding F1 to F6 with tenet, severity, `declared`, `default_routed`
  and evidence. F1 is `declared: false` (an undeclared cross-backend divergence, the
  dangerous class).
- Add classified entries for the out-of-scope items above, so they are visible and
  deliberately parked rather than missing.
- Mark F2, F3, F4 and F5 `default_routed: false`, so `--check` lists each as a latent
  second source until its step lands. Each closing PR adds a test that the default call
  path reaches the kernel (the Python counterpart of TS's `runtime_reached_test`) and
  flips the field.

**Done when.** The scorecard lists F1 to F6 as open and identity as resolved, and
`--check` passes.

## 4. Step 2: finish identity, one merge-survivor rule

**Goal.** One survivor rule for deterministic merges, owned by `identity-core`, used by
SQLite, Postgres and Snowflake.

**Design.** Add `merge_components` to `identity-core::ops` (and the JSON dispatcher):
input is the shared-field edges between entities plus, per entity, its `created_at`
rank and smallest record id; output is the connected components with the survivor and
the losers of each. Union-find plus the rule already written down in
`context-network/architecture/identity-transitions.md` (oldest, then smallest record id,
then id). The host still reads the store, computes the ranks and makes every write.

**PRs.**
1. Core + Python: `merge_components` in Rust with unit tests; `identity_manual_op`
   gains the op (no new pyfunction); `store.py::merge_by_shared_field` and
   `snowflake_backend.py::merge_by_shared_field` both build the request and apply the
   answer; the Python fallback in `manual_ops.py` mirrors it; the random-request
   native-vs-Python test grows the op.
2. Conformance: the existing deterministic-merge scenarios run against the decision
   function for the Snowflake path too (Snowflake itself stays out of CI; the decision is
   what differs). `test_snowflake_union_find_remap.py` moves to the new rule.
3. Optional, same shape: `stabilize.py::_select_winner` through the same core function.

**Behavior change.** Snowflake users whose deterministic merges join entities get the
oldest entity as survivor instead of the smallest id. Existing `merged_into` rows are not
rewritten. Released as a `fix(identity)`.

**Measure.** None needed for performance (the work is per merge group, small).
Motivation class: semantic single-sourcing.

**Decision needed.** D1 below.

**Done (step 2).** `identity-core` `merge_components` plus the pure-Python mirror in
`manual_ops`; `manual_ops.merge_plan` is the one call both `store.py` and
`snowflake_backend.py` make. Snowflake gained the rank query it lacked and lost its
union-find; `tests/identity/test_deterministic_merge_plan.py` runs the rule native and
pure Python, and compares them on 300 random merges. The conformance scenario
`deterministic_merge_shared_key` is unchanged and passes. `stabilize.py` (PR 3) stays
parked with the other classified items.

## 5. Step 3: EM training through the kernel by default

**Goal.** The default Fellegi-Sunter trainer in Python and TS runs `em_core`; the Python
and TS copies become classified fallbacks pinned to it.

**Design.** `train_em_core` already takes the shape the sampled trainer builds: level
matrices for random pairs (u) and blocked pairs (m), plus the conditioning mask, with
`-1` for unobserved. Bind it, and route the inner loop.

**PRs.**
1. Equivalence first, no routing: a Rust-vs-Python fixture over the sampled trainer's
   real inputs (the existing EM parity fixtures plus a larger adversarial set: rare
   discriminative middle levels, all-unobserved fields, conditioned passes,
   non-convergence). Where `em_core` and `_em_iterate` disagree, Python is the
   reference and the core changes. Level: numerically equivalent, with a stated
   tolerance on m, u and the match weight.
2. Python: a `train_em_core` pyfunction in `goldenmatch-native` taking the matrices as
   Arrow (a bulk boundary, per T5); `train_em` calls it behind
   `native_enabled("fs_em", ...)` and keeps `_em_iterate` as the fallback.
3. TS: `fs-wasm` exports the row-shaped trainer; `pipeline.ts` calls it when the fs
   backend is enabled (already auto-registered in the batteries entry); `trainEM` stays
   as the lean-core fallback, pinned to the same fixture.
4. Ledger: F2 resolved; the EM variants stay classified Python-owned with TS copies
   pinned, as a follow-up.

**Measure.** Whole training path (matrix build + conversion + EM) at 100k, 1M and 5M
rows on the 64 GB runner, one-off dispatch, median of 3, head vs base. Pass bar: no
regression beyond noise, the same bar the identity B2 bench used; a speedup is a bonus,
not the motivation (semantic single-sourcing). Quality: F1 on the FS benchmark set must
match the fixture tolerance, since EM output feeds every probabilistic score.

**Decision needed.** D2 below.

**Done (step 3a, Python).** Three changes from the design above, each found in the code:
- `_em_iterate` reads more than `train_em_core` takes: negative-evidence dimensions,
  row weights and label-anchor clamps, with `u` passed in. So the kernel gained one
  general `em_core::em_iterate` that covers all of it. `train_em_core` and
  `train_em_from_counts` now delegate to it, which takes the kernel from two copies
  of the loop to one, and the native binding is `em_iterate_native`.
- The matrices cross as numpy arrays, not Arrow. They are already `int8` / `bool`
  numpy at that point, and the binding reads them in place; building Arrow arrays
  would add a conversion for nothing.
- Measured: the iteration including its conversions runs 4.6 to 4.8 times faster
  (median of 5: 18 to 4 ms at the default 10,000 sampled pairs, 1.9 to 0.4 s at
  1,000,000), with identical iteration counts. The default trainer's sample does not
  grow with the dataset, so a 100k/1M/5M row run would measure the same ~14 ms; it was
  not dispatched. Kernel and numpy agree to 1.9e-15 on 60 random inputs covering every
  input the loop reads, so F1 cannot move except on a pair tied exactly at a threshold.

**Done (step 3b, TS).** fs-wasm exports the same `em_iterate` (typed arrays in,
JSON out). The `fsScore` backend gains an optional `emIterate`, which the batteries
entry's `enableFsWasmScoring()` registers, and `trainEM` runs its loop through it.
The pure-TS loop stays as the lean-core fallback, and for a level outside a field's
range (an inconsistent custom `levelThresholds`, which the kernel rejects).
`tests/parity/fs-em-iterate.parity.test.ts` trains 12 configs both ways (2 to 4
levels, unobserved values, blocking fields, NE) to 1e-9. F2 is resolved.

## 6. Step 4: one survivorship implementation

**Goal.** Per-field survivorship semantics are owned by `survivorship-core`. Python
(both paths), the fused Rust kernel, TS and the identity rollup all ask it.

**Design.** Two layers, kept apart: *strategy semantics* (what `most_complete`,
`majority_vote`, `source_priority`, `most_recent`, anchor and quality weighting choose
for one field of one cluster) and *orchestration* (iterating clusters and columns over
Arrow, fill-forward, quality weights). Semantics move into `survivorship-core`;
orchestration stays where it is.

**PRs.**
1. Conformance corpus first: one fixture of (values, sources, dates, quality, strategy)
   -> chosen value, generated from Python `merge_field`, run against `survivorship-core`,
   `golden_fused`, the polars path and TS. Expect divergences; fix toward Python, as
   identity did.
2. Extend `survivorship-core` to every strategy `golden_fused` and `merge_field` support
   (today it has six value-only strategies), then make `golden.rs` call it for the
   per-group decision instead of carrying its own.
3. Python routing: `merge_field` reaches the core through `goldenmatch-native` when
   enabled. The identity rollup already delegates to `merge_field`
   (`three-golden-record-implementations`, resolved), so it follows; giving it member
   sources and dates closes its silent `source_priority` / `most_recent` gap.
4. TS: a `survivorship-wasm` crate; `golden.ts` routes to it when enabled.
5. The polars path: decided by measurement (below), either retired as the default or
   kept as a classified fast path pinned to the corpus.

**Measure.** Golden-record stage wall and peak RSS at 1M and 5M, polars path vs
`golden_fused`, on the 64 GB runner. If `golden_fused` is within noise, it becomes the
single default and the polars path is retired; if not, the polars path stays as a
classified fast path, and the plan says why.

**Decision needed.** D3 below.

**Done (PR 1, the corpus).** `scripts/emit_survivorship_corpus.py` draws 480 seeded
cases (60 per strategy, aimed at the tie-breaks) and writes `merge_field`'s answer to
`survivorship-core/tests/fixtures/` and a TS copy. What it found:

| Implementation | Result |
|---|---|
| Per-cluster path (`merge_field` through the frame) | matches all 480 |
| `golden_fused` | matches all 480 |
| `survivorship-core` | matches every case it can take (no quality weights or pair scores); refuses `source_priority` / `most_recent` as designed |
| Polars fast path | right value and member, but a unique longest value scores 0.7, not 1.0 (9 cases) |
| TS `mergeField` | matches its five strategies; `longest_value`, `unanimous_or_null`, `confidence_majority` throw |

So `golden_fused` already carries `merge_field`'s semantics exactly. PR 2 can move its
per-group strategy code into `survivorship-core` and have both call that, with the
corpus as the gate.

**Done (PR 2, one owner in Rust).** `survivorship-core/src/decide.rs` holds all eight
strategies with every input they read (sources, dates, quality weights, pair scores),
over interned value codes. `merge_field_full` exposes it over strings and matches all
480 corpus cases exactly (value, confidence, winning member). `golden_fused` now calls
`decide` for every (cluster, column) and its own strategy code is gone; a mutation in
`decide.rs` fails the fused corpus case, so the kernel provably answers from the core.
The Spark `merge_field` keeps its refusals, now on top of the same code. Left for step
4: route Python `merge_field` to the core, give TS the core through wasm, and decide
the polars fast path (D3).

**Done (PR 3, Python reaches the core).** Two parts:

- The identity rollup now gives `merge_field` each member's source and the rule's
  `date_column` values. It used to pass values only, so a configured `source_priority`
  or `most_recent` rule raised and failed `resolve_clusters` (#3450).
- `merge_field` asks survivorship-core through a new native `survivorship_decide`
  (component `survivorship`), after its one-value early-outs and missing-input
  errors. It passes equality codes, `len(str(v))`, source codes and date ranks, and
  falls back to the Python strategies for `custom:` strategies or inputs the core
  cannot take as given. The corpus emitter pins `GOLDENMATCH_NATIVE=0`, so the
  Python strategies stay the reference, and the conformance test runs `merge_field`
  both ways, counting kernel calls.

Measured on the per-cluster batch path (20k clusters, 70k rows, four field rules,
10 interleaved runs): 0.2135 s Python, 0.2275 s through the core, +6.5%. Per call,
`majority_vote` is faster through the core and `source_priority` / `most_recent` are
about 0.6 us slower (interning sources, ranking dates). The first cut was +13%; most
of that was `native_enabled` itself (0.59 us a call), now memoized per
`GOLDENMATCH_NATIVE` value. Motivation class: semantic single-sourcing. The
pipeline's default golden stage is `golden_fused`, which already answered from the
core, so this cost lands on the per-cluster fallback and the identity rollup.

**Done (PR 4, TS reaches the core).** A new `survivorship-wasm` crate wraps `decide`,
and the batteries `goldenmatch` entry registers it (`enableSurvivorshipWasm`), so TS
`mergeField` decides every strategy in the core; `goldenmatch/core` keeps the pure-TS
strategies as its fallback. The corpus test runs `mergeField` both ways: through the
kernel it matches all 480 cases (counting kernel calls), and pure TS keeps its three
known gaps, which now name the kernel. Code-point lengths, date ranking and the
missing-input errors follow `merge_field`.

The boundary took three cuts to get cheap. Passing twelve typed arrays through
wasm-bindgen (a malloc and a copy each) made the golden stage 84% slower. Packing the
field into one `Int32Array` and one `Float64Array` brought that to 41%, and writing
them straight into buffers the kernel keeps in wasm memory brought it to 36%: 61.9 vs
45.6 ms for 20k clusters and four field rules, 11 interleaved runs, identical output.
Whole `dedupe()` is +1.7% at 2k rows and flat at 10k. What remains is `decide`
itself, which allocates its non-null list and per-strategy scratch on every call;
making it allocation-free (caller-owned scratch) is the first item for the Rust perf
pass, and it speeds up native's `golden_fused` too. Motivation class: semantic
single-sourcing.

**Done (PR 5, D3, #3470).** D3 measured (bench.yml suite `golden-default-route`, 64 GB runner, golden stage on zero-config rules): `golden_fused` 1.65x the polars columnar wall at 1M and 2.25x at 5M (peak RSS -10% / +2%), not within noise. With polars installed the polars path stays default as a classified fast path pinned exactly to the corpus (unique-longest confidence fixed, 9 cases; `build_golden_records_df` added as a corpus path; costs +35% / +40% wall, +2% RSS); ledger entry `default_routed: opt-in`. Without polars, zero-config rules now run through `golden_fused` instead of the per-cluster batch: 5.8x faster at 5M, 32% less peak RSS. Batch fallback sorts members by `__row_id__` (tied-length winners had varied run to run). Revisit D3 after trimming the fused wrapper's Python overhead (sort, factorize, per-cluster confidence mean, gather; the kernel is ~1/4 of its stage wall).

**Done (D3 option A).** The `golden_fused` wrapper is trimmed: the sort runs on the two key columns, user columns are read through that order, and the new kernel symbol `golden_fused_v2` derives string codes in Rust, reads text in original row order and returns Arrow arrays; independent columns resolve on scoped threads, and the confidence mean is a numpy fold matching the builtin `sum` exactly (Neumaier since 3.12). Output unchanged, values and confidences. Local (5 fresh runs, zero-config rules): golden stage 0.173 to 0.071 s at 300k (polars 0.171 s), 0.071 to 0.048 s at 100k (polars 0.088 s), 34% less stage RSS increase at 300k. 64 GB runner (run 50098571097): 0.539 vs 0.977 s for the polars path at 1M, 4.68 vs 4.67 s at 5M, lower peak RSS at both, values identical. Polars stays default until parity is shown; polars-free users get the Rust side once a goldenmatch-native release ships `golden_fused_v2`.

**Done (D3 flip).** `golden_fused` is the default golden route for the zero-config rules with polars installed whenever the loaded goldenmatch-native exposes `golden_fused_v2` (0.5.0+). 64 GB runner: 0.54 vs 0.98 s for the polars path at 1M, level at 5M (4.68 vs 4.67 s), lower peak RSS at both. The polars columnar path is the classified, corpus-pinned fallback (kernel absent or declining, a pre-v2 native, or `GOLDENMATCH_GOLDEN_FUSED=0`). Output keeps the polars path's values, dtypes and column order; cluster confidence now matches `merge_field` exactly (the polars mean was 1 ulp off on ~2% of clusters). Corpus test counting kernel calls (v2 loaded and hidden) and a `decide.rs` mutation pin the route. Ledger `survivorship-strategy-semantics-fanned-out` resolved, `default_routed: true`.

**Done (perf: decide).** survivorship-core's `decide` no longer allocates in the hot path: a caller-owned `DecideScratch` holds the non-null list and vote tallies, and `longest_pick` / `source_priority` work over indices. survivorship-wasm keeps the scratch in wasm memory, native `survivorship_decide` keeps one per thread, and `golden_fused` one per worker and per-cluster loop. A reuse test runs 4000 varying-size fields through one scratch against fresh-scratch answers (skipping a clear fails it); the 480-case corpus passes on Rust, wasm/TS and Python native. Kernel alone halves (3.36 to 1.68 ms per 80k decisions); TS golden stage +10% to +4% over pure TS (the rest is host-side `packField` encoding); TS `dedupe()`, Python `merge_field` and `golden_fused` flat, their time being Python/PyO3 encoding and wrapper overhead. Benchmarks committed: `survivorship-core/examples/bench_decide.rs`, `goldenmatch/scripts/bench_survivorship_golden.mjs`, `goldenmatch/scripts/bench_survivorship_decide.py`.

**Done (perf: host encoding).** The rest of the survivorship overhead was host-side encoding, and it is gone on both hosts. Python `merge_field` asks the core first, early-outs included, through a new native `survivorship_decide_values` that takes the field's values and interns them in Rust with `_intern`'s dict semantics (hash, then `is` or `==`), measuring `len(str(v))` only for the two strategies that read it; older wheels keep the Python encoding. TS `packField` writes codes from a reused scan list instead of a `Map` per field, skips lengths and edge lists when unused, and the loader stopped reading `memory.buffer` on every call (a detached view has length 0, which the length check already sees). Measured, fresh processes, medians, output identical: Python per-cluster path 79.7 to 50.4 ms (pure Python 73.1), TS golden stage 77.3 to 57.0 ms (pure TS 66.5), `golden_fused` flat; TS `dedupe()` at 10k rows 65 to 41 ms, mostly from grouping cluster rows in one pass instead of filtering every row per cluster. Kernel calls are counted (one per corpus case now), and mutating the Rust interning (identity-only, or the hashed path for clusters over 32 members) fails the new differential test and the corpus. No batched wasm export: a crossing costs too little to matter.

## 7. Step 5: wire the Rust code nothing calls

**Goal.** Every capability that already has a Rust kernel and a parity test reaches it by
default. Most of these are small, independent PRs.

| PR | Capability | Change | Notes |
|---|---|---|---|
| 5a | goldenpipe planner (Python) | Resolver, router, decisions and planner call `goldenpipe-core` through the JSON face behind `native_enabled`; Python stays the fallback | JSON is right here: planning is small (T5) |
| 5b | goldenpipe repair (TS) | `repair.ts` calls the wasm `build_repair_plan_json` | |
| 5c | goldenflow dates (Python + TS) | Python `dates.py` routes Arrow columns to `goldenflow-core` dates; TS `dates.ts` to the wasm | Python side is Arrow bulk |
| 5d | goldenflow phone digits and phonetic (TS) | `phone.ts`, `phonetic.ts` use the exported soundex, metaphone, phone_digits | parity test already exists |
| 5e | goldencheck checks (TS) | `goldencheck-wasm` exports freshness, sequence, age, correlation, denial; TS routes to them | core already has them |
| 5f | infermap Hungarian (TS) | `infermap-wasm` exports the assignment solver; `hungarian.ts` routes to it | |
| 5g | TS strong-ID blocking union | `blockingUnion.ts` calls `autoconfig-wasm` at runtime, not only in tests | |
| 5h | TS per-pair scorers | `scoreField` / `scorePair` route to `score-wasm` | Measure first: per-pair wasm calls may cost more than they save. Prefer batching at the callers (match-one scores N candidates as a matrix) |

**Done (5a).** `Resolver.resolve`, `Router.apply`, the three built-in decisions and the
auto-config planner (default rules) call `goldenpipe-core` first through
`core/_planner_kernel.py` and map its answer back onto their own objects; the Python
steps are the fallback, and `_planner_json` runs them under `pure_python()` so the
parity gate keeps measuring them. `tests/core/test_planner_kernel_routing.py` checks
kernel == Python on random pipelines, decisions and profiles, and that the default
path reaches the kernel. It found a kernel bug: serde_json parsed floats up to one
ulp off, so a plan's evidence drifted from its input (fixed with `float_roundtrip`).
`goldenpipe[native]` now installs the wheel.

Plus one decision for the TS batteries entry: today it auto-registers four kernels
(fs, cluster, score, identity). Registering the rest by default makes the owner the
default for Node users at a bundle-size cost. **Measure:** dist size and cold import time
of `goldenmatch` with and without each kernel. Decision D4.

**Done (5b).** goldenpipe TS `buildRepairPlan` (`src/core/repair.ts`) asks goldenpipe-core's `build_repair_plan_json` when the wasm backend is enabled; `buildRepairPlanPure` is the classified fallback, and a kernel JSON parse error (a lone UTF-16 surrogate) is the only error that falls back. `tests/parity/repair-wasm-routing.test.ts` (goldenpipe_wasm gate) counts kernel calls across the golden vectors, a host-shaped corpus, `attachRepairPlan` and a full `runDf`; a Rust rule mutation and a TS bypass both fail it. Marshaling costs at most ~30 us per call (0.92x at 100 columns), noise against a 400 to 800 ms `runDf`. Stays default_routed: false: TS goldenpipe wasm is opt-in and not shipped on npm (no publish step builds it), and Python `repair_host.py` still calls pure `build_repair_plan` (small 5a follow-up).

**Done (5c, 5d).** Dates (Python and TS), `phone_digits` and the phonetic transforms (TS) reach `goldenflow-core` by default whenever the native wheel or wasm backend is present, with Python and pure TS as conformance-tested fallbacks. A 91k-input differential fuzz found two kernel divergences from the Python reference (year 0, Python's whitespace set), both fixed in the core (0.15.0); the same pass fixed six pure-TS divergences, including a `castParams` bug that read `age_from_dob:2024-06-15` as 2024. Python dates 8 to 22x faster at 1M values (`transform_df` 2.39 s to 0.17 s); TS 1.4 to 3.2x faster except `phone_digits` (+43 ms per 1M, shipped for conformity, wasm string boundary is Rust-side perf work). Every goldenflow wasm test leg, the `wasm_flow` gate included, had been silently skipped; un-skipping found a wasm `to_integer` BigInt bug and the lane now runs the full suite. Proof: `test_dates_kernel_routing.py` and `kernel-routing.parity.test.ts`, both counting kernel calls and both catching a Rust mutation. Needs a goldenflow-native release to reach pip users.

**Done (5e).** `goldencheck-wasm` exports goldencheck-core's freshness, sequence, age, Pearson / chi-squared and denial-constraint evidence kernels as typed-array calls, one per column (or pair, or predicate space); the core's Arrow-only kernels gained slice forms the Arrow entry points now call, so each check keeps one implementation. With `enableGoldencheckWasm()` on, the TS checks reach the kernel; pure TS stays the default and fallback, now mirroring the kernel, and TS age and Cramer's V moved to Python's semantics. `tests/parity/check-kernels.parity.test.ts` replays Python-reference vectors through the kernel (call counts asserted) and pure TS; mutating any of the five kernels fails it. Whole path at 100k rows: freshness, age, correlation flat; sequence 0.4 to 0.6x; denial discovery about 8x faster; wasm +25 KB, opt-in subpath only. Left: TS age reference date (Python uses latest other date column), drift detector's old Cramer's V in stats.ts.

**Done (5f).** `infermap-wasm` exports `linear_sum_assignment_flat` (flat `Float64Array` plus dims in, flat pairs out), and `hungarian.ts` `linearSumAssignment` routes to `infermap-core::linear_sum_assignment` when the opt-in wasm backend is enabled, with pure TS in `hungarian-pure.ts` as the fallback. The wasm parity block counts kernel calls over the shared `assignment_parity.json` fixture plus 300 tie-heavy random matrices; a one-off run of 2,002 tied matrices found kernel, pure TS and Python `_lsa_pure` in exact agreement, so the core did not change. A tie-break mutation in the kernel fails three parity tests. Through the kernel the whole path is 2x to 4x faster (20x20: 4.9 vs 20.3 us; 500x500: 18 vs 36 ms). Ledger: drop "Hungarian not exported to TS" from rust-kernels-with-no-caller. Follow-up: README's `infermap/core/wasm` import path is not in package.json exports, so library users can't enable infermap wasm.

**Done (5g).** `blockingUnion.ts` `assembleStrongIdUnion` / `finalizeStrongIdUnion` call `autoconfig-core`'s `select_blocking` through the autoconfig wasm backend whenever `enableAutoconfigWasm()` has registered it, the same opt-in gate the planner and classifier use; the pure-TS ports stay as the fallback, and the backend's union methods are optional so an older registered backend still works. `tests/parity/select-blocking.parity.test.ts` runs the runtime entry points over the shared golden vectors (which the Python mirror also reproduces) with kernel calls counted, plus 500 randomized cases through `tryStrongIdUnion`; a Rust mutation in `finalize_strong_id_union` fails it. Measured: about 20 to 40 us per auto-config, whole union path unchanged within noise from 1k to 50k rows. The batteries default is unchanged (D4), so the default Node path still runs pure TS until autoconfig-wasm is registered by default.

**Done (5h).** `scoreField` sends every scorer score-core covers to score-wasm, one `score_pairs` call per pair (a new export sharing one dispatch with `score_matrix`), and `matchOne` scores each covered field as one batch. `scoreFieldTs` keeps the pure-TS scorers as the lean-core fallback and the parity reference. `tests/parity/score-pairs-routing.test.ts` counts kernel calls; two Rust mutations (wrong scorer id, shifted pairs) fail it. Against main's batteries entry, whole path over 5 fresh processes: `matchOne` 1.9-2.6x faster, `trainEM` 1.3-1.4x, zero-config `dedupe` 1.5-1.7x, single calls neutral, plus a one-time ~18 ms compile when the first kernel call is a per-pair one. Batching through the NxN `scoreMatrix` was measured 35x slower at 1k candidates and rejected.

**D4 (measured).** Batteries today ~4.09 MB raw / 1.34 MB gzip, cold import 25-28 ms. Recommend default: graph (+41.5 KB raw / 19 KB gz, +1.1 ms; identical partitions, on every dedupe) and fingerprint (+161 KB / 77 KB, +1.7 ms; identical, on the default identity path), each after switching to lazy init. suggest default with lazy init (adds the healer hint Python has on by default). sketch cheap but only lsh/SimHash blockers, measure first. Keep opt-in: autoconfig (+2.06 MB raw / 727 KB gz = +54%, +9.9 ms; classifier differs by design; wait for step 6), keyIntegrity (pure TS measured faster), perceptual (standalone API, nothing to reroute).

**Done (D4).** The batteries `goldenmatch` entry registers graph-core, fingerprint-core and suggest-core by default (eight default kernels); autoconfig, keyIntegrity, perceptual and sketch stay opt-in. All three loaders were made lazy first (registration free, wasm compiles on first use; suggest's smoke call at enable dropped). A routing test counts kernel calls on each default path and checks output against pure TS (graph, fingerprint) or the cross-language golden vectors (suggest); a mutation in each Rust crate fails it. Cost: +419 KB raw / +186 KB gzip, ~+6.5 ms cold import, dedupe() +2.7% at 2k and +1.7% at 10k with identical output (+6.5% at 2k when the hint fires and returns suggestions). Leftover: graph's JSON result crossing (+1 ms in buildClusters at 10k ids), queued for the Rust perf pass.

**Done (5a follow-up, #3469).** Python `repair.build_repair_plan` asks goldenpipe-core's `build_repair_plan_json` first behind `native_enabled`, pure Python the fallback; `repair_host` and the scan stage route through it. `tests/core/test_repair_kernel_routing.py` counts kernel calls over the core vectors, 2000 random inputs and the host path; a Rust majority-rule mutation fails it. Kernel ~25% faster on the plan, pipeline wall unchanged. The goldenpipe npm package now ships its wasm (`build_wasm: true` for goldenpipe-js; every tarball through 0.5.6 had none). `goldenpipe-planner-kernel-unwired` stays default_routed: false only because TS wasm is opt-in (enabling costs ~14 ms once).

**Done (5f follow-up, #3464).** Library users can enable the infermap kernels via `infermap/core/wasm` (the documented export did not exist before). The release build now builds the wasm into the npm package (`build_wasm: true` on infermap-js; every tarball through 0.8.4 had none), and the copy script fills `dist/node/mcp/artifacts` so `infermap-mcp` loads the kernels (it always ran pure TS before). `tests/built/wasm-subpath.built.mjs` checks it from the built package with kernel calls counted; the `infermap_wasm` lane runs it with the artifact required. Import adds ~2%, enabling ~14 ms once; tarball 754 KB to 2.2 MB (1.5 MB wasm shipped three times: follow-up to share one copy / wasm-opt). Raw fuzzy-name score differs from pure TS in the last digit (parity tests compare at 4 dp).

**Done (5e follow-up, #3465).** TS age validation measures age at Python's reference date (latest date on or before today in the first non-DOB column that has one, else today), and the drift detector's Cramer's V reads the analyzer's bias-corrected entry, the same `_cramers_v(...).value` Python's drift path uses, so `stats.cramersV` is the single TS implementation over the `chi2_contingency_stat` kernel. Python-emitted vectors (`ageReference`, `driftCramers`) replayed on wasm and pure TS with kernel calls counted; TS mutations and a Rust Yates mutation caught. Cost: +8 ms on the age profile at 100k x 6, none on drift. Python-side findings left: `_cramers_v` drops a category equal to the first column's name; a strong-to-weak drop reports no break; Arrow vs Polars readers disagree on edge date strings.

**Done (goldenpipe TS default-on, #3475).** The batteries `goldenpipe` TS entry routes the planner seams, the zero-config planner (`planPipeline`/`applyScaleHints`/`bandOf`) and `buildRepairPlan` to goldenpipe-core by default: wasm embedded as base64 and compiled synchronously on first use, no enable call and no async window; `goldenpipe/core` stays lean and opt-in. `tests/parity/embedded-default.test.ts` plus a built-bundle `test:dist` count one kernel call per path in a zero-config `runDf`, output identical to pure TS; mutations in `planner.rs` and `repair.rs` caught. Cold import and runDf wall at 500/2000 rows flat, byte-identical output; ~2 ms one-time compile, +218 KB npm tarball. Default routing exposed two kernel-path bugs, both fixed (camelCase skipIf/onError dropped by serde; crash on a missing skip_if artifact). `goldenpipe-planner-kernel-unwired` resolved, default_routed: true, with a `ts_goldenpipe_batteries` default_routing block the conformance check verifies in code.

**Done (5x, goldencheck TS).** The batteries `goldencheck` entry registers the embedded goldencheck-core wasm at import; `initSync` runs on the first kernel call, so there is no enable call and no async window, and `goldencheck/core` stays lean with `goldencheck/core/wasm` as its opt-in. A zero-config `scanData`, `createBaseline` and `discoverDenialConstraints` reach freshness, sequence, age, FDs, composite keys, fuzzy values, correlation, Benford and DC evidence with output identical to pure TS (`tests/parity/embedded-default.test.ts` counts the calls; `tests/built/default-routing.built.mjs` checks the built bundles; Rust mutations in `age.rs` and `fuzzy.rs` caught). The default scan got faster (2k rows 777 to 183 ms, 20k rows 618 to 422 ms), first-call compile ~1.7 ms, npm tarball 2.90 to 2.25 MB. Ledger: `default_routing.ts_goldencheck_batteries`.

**Done (5x, goldenflow TS).** The batteries `goldenflow` entry registers goldenflow-core, compiled to wasm and base64-embedded, at import, with `initSync` on the first kernel call. Every kernel-backed transform, the fused cleanup chains and zero-config type inference reach the Rust owner with no enable call; `goldenflow/core` stays lean and opt-in. Marshaling was trimmed first: joined column crossings take UTF-8 bytes instead of `&str`, the NUL pre-scan became a piece-count check, and `phone_digits_into` writes the column into one buffer. Built package, identical output: zero-config `transformDf` 14-17% faster at 10k-1M rows, dates and phonetic 43-52% faster at 1M, `phone_digits` +7% at 1M (was +40% before the trims), cold import +1.8 ms, tarball slightly smaller. `tests/parity/embedded-default.test.ts` and `tests/built/default-routing.built.mjs` count kernel calls; three Rust mutations caught; `default_routing.ts_goldenflow_batteries` verified by the conformance check. Left: `null_standardize` and `strip_titles` still cross once per value (Rust perf pass); goldenpipe's flow stage imports `goldenflow/core` and stays pure TS.

**Done (5x, infermap TS).** The batteries `infermap` entry registers infermap-core (embedded base64 wasm, `initSync` on first call) at import, so a zero-config `map()` runs the scorers, detect, identity layers and the Hungarian solver in the kernel; `infermap/core` stays pure TS, and `enableInfermapWasm()` and the MCP server share the embedded build. The wasm ships once (`dist/core/wasm/infermap_wasm_bytes.cjs`): npm tarball 2.21 MB to 1.48 MB. A per-field pattern-mask cache added before routing makes the default `map()` 3-4x faster than main; the kernel itself costs ~2% warm and ~15 ms once to compile. Output identical to pure TS except the raw fuzzy score, which now matches Python's last digit (pinned). `tests/parity/embedded-default.test.ts`, `tests/built/default-routing.built.mjs`; a Rust mutation fails 17 tests. goldenpipe's TS core now imports `infermap/core` so its lean entry stays wasm-free.

**Done (perf: goldenflow crossings).** In the TS batteries default, `null_standardize` and `strip_titles` now make one column crossing each (UTF-8 bytes in; a NUL-joined string or a null mask back), backed by new allocation-free core functions `strip_titles_str` and `is_null_sentinel`, which the Python native-flow arrow kernels and the fused chain also use. Built package, fresh processes: zero-config `transformDf` 22-28% faster than the #3493 head at 10k/100k/1M rows; at 1M `null_standardize` -56%, `strip_titles` -26%; `phone_digits` now level with pure TS (+0.1%); output identical. Per-column kernel counts and Python-corpus replays pin it; a Rust mutation fails five tests. Remaining: the output split in `phone_digits` (~31 ms per 1M). Python side reaches users with the next goldenflow-native release.

**Done (perf: graph crossing).** graph-core's connected components return to TS as one `Int32Array` of length-prefixed runs instead of JSON (no `JSON.parse`, no `serde_json` in graph-wasm); partitions and order unchanged; a Rust mutation failed 10 tests. Crossing 1.32 to 1.07 ms at 10k ids, 14.6 to 11.4 ms at 100k; `dedupe()` unchanged within noise. Remaining gap to the pure-TS union-find (~1.3 ms at 10k, ~15 ms at 100k) is the HashMap-based kernel: Rust-side work. **Not shipped:** batching infermap's name scorers into one call per scorer; built and output-identical, but `map()` did not move (warm 60x1000 125.0 vs 127.8 ms): the crossings cost ~0.5 ms of the scorers' 3.4 ms at 3,600 pairs, under 0.5% of `map()`.

**Done (ledger, #3514).** goldencheck/infermap/goldenflow TS batteries, TS scorers (score-wasm) and Python goldenflow dates (native kernel) all default-route; `check_thesis_conformance.py --check` now OK on main with no LATENT line. Exception noted on the entry: blockingUnion.ts under the opt-in autoconfig wasm (D4), tracked by autoconfig-matchkey-decisions-no-owner.

**Done (backlog fixes, #3501, #3503, #3505).** goldencheck Cramér's V no longer loses a category named like a column (Python built the table with a pivot keyed on values-as-column-names; now group counts, also ~40% faster). Drift reports a correlation break whenever a strong correlation's magnitude falls by more than 0.1, strong-to-weak and negative included, in Python and TS. goldencheck TS age reads DOB years exactly as chrono `%Y` does (no 19xx remap), pinned by Python-generated `dobParse` vectors replayed in TS and a new goldencheck-core Rust test; a Python profiler crash on pre-year-1 reference dates is fixed. goldenflow TS `date_shift` fails out of range with Python's error instead of emitting `10000-01-01`. Noted, not fixed: Python's Arrow date path disagrees with Polars on edge strings; `goldenflow.transform()` doesn't catch per-transform errors as `transform_df` does.

**Done when.** F4 and F5 are resolved in the ledger, and each PR carries its parity test
in CI against the rebuilt wasm.

## 8. Step 6: auto-config decisions, design first

**Goal.** The zero-config decisions that most change match results (scorer choice,
noise-aware upgrade, discriminative veto, adaptive threshold, rule application,
negative evidence, tuners, controller) get one owner. This is the largest item and gets
its own design doc before code.

**Phases.**
1. **Conformance before ownership.** A cross-engine fixture: (profile, data sample) ->
   matchkeys, thresholds, controller verdict, generated from Python and run against TS.
   None exists today, and the identity suite's first run found five TS divergences, so
   expect findings. Fix toward Python.
2. **Design doc.** Which decisions are pure functions of the profile (move to
   `autoconfig-core`, which already owns plan, classify, extrapolation, floors and the
   strong-ID union) and which need data access (stay host, as profiling IO does). JSON at
   the boundary, as `autoconfig-core` already does.
3. **Migration**, one decision family per PR, each closing its slice of the fixture.

**Measure.** Quality, not speed: every PR re-runs the auto-config quality harness. CI no
longer runs a scale quality gate (removed for cost, 2026-12-06), so the plan uses one-off
`workflow_dispatch` runs on the 64 GB runner, and records F1 per dataset before and after.
Any F1 change is a finding, not noise.

**Phase 2 design:** `2026-12-16-autoconfig-decision-ownership-design.md`.

**Done (phase 1).** A seeded, deterministic fixture of eight datasets (person, company, bibliographic, product, id-heavy, sparse names; 400 to 5200 rows) pins Python's single-pass and controller-committed auto-config decisions and the controller verdict (`emit_autoconfig_conformance.py`), and TS is held to it per decision family with an exact two-way `KNOWN` ratchet (`autoconfig-conformance.parity.test.ts`). 16 of 21 families diverge, as expected: composite and domain matchkeys TS never builds, noise-aware scorer upgrades and extra transforms, data-derived thresholds, derived-key and multi-pass blocking, missing GoldenCheck exclusions; the TS controller reports GREEN and fires no refit rule where Python goes RED and refits. Ledger `autoconfig-matchkey-decisions-no-owner` is now declared. Gated by `ts_parity_freshness` and a Python freshness test that also checks hash-seed independence. Phase 2 takes its decision families from the `KNOWN` list.

**Done (phase 2).** `2026-12-16-autoconfig-decision-ownership-design.md` assigns each of the fixture's 16 divergent families to `autoconfig-core`, with host-measured inputs crossing as JSON and nothing bulk. Reading the fixture against the code showed the TS controller's GREEN comes from inputs it never measures (block sizes fixed at 1, transitivity at 1.0), and that the negative-evidence divergence is really a blocking one. Migration runs M0 (dispatch-only 64 GB quality workflow) through M10, TS health signals first. Open: AC-1 to AC-6, chiefly whether batteries loads autoconfig-wasm by default.

AC-1 to AC-6: the design doc's recommendations were accepted as written (2026-12-16). Phase 3 starts with M0 and M1.

**Done (6, M0).** `autoconfig-quality-dispatch.yml` is a dispatch-only workflow on `large-new-64GB` that runs `scripts.autoconfig_quality report --corpus design` on a branch's merge-base and head plus a TS `goldenmatch-js evaluate` pass, prints F1/precision/recall per dataset and strategy, and fails only when a Python F1 drops more than 0.01. **M1 not shipped:** with real block sizes and transitivity, TS's 7-rule refit set (no `rule_effect_was_negative` guard, no `blocking_key_swap`) runs to `budget_iterations`, up to 5x slower (synth_product_d02 4.6 s to 23.6 s) and further from Python on the fixture. Fold M1 into M3 (route TS through Python's `DEFAULT_RULES` and guards via autoconfig-core). Prototype: branch `feat/ts-autoconfig-health-signals`, commit `bdbb5b565`.

M0 baseline on main (run 50096639272, native 0.4.0), Python F1: person 1.0, household_hardneg 1.0, ncvr_synthetic 0.999, cotenant_hardneg 0.9959, febrl4 0.9941, febrl3 0.9912, dblp_acm 0.9007, historical_50k 0.8339, dblp_scholar 0.1838 (FS forced 0.4532), amazon_google 0.1382; TS febrl3 0.8296, ncvr_synthetic 0.8437, person 0.9896.

**Done (6, M3 part 1).** The controller's refit decisions belong to `autoconfig-core`: the 19 `DEFAULT_RULES` and their guards (no-op, #127 oscillation, `rule_effect_was_negative`, `blocking_key_swap`, sparse-expand mark-fired), plus the stop check, `pick_committed` and the health rollup, as pure functions over host-measured signals (JSON at the boundary; the core returns a closed set of config edits the host applies, and asks for the two frame-scanning indicators only when a rule needs them). Python routes through four new native symbols by default; the Python code is the fallback. Python and the core agree on 1,500 random signal histories (kernel calls counted, all 19 rules fire); a Rust mutation is caught by both the Rust replay (80 committed vectors) and the Python parity test. `auto_configure_df` on the 8 fixture datasets gives identical configs and verdicts with the core on and off; wall within noise (core call ~140 us vs 51 us Python, under 1 ms per run). Next: TS routing through autoconfig-wasm with the M1 health signals and the `KNOWN` ratchet. Quality dispatch on the branch (run 50120555665): every Python F1 and FS F1 identical to the base to four decimals; TS unchanged, as expected for a PR that does not touch TS.

**Done (6, M4).** The per-column matchkey field decision belongs to `autoconfig-core` (`decide_fields`): scorer map, refdata refine, `qgram` short codes, the noise-aware upgrade, the exact-key skips (group attribute, multi-source phone, zip/geo, cardinality floor, surrogate, veto), top-5 truncation and the confidence cap. The core asks the host for what needs the frame or installed data (refdata packs available, demote and veto verdicts) and marks the fields the host attaches a TF table to. Python routes there by default (`autoconfig_fields_core.py`) and TS through autoconfig-wasm when enabled, else a pure port fixed toward Python; 199 vectors from pure Python replay in Rust, in Python and through both TS paths, kernel calls are counted on both hosts, and a deliberate Rust mutation was caught on all three. Python output did not move (the 8 fixture datasets and 3,000 random profiles give identical matchkeys with the core on and off, and against the pre-M4 code); wall is within noise on both hosts. `KNOWN` keeps fields on person and company (TS has no `address_normalize` / `legal_form_strip`, AC-4), biblio and product (classify, M2; `__color__`, M10).

**Done (6, M5).** The composite identity matchkeys (`exact_identity`, `phonetic_identity`, `exact_identity_name`) belong to `autoconfig-core` (`decide_composite_matchkeys`, `src/composite.rs`): the input is the column profiles plus each date column's sample `n_unique` (the #510 phonetic-anchor test), measured by the host; it reads no per-field scorer choice, so it does not depend on M4. Python routes through a new native symbol by default and keeps `_build_composite_matchkeys_pure` as the fallback; TS calls the core through autoconfig-wasm when the opt-in backend is registered and otherwise runs a pure-TS port, which the npm default now reaches (TS built no composites before). Python, the core and both TS paths agree on 200 committed vectors (plus 3,000 random cases in Python, kernel calls counted on both hosts), a Rust mutation of the 150-distinct anchor floor is caught by the Rust replay, the Python parity test and the TS wasm replay, and `auto_configure_df` gives identical configs on the 8 fixture datasets with the core on and off. `*.matchkeys.set` leaves `KNOWN` for person and biblio in both TS modes (product's domain keys stay for M10), and in wasm mode biblio's `controller.health` / `stop_reason` converge as well; wall is within noise on both hosts.

**AC-1 (measured, decided 2026-12-18: shrink, then default).** As built, autoconfig-wasm added +2.3 MB raw / +820 KB gzip to the batteries closure and ~6 ms of module load, almost all of it V8 scanning the base64 literal (~2.6 ms per MB; lazy init cannot remove it, and single-quoted, template and function-wrapped embeds were no cheaper). Shrinking cut the wasm 1,755,777 to 916,301 bytes and the literal's import 5.98 to 3.27 ms: `wasm-opt -Oz` (pinned binaryen 134, run by `build_autoconfig_wasm.mjs` so the committed bytes stay reproducible; CI installs it) took 20%, trimming fancy-regex's Unicode tables to perl / case / gencat (the classes the core uses, Unicode `\d \w \s \b` unchanged, golden vectors pass) took 27%, and `opt-level = "z"` with one codegen unit took the rest. With M4's field core and M5's composites it is 965,818 bytes (main ships 1,837,181); the build remaps the checkout and cargo-registry paths out of the panic locations, so no home directory ships in the bundle. Decision: register it by default in the batteries entry, lazily (`enableAutoconfigWasm()` no longer compiles at enable); lean `goldenmatch/core` is unchanged.

**Done (6, M2).** The TS default classifies columns with `classify_columns`: `profileRows` sends each column's raw values (up to 1,000 sampled rows, nulls and blanks dropped, as Python does) to the core in one call, and `autoconfig.ts::classifyColumn` passes the core's `col_type` through with no TS name overrides (`description` is now a TS kind). Lean `goldenmatch/core` runs `classifyColumnsPure`, a port of `classify.rs` with Rust's Unicode regex classes, f64 grammar and UTF-8 lengths, pinned to `classifier_vectors.json` and to 3,000 random columns against the wasm; `profileRows` replays the golden vectors with one kernel call each, a built-bundle test counts the call on the batteries default, and a mutation in `classify.rs` (description threshold 50 to 60) fails `golden.rs`, the TS golden replays, the 3,000-column agreement and the conformance ratchet. `classifier_vectors.json` gained 43 pure-Python vectors, one on each side of every threshold in `classify.rs` (description and multi-name lengths, the 0.6 / 0.4 type shares, phone and zip digit lengths, the identifier floor at n = 10, 20 and 625, the year range), and seven threshold mutations each fail `golden.rs`. `KNOWN` loses `classify` and the biblio slices of matchkey fields and weights, plus id-heavy blocking (the strong-id union now keeps `account_no`); `KNOWN_WASM` is empty, so the two TS modes diverge from Python in the same places. Cost on the batteries entry (on top of M5): +1.28 MB raw / +0.53 MB gzip, ~3.4 ms of module load on a quiet box (+9.6 ms measured with the machine's load average near 25), ~10 to 14 ms compile on the first auto-config call. Warm, the kernels take 3 to 7 ms per `dedupe()`, mostly `classify_columns`, which runs about 2x the pure port (JSON marshaling of up to 9k values plus fancy-regex at `opt-level = "z"`; `"s"` would buy ~0.5 ms per call for +113 KB). `dedupe()` output is identical except biblio (218 to 215 clusters) and product (76 to 86), the two datasets whose long-text column is now `description` and scored as Python scores it. Quality dispatch (run 50329867359, pre-M5 head): Python F1 identical, TS febrl3 0.8470 to 0.8492, walls flat or lower.

**Done (6, M8).** The negative-evidence gate belongs to `autoconfig-core` (`decide_negative_evidence`, `src/negative_evidence.rs`): identity and FD-anchor admission, the weighted anchor gate, the matchkey-field and blocking-key gates, the cardinality floor, the name-keyed scorer, the row-key and numeric-id rules, the FD-scaled penalty and the exact-key 0.5 threshold. The host measures what reads the frame (cardinality and the numeric-id flag through a `need` round-trip, FD confidence up front), and `blocking` takes any config with `keys[*].fields`, so M7's output passes straight through. Python routes through a new native symbol by default and keeps `_promote_negative_evidence_pure`; TS calls the core through autoconfig-wasm (the batteries default since M2), else a pure-TS port of the Rust on `goldenmatch/core`, and its host gained the row-key and numeric-id gates and null-as-a-value cardinality. 300 vectors from pure Python on real Arrow frames replay in Rust, Python (plus 2,000 random cases) and both TS paths, kernel calls are counted on both hosts, a mutation of the 0.5 cardinality floor was caught on all three, the 8 fixture datasets re-emit identical with the core on, off and native off, and wall is within noise on both hosts. `KNOWN` did not move: person_medium's `committed.negative_evidence` comes from its blocking key and closes with M7.

**Done (6, M6).** The auto-config column exclusions belong to `autoconfig-core` (`decide_exclusions`, `src/exclusions.rs`): the six GoldenCheck preflight detectors (audit timestamps, system hashes, lifecycle flags, free-text notes, foreign-system IDs, sentinel values), their order and the force-include / force-exclude / skip overrides. The host measures each column the core asks for (the detector profile and a 1,000-value head sample as `str(v)`) and folds the #858 source-correlated columns into `force_exclude`. Python routes `detect_autoconfig_exclusions` there by default and keeps `decide_exclusions_pure` as the fallback; TS, which ran no detectors, now runs them in `autoConfigureRowsIterate` before the controller, through autoconfig-wasm (the batteries default since M2), else a pure port. 276 vectors from pure Python replay in Rust, Python and both TS paths (plus 2,000 random cases in Python), kernel calls are counted on both hosts, and a Rust mutation (dropping `state` from the lifecycle pattern) was caught on all three. Python configs did not move (conformance `--check` with the core on and off); the only Python change is that the soft-delete evidence lists its first distinct values in sample order rather than set order. `committed.exclusions` and sparse_person `committed.blocking` leave `KNOWN` (`KNOWN_WASM` stays empty), and product's committed fields now differ only by `__color__` (M10). Python wall is within noise; TS adds about 5 to 13 ms on 5,200 rows and cuts product_small from 1,044 to 150 ms in wasm mode (487 to 126 ms pure), since its `description` is no longer classified or scored.

**Done (6, M7, Python half).** The auto-config blocking builder belongs to `autoconfig-core` (`decide_blocking`, `src/blocking.rs`): the exact-key gates, surrogate and scale-safety checks, cost-aware demotion, bounded compounds, the text-corpus strategies, the strong-ID union, the greedy compound, the name / geo / date passes and their degenerate fallbacks, plus `decide_blocking_promotion` for the adaptive and learned promotions. It runs as "core asks, host measures" over several rounds: the host answers null rates, group-bys, coverage, joint cardinality, the bibliographic and embedder probes and the LLM key suggestion, and the core returns the `BlockingConfig` fields Python sets and its log lines. Python routes `build_blocking` there by default and keeps `_build_blocking_pure`; 433 vectors from pure Python (13 real fixture calls, 420 seeded random frames, every strategy) and 120 promotion cases replay round by round in Rust and Python, kernel calls are counted, and two Rust mutations (dropping `phone` from the exact types in phase 1, a 0.4 compound null ceiling in phase 2) were caught by both, then reverted. Python configs did not move on the 8 conformance datasets with the core on or off, and wall is within noise. The TS half (pure-TS port, host measurements on rows, wasm routing, the `v0.blocking` / `committed.blocking` KNOWN shrink) follows as its own PR.

**Done (6, M7, TS half).** TS `buildBlocking` now asks `autoconfig-core` too: through autoconfig-wasm in the batteries entry, else `decideBlockingPure`, a direct port of `blocking.rs` (AC-3). The TS host answers the same measurement asks over the rows that Python answers over a polars frame. Both TS paths replay all 445 blocking vectors and 120 promotion cases round by round, and three Rust mutations (phase 1, phase 2, and the pairs-per-row budget boundary) were caught on wasm and on the port, then reverted. The conformance ratchet closed person and company blocking, M8's person_medium negative-evidence row and the person_medium controller rows; biblio and product wait on the derived keys (M10). TS F1 moved on ncvr_synthetic from 0.8490 to 0.9828 and on febrl3 from 0.9472 to 0.9552. The cost is wall: the Python-matching `birth_year` key gives ncvr 16x more candidate pairs, and its `dedupe()` goes from 0.22 to 0.58 s, almost all of it scoring.

**Done (6, AC-4).** `legal_form_strip` and `address_normalize` belong to `transforms-core` (`src/refdata.rs`), the crate that already owns the goldenmatch transform chain; goldenflow-core was not used because its company and address kernels have different semantics and it would bring `phonenumber` into native and score-wasm. The pack data is embedded, generated from the bundled JSON by `emit_refdata_transforms.py`, along with 2,070 golden vectors from the pure-Python functions. Python reaches the core through new native symbols `refdata_transform` and `refdata_transform_batch` (the Arrow column path makes one batch call per transform), and TS reaches it through score-wasm in the batteries entry, with a pure-TS port for the lean core. TS now reports the business and address packs as available, so company and person_small `matchkeys.fields` converge and leave `KNOWN`; person_medium now differs only in M5's composite name order (TS puts last_name first). A Rust mutation fails the Rust, Python-native and TS-wasm replays; output is identical with the kernel on and off. Python batch at 100k values is 3.2x and 2.6x faster than before (245 to 76 ms, 245 to 95 ms); TS and both `dedupe` walls are flat within noise, so the gain is semantic single-sourcing. On the pre-M2 base, TS febrl3 F1 dipped 0.9191 to 0.9175 (18 true pairs lost) because TS typed `address_1` / `address_2` as `address` where Python types them `name`, so only TS normalized them; the transform outputs on those values matched Python on every path. With M2's classify, TS febrl3 is identical to main (0.9552). Left: score-core's alias-match `strip_legal_form` regex is a second copy, `naics_normalize` has no TS owner, and pip users need a goldenmatch-native release.

**Done (6, M10 prerequisite: domain extraction).** The per-row domain extraction Python runs (the electronics `__brand__` / `__model__` / `__model_norm__` / `__color__` / `__specs__`, the software `__sw_*__` columns, biblio `__title_key__`, `__extract_confidence__` and the data-driven product subdomain) belongs to score-core's `domain` module, which keeps Python `re` semantics on any string (Python's `\w` / `\b` / `\s`, IGNORECASE folding, code-point lengths). Python routes there by default through the native `domain_extract_columns` (Arrow in and out, GIL released); TS reaches it through score-wasm, which the batteries `enableScoreWasm()` registers, and `goldenmatch/core` keeps an exact pure port. TS `extractFeatures` now follows Python's `extract_features` and `DOMAIN_EXTRACTED_COLS` is Python's 12. 1,000+ Python-emitted vectors replay in Rust, in Python and through both TS paths, with the same columns and profiles on product_small and biblio_small; kernel calls are counted on both hosts, and two deliberate Rust mutations (a `__title_key__` length rule, a color word) were caught on both. Wall, 5 fresh processes, identical output: Python 2.6 to 7.7x faster at 100k rows and 9.5 to 13.3x at 1M (one-time ~12 ms pattern compile per process); TS warm 1.0 to 1.5x pure TS at 10k to 100k. The kernel first lost on wasm (0.2x) until each lookaround pattern got a superset DFA prefilter, which keeps the output identical by construction. The score-wasm embed shrank by stripping symbols (1.98 MB to 1.90 MB base64). `KNOWN` does not move: TS auto-config does not call the extraction yet. Left for M10: detection and the matchkey choice into autoconfig-core, then TS auto-config extracting and keying on these columns.

**Done (6, M9).** The weighted threshold belongs to `autoconfig-core` (`decide_threshold`, `src/weighted_threshold.rs`) in the three steps Python takes at three points of the build: the ladder (`build_matchkeys`), the null / length nudge (v0 step 3) and `finalize` in `_rebuild_from_decisions` (drop the fields the final blocking makes constant and rescale the threshold over the surviving weight, then drop the fields `full_n_distinct` says are constant). The final blocking crosses as its `keys` / `passes`, so M7's output passes straight through, and the host measures `full_n_distinct`. Python routes through one new native symbol by default and keeps `_adaptive_threshold_pure`, `_nudge_weighted_thresholds_pure` and `_finalize_weighted_matchkeys_pure`; TS calls the core through autoconfig-wasm when registered and otherwise runs a pure-TS port of the Rust, so TS now runs the rescale and constant drop it never had. The thresholds are bit-exact, not within a tolerance: the core reproduces CPython's compensated `sum` and round-half-even `round(x, 4)`, and `autoconfig-core` now parses JSON floats with serde_json `float_roundtrip`, which also moves one product `avg_len` by an ulp in the M4 and M7 vectors (the native profile now equals the pure one). 390 vectors from pure Python (360 random, 30 recorded from the 8 fixture datasets) replay in Rust, in Python (plus 3,000 random cases through the host entries) and through both TS paths, kernel calls are counted on both hosts, and a Rust mutation of the nudge step is caught by all three; `auto_configure_df` and v0 give identical matchkeys on the 8 fixture datasets with the core on and off, and the conformance emitter's `--check` is clean. `KNOWN` does not shrink: fed Python's inputs the shared decision gives Python's values (biblio 0.6368), but on the fixtures the inputs still differ: with M2 and M7 in, TS reaches biblio's 0.70 ladder and shares the blocking builder, and what is left on biblio and product is the rescale over the domain-extracted `__title_key__` / `__brand__`, which TS can extract since the M10 prerequisite but its auto-config does not call yet (M10). Committed person_medium, an exact matchkey's NE-promotion threshold, closed with M7; the rows that remain now name their real cause. Wall (median of 5 fresh processes, against main): `autoConfigureRows` is within noise in both TS modes (person_medium 9.46 vs 9.96 ms pure, 11.47 vs 11.80 ms wasm; biblio_small 2.33 vs 2.32 ms pure, 3.21 vs 3.28 ms wasm); one threshold call costs 0.5 us on the pure port and 5.5 us through wasm (JSON marshaling), three per config. Python's whole path is within noise with the kernel on and off; a kernel call costs about 10 us more than the pure path.

## 9. Decisions needed

| # | Question | Recommendation (all accepted 2026-12-16) |
|---|---|---|
| D1 | Snowflake adopts the oldest-wins merge survivor (a behavior change for new merges) | Yes; two rules for one decision is the bug |
| D2 | EM: where `em_core` and Python disagree, Python is the reference, and "numerically equivalent" at a stated tolerance is the bar | Yes |
| D3 | Survivorship: retire the polars path as the default if `golden_fused` is within noise at 1M / 5M | Yes, measured first. Measured not within noise (1.65x at 1M, 2.25x at 5M, #3470): polars stays the default where installed, `golden_fused` is the default without it. Revisit after trimming the fused wrapper. After the trim (#3495) the fused kernel was faster at 1M and level at 5M, so it became the default with polars installed too (#3502) |
| D4 | TS batteries entry registers every shared kernel by default | Decide per kernel from the size / import-time measurement. Decided (#3474): graph, fingerprint and suggest by default; keyIntegrity, perceptual and sketch stay opt-in. autoconfig (AC-1, M2): default after shrinking the wasm 1.84 to 0.97 MB (+1.26 MB raw / +0.52 MB gzip, ~3.3 ms import, lazy compile) |
| D5 | Fallback policy (frame §11, Tier 4): pure-Python and lean-core TS fallbacks stay exact indefinitely | Yes; it keeps the no-wheel install honest |

## 10. Order and size

| Step | PRs | Size | Depends on |
|---|---|---|---|
| 1 Ledger | 1 | S | none |
| 2 Merge survivor | 2 to 3 | S to M | 1, D1 |
| 3 EM | 4 | M | 1, D2; bench dispatch |
| 4 Survivorship | 5 | L | 1, D3; bench dispatch |
| 5 Wiring | 8 + measurement | S each | 1; 5h and D4 need measurement |
| 6 Auto-config | fixture PR + design doc + several | XL | 1; quality dispatches |

Steps 2, 3 and 5 can run in parallel after step 1; 4 waits for 3 only for runner time;
6 starts with its fixture whenever there is room, since finding the divergences is
useful on its own.

## 11. Status, 2026-12-18

Steps 1 to 5 are done, and `check_thesis_conformance.py --check` reports no drift on
main. Step 6 has its fixture, its design, the M0 quality workflow and M3's Rust core
with Python routing. Since the 2026-12-17 status:

- D3 is closed: the fused golden kernel is the default golden route with or without
  polars (#3495, #3502), and `survivorship-strategy-semantics-fanned-out` is resolved.
- `rust-kernels-with-no-caller` is resolved (#3514): goldencheck, infermap and goldenflow
  TS route to their cores by default (#3492, #3494, #3493), as goldenpipe does (#3475).
- Released: goldenmatch 3.27.0 (requires goldenmatch-native 0.6.0, which carries the
  autoconfig refit core and `golden_fused_v2`), goldenmatch-native 0.5.0 and 0.6.0,
  goldenflow-native 0.29.1, goldencheck 3.7.1, goldenflow 2.4.1, goldenmatch-js 2.1.1,
  goldencheck-js 0.10.1, goldenflow-js 0.21.1 and golden-suite 0.5.17.

Still open:

- Step 6 phase 3: M3's TS half (route the TS controller through autoconfig-wasm, fold
  in M1's measured health signals, move converged families out of the fixture's
  `KNOWN` list, re-run the quality dispatch), then M4 to M10. Since M2 the batteries
  entry registers autoconfig-wasm by default (AC-1), so the classifier, `blockingUnion.ts`,
  the field decision and the refit decisions reach autoconfig-core on the default TS path.
- Release workflow gaps (#3491: stale `uv.lock` on a rerun, release branches stuck
  behind main, CI racing PyPI's index) are fixed on their branch and wait to merge;
  this round hit all three again (manifest conflicts on #3511 and #3518, `unlocked_resolution`
  on #3520).
- Rust perf pass, for costs accepted for conformance: the graph kernel's HashMap
  components (~1.3 ms behind pure TS at 10k ids), host-side value encoding around
  survivorship in TS (`packField`, +4% over pure TS) and Python/PyO3, the
  `phone_digits` output split (~31 ms per 1M values), and the Python survivorship
  per-cluster path (+6.5%, #3451).
- Found on the way, now fixed (`fix/goldenflow-date-and-transform-errors`): the Python
  date paths and `transform()` error handling. Its follow-up is fixed too
  (`fix/goldenflow-float-datetime-text`): a non-text column reaches a string op
  through one canonical text form on every engine (`_text_form` /
  `_text_series`, goldenflow-js `String(v)` / `dateText`). A whole float reads as
  its integer (`1995.0` -> `"1995"`, a year), any other float as its float string
  (no longer truncated or nulled by `transform_df`), and a datetime as
  `str(datetime)`, which goldenflow-core parses. Number parsers keep Polars'
  `cast(Utf8)` form.
