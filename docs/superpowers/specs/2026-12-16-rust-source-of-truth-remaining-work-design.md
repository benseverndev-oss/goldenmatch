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

## 9. Decisions needed

| # | Question | Recommendation (all accepted 2026-12-16) |
|---|---|---|
| D1 | Snowflake adopts the oldest-wins merge survivor (a behavior change for new merges) | Yes; two rules for one decision is the bug |
| D2 | EM: where `em_core` and Python disagree, Python is the reference, and "numerically equivalent" at a stated tolerance is the bar | Yes |
| D3 | Survivorship: retire the polars path as the default if `golden_fused` is within noise at 1M / 5M | Yes, measured first |
| D4 | TS batteries entry registers every shared kernel by default | Decide per kernel from the size / import-time measurement |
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
