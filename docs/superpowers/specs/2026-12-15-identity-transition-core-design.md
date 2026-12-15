# One owner for identity decisions: conformance first, then a Rust transition core

**Status:** proposed, 2026-12-15
**Frame:** [one-product-two-engines.md](../../../context-network/architecture/one-product-two-engines.md) (decision 0047), [identity-control-plane-manifesto.md](../../../context-network/architecture/identity-control-plane-manifesto.md), decision [0064](../../../context-network/decisions/0064-identity-control-plane-stays-on-postgres-sqlite.md)

## 1. What this is, and what it is not

The ask was to move the identity plane onto the Arrow-native, Rust-authoritative
model the compute engine uses. The frame rules out half of that and asks for the
other half:

- **Ruled out: Arrow in the transaction semantics.** The control plane is
  transaction-native (frame §8.1). 0064 measured the Arrow/Rust-store idea at 5M
  rows: the store engine made a 0.1% difference to peak memory. The memory was
  Python row-building, and fixing that inside the control plane took peak RSS
  down 38%. Storage stays SQLite by default and Postgres optionally. Snowflake and
  Mongo stay as they are.
- **Asked for: one owner for identity-transition logic.** Frame §2.1 lists
  "identity-transition logic where a single source is valuable" as a Rust
  capability. Today that logic has two hand-written owners (Python and a
  TypeScript port) and they already disagree (§2.3).

So this design does two things, in order:

1. **Phase A (conformance):** a shared, language-neutral fixture suite for the
   identity semantics, which both languages run. This is the manifesto's C3
   milestone, and in this repo it's what defines correctness (frame §3).
2. **Phase B (Rust core, gated):** move the *decisions* (what happens to each
   cluster, and what manual merge, split, claim and mediation do) into a pure Rust
   crate that Python calls natively and TypeScript calls through WASM. Storage,
   transactions, id minting, clocks and the bulk write path stay in each host.

Phase B starts only after Phase A has landed and the decisions in §6 are made.

## 2. Where things stand (verified 2026-12-15)

### 2.1 Already done; the manifesto is out of date

| Manifesto item | State | Evidence |
|---|---|---|
| C1: versioned `ResolutionBatch` + `apply_batch(store, batch)` | **Done** 2026-07-27, data fold included | `parity/thesis_conformance.yaml` (entry at line 121); `resolve.py:928` |
| C2: persisted block index | Done | ledger, `block_index.py` |
| C3 (part): one golden-record rollup | **Done** | ledger `three-golden-record-implementations: resolved`; `_survivor_value` routes through `core.golden.merge_field` |
| C3 (rest): spec entries + fixtures for the §5 semantics | **Not started** | no shared identity fixtures beyond the two in §2.2 |
| C4: bounded incremental work | Done | `test_incremental_scale.py` |

The manifesto still lists C1 and C3 as open, and the `resolution_batch.py`
docstring still calls the data fold "the C1 follow-on". Both get corrected in PR A1.

### 2.2 Two implementations, one shared fixture

| | Python (`goldenmatch/identity/`) | TypeScript (`src/core/identity/`) |
|---|---|---|
| Role today | Reference, full feature set | Hand port of a subset, "structural parity" |
| Resolve (create / absorb / merge / weak conflict) | `resolve.py` (`apply_batch`, ~1,000 lines incl. bulk path) | `resolve.ts` (393 lines) |
| Manual merge / split / claim | `query.py` (incl. `promote_claim`, `amend_claim`, `revoke_claim`) | `query.ts` (no promote / amend / revoke) |
| Conflict mediation | `mediation.py` | `mediation.ts` |
| Audit seal + verify | `audit.py` | `audit.ts` |
| Not in TS at all | `deterministic_merge_keys`, `field_strategies` survivorship, `stabilize.py`, `stitching.py`, the #2197 re-observation rule | |
| Shared fixtures | `resolve-clusters.json` (3 runs, counts + final grouping), `identity/audit-hash.json` | same two |

Python's 60 identity test files are Python-only. Nothing else checks that
TypeScript makes the same decisions.

The Postgres extension doesn't have a third implementation: `goldenmatch_identity_resolve` calls the
Python bridge.

### 2.3 They already disagree

Resolving the same two-record cluster three times with run names r1, r2, r3:

| Run | Python `edges_added` | TypeScript `edgesAdded` |
|---|---|---|
| r1 | 1 | 1 |
| r2 | 0 | 1 |
| r3 | 0 | 1 |

Python fixed this in #2197: a pure re-observation writes nothing. TypeScript
writes a `same_as` edge for every scored pair on every run (`resolve.ts:332`), so
its edge table grows without bound under repeated resolves. The shared fixture
missed it because none of its three runs repeats a cluster. That one gap is the
case for Phase A.

**Update (PR A2):** the suite's first TypeScript run found five divergences, not
one, all fixed in A2: the #2197 re-observation edges; a merge dropping the loser's
conflicts instead of carrying them to the winner; no actor on events and edges;
no-PK record ids as the bare 64-hex fingerprint instead of the canonical
`<source>:h1:<12>`; and the in-memory store de-duplicating edges without `kind`,
which dropped a pair's conflict edge when it also had a `same_as` edge.

**Update (PR A3):** A3 brought the suite to 23 scenarios covering A.1 to A.14. It
found one nondeterminism in Python: the deterministic-merge survivor was the
smallest UUIDv7, random for entities created in the same millisecond. A3 makes it
the oldest entity, ties going to the smallest record id held (SQLite and Postgres;
the Snowflake backend keeps the old rule). A3 also recorded three behaviors for
Phase B to decide rather than change in passing: golden records are not recomputed
after manual operations, deterministic merges write no audit events, and a claim
can leave an empty active entity. The list is in
`context-network/architecture/identity-transitions.md`, "Known gaps".

## 3. Goals and non-goals

**Goals**
- Every load-bearing identity transition has a shared fixture that each
  implementation must pass, or a declared, ledgered reason it doesn't.
- The divergences that suite finds are fixed or declared, not left silent.
- (Phase B) One implementation of the decisions, routed by default, with the
  pure-Python version kept as a conformance-tested fallback (frame decision 2).

**Non-goals**
- Changing the store, the schema, the transaction model or the bulk write path.
- Arrow inside transaction semantics. Arrow appears only at the bulk resolve
  boundary in Phase B (§5.3), which the frame allows (§8.1, "batch reconciliation
  input").
- Performance work. Phase B's motivation class is semantic single-sourcing; its
  bar on speed and memory is "no regression" (§5.5).
- Porting Python-only features (stitching, stabilization, the distributed path)
  to TypeScript in Phase A. A fixture for a feature TS lacks is declared as not
  ported, not implemented on the spot.

## 4. Phase A: the identity conformance suite (C3)

### 4.1 Fixture format

One JSON file per scenario. A scenario is an ordered list of operations applied to
an empty store, then the expected observable state:

```json
{
  "scenario": "reobserve_same_cluster_writes_nothing",
  "spec": "§A.4",
  "ops": [
    {"op": "resolve", "run": "r1", "rows": [...], "clusters": [...], "options": {...}},
    {"op": "resolve", "run": "r2", "rows": [...], "clusters": [...]},
    {"op": "merge", "entities": ["E1", "E2"], "actor": "steward"}
  ],
  "expect": {
    "summaries": [{"created": 1, "edges_added": 1, ...}, {"created": 0, "edges_added": 0, ...}],
    "ownership": {"src:a": "E1", "src:b": "E1"},
    "entities": {"E1": {"status": "active", "golden_record": {...}}},
    "events": [["E1", "created", {...}], ...],
    "edges": [["E1", "src:a", "src:b", "same_as", "r1"]]
  }
}
```

**Normalization.** Entity ids are UUIDv7 (random and time-based) and timestamps are
wall-clock, so the runner relabels entities `E1, E2, ...` in order of first
appearance and drops timestamps, except where a scenario tests ordering, which
uses an injected clock. Under that relabelling the expected state is compared
**exactly**: ownership, statuses, event kinds and payloads, and the edge set.
That's the frame's "exact" level for event representations and the
"semantically equivalent" level for merge-winner choice (§3.3).

**Oracle.** Python generates the expected values (`scripts/emit_identity_conformance.py`),
following the existing `emit_resolve_fixture.py` pattern. The fixtures are
committed under the TS parity fixture tree, and the existing
`regen_ts_parity_fixtures.sh` + `ts_parity_freshness` CI job catch drift. Python
is the oracle only until Phase B; after that the fixtures, not any
implementation, are the definition (frame §3).

**A harness that measures nothing must fail.** The runners assert the number of
scenarios they loaded and that every scenario ran at least one op (the 0064
lesson).

### 4.2 Scenarios, by semantic

Prose spec entries only where fixtures alone leave intent ambiguous (marked "prose").

| # | Semantic | Scenarios |
|---|---|---|
| A.1 | Create | new cluster → one entity; singletons on and off |
| A.2 | Absorb | cluster overlapping one entity adds only the new records |
| A.3 (prose) | Merge winner | most members wins; tie → oldest `created_at`; losers retired with `merged_into` |
| A.4 (prose) | Re-observation and replay | same cluster under a new run writes nothing (#2197); same run name replayed is a no-op |
| A.5 (prose) | Weak-cluster conflict | confidence below threshold flags the bottleneck pair as `conflicts_with`; threshold 0 disables it |
| A.6 | Merge with prior conflict | merging entities that have a recorded conflict flags it |
| A.7 | Deterministic merge keys | the `deterministic_merge_keys` path (TS: declared not ported) |
| A.8 | Golden record | `most_complete` default; configured `field_strategies` (TS: declared not ported) |
| A.9 (prose) | Manual merge / split | steward merge, split of a record out, events on both sides |
| A.10 (prose) | Claims | claim is idempotent; promote / amend / revoke (TS: declared not ported) |
| A.11 (prose) | Mediation | `same` / `distinct` / `defer`; re-mediating the same pair appends a new verdict |
| A.12 | Audit | seal then verify; a tampered event fails verification |
| A.13 | Record ids | `source:pk` with a PK column, content fingerprint without |
| A.14 | Stabilization | cross-run consolidation (TS: declared not ported) |

The prose entries go in a new `context-network/architecture/identity-transitions.md`, beside the manifesto, with one section
per "prose" row, each linking its fixtures. Before writing each one, check it against the
manifesto's §5 wording and the code; where they disagree, the code's current
behavior is what the fixture records and the prose explains.

### 4.3 Runners

- **Python:** `tests/identity/test_conformance.py`, run against the SQLite store
  always and the Postgres store in the existing `python_goldenmatch_postgres` lane
  (path-filtered on `identity/**`, per 0064).
- **TypeScript:** `tests/parity/identity-conformance.test.ts`, against
  `InMemoryIdentityStore` and `SqliteIdentityStore`.
- A scenario TS deliberately doesn't support carries `"ts": "not_ported"` plus a
  reason in the fixture, mirrored in the ledger. The runner fails if a
  `not_ported` scenario starts passing, so the declaration can't go stale.

### 4.4 What Phase A fixes

- The #2197 divergence in `resolve.ts` (small, and a real bug for TS users).
- Any further divergence the suite finds that's a bug rather than a missing
  feature. Missing features are declared, not built.
- A new ledger entry in `parity/thesis_conformance.yaml` for the TS identity port
  as a second implementation, `default_routed: true`, pointing at this design.
  It was undeclared until now.

## 5. Phase B: the Rust identity-transition core (gated on §6)

### 5.1 Step zero: split decide from commit, in Python

`apply_batch` makes its decisions in the middle of its store reads and writes and the bulk
fast path (`resolve.py:1440-1720`). Before any Rust, refactor the Python into:

- `decide(batch_view, ownership, node_ages, prior_conflicts, run_events, config) -> Transitions`:
  pure, no I/O, no clock, no id minting. New entities come back as labels.
- `commit(store, transitions)`: the existing writes, bulk path, minting and timestamps.

This must be byte-identical. Proof: the Phase A suite, the 60 existing identity
test files, and the existing equivalence tests (`test_prep_streaming_equivalence`,
`test_postgres_bulk_payload_parity`, `test_resolve_batch_parity`). 0064 warns that
`apply_batch` is load-bearing with many branches; this step is where that risk
lives, and it pays off even if Phase B stops here, because the decisions become
testable without a store.

**Done (B0):** `goldenmatch/identity/transitions.py` holds `decide_cluster` (one
cluster's create / absorb / merge decision, changed records, evidence edges and
weak-cluster conflict) and `carried_conflicts`. `apply_batch` calls them and keeps
every write, timestamp and bulk row where it was. Checked against `main` on 300
random multi-run histories, bulk path on and off: identical except where `main`
was random. `main` disagreed with itself on 4 of the 300, because it carried a
merge's conflicts forward in set order, and when two losers held the same pair
the kept copy's `from_entity` varied by run. The refactor uses loser rank order
and agrees with itself on all 300.

### 5.2 The crate

**Done (B1):** `packages/rust/extensions/identity-core` decides a chunk of clusters
(create / absorb / merge, the winner, ranked losers, and which members changed)
from integer-encoded input: per member, the owning entity's index or a marker for
"unowned" and "no record id", and per entity an age rank. Record and entity ids
never cross the boundary. `native/src/identity.rs` exposes it as
`identity_decide_clusters`; `transitions.decide_actions` calls it once per 8,192
clusters and keeps `decide_action` as the fallback. The calling convention is
integer lists rather than Arrow: at chunk size the conversion is small, and the
measurement below shows no cost. A merge tie between entities with no stored node
now resolves to the first one met in the cluster, on both paths; the old fallback
read the store mid-loop and took the current time for such entities, which made
the outcome depend on call order.

Measured locally on SQLite at 100k rows (3 runs each, `bench_identity_control_plane.py`):
cold wall 3.14 to 3.24 s native against 3.42 to 3.43 s with `GOLDENMATCH_NATIVE=0`,
and with half the clusters re-resolved (absorb and merge) 1.59 to 1.60 s against
1.72 to 1.74 s. `GOLDENMATCH_NATIVE=0` also turns off the other kernels, so this
shows no regression rather than a clean identity-only speedup. B2 still measures
1M and 5M.

Not in B1: the evidence selection and conflict carry-forward (still Python, a
per-pair filter that would cost more to cross the boundary than to run), the
manual operations (merge, split, claim, mediation), and `identity-wasm` (B3).

**Done (B3).** `packages/rust/extensions/identity-wasm` wraps `identity-core` for
TypeScript (77 KB of wasm, inlined as base64 like the other kernels). Per D2 (a),
`resolveClusters` has no TypeScript copy of the rule any more: it encodes each run's
clusters once, makes one `decideClusters` call, and keeps every store write. The
batteries entry `goldenmatch` registers the kernel at import. `goldenmatch/core`
stays wasm-free, so its callers import `goldenmatch/core/identity-wasm` and call
`enableIdentityWasm()`; without it `resolveClusters` throws
`IdentityWasmRequiredError` naming that import. That is a breaking change for the
lean entry, so it ships as goldenmatch-js 2.0.0. The identity conformance suite
passes unchanged through the wasm (TS on in-memory and SQLite), and CI rebuilds the
wasm from the live core and reruns the suite whenever the core changes.

**Done (B4).** Ben chose to move the manual operations into the core too, so the
one-owner rule holds for every identity decision, not just resolve. Each one is a
precondition check or a small choice (which records a split moves, whether a claim
moves anything, whether mediation splits, which conflicts are still open), so the
core's `ops` module returns a decision or an error code and every read and write
stays in the host. Calls go through one JSON entry point, `identity_manual_op`,
behind the core's `json` feature, so the native and wasm bindings carry no dispatch
of their own (§5.3 already prescribed small JSON for these). Python keeps its
checks in `goldenmatch/identity/manual_ops.py` as the fallback, checked against
the native core on 500 random requests. Writing the rules down found one
inconsistency: a verdict with an unrecognized resolution was open in
`open_conflicts` but neither open nor resolved in `mediation_summary`; the core
treats it as no verdict everywhere. B5 routes TypeScript to the same entry point
through `identity-wasm` and deletes its copies.

**Done (B5).** `identity-wasm` exports the same `manual_op` entry point (the wasm
grows from 77 KB to 130 KB, mostly the JSON parser). TypeScript's merge, split,
claim, mediation and open-conflict list ask it and keep their writes and messages;
their hand-written checks, and the verdict bookkeeping in `mediation.ts`, are
deleted. TypeScript never had the claim lifecycle or the mediation summary, so
there was nothing to route for those. The Node surfaces (CLI, MCP identity tools,
REST routes) enable the core themselves (`src/node/identity/ensure-identity-core.ts`),
since Node can always compile wasm; only direct `goldenmatch/core` callers enable
it by hand, as for `resolveClusters`. With B5 every identity decision has one
owner; evidence selection and conflict carry-forward stay host code, per §5.2.

The original plan:

- `identity-core` (pyo3-free, like `fingerprint-core`/`cluster-core`): `decide`
  for resolve batches, plus small functions for manual merge, split, claim
  (+ promote / amend / revoke) and mediation outcomes.
- Python binding: added to the `native` module. TS binding: `identity-wasm`.
- Record-id derivation keeps using `fingerprint-core`, which already owns it.
- The golden-record rollup stays in `core.golden` for now. `survivorship-core` is
  deliberately narrow (Spark's values-only call); extending it is a separate decision.

### 5.3 Calling convention

- **Bulk resolve:** one call per `flush_rows` chunk. The input is an Arrow record batch
  (cluster id, record id, row ordinal, current owner, owner age) and the output is a
  transitions table. This is the only Arrow in the design, and it's at the
  boundary the frame names.
- **Manual operations:** scalar or small-JSON calls. No Arrow (frame §2,
  "simpler types for small calls").

### 5.4 Routing

- **Python:** native is the default when the wheel is present; the pure-Python
  `decide` from §5.1 stays as the fallback and must pass the same fixtures (frame
  decision 2: a no-wheel install keeps full fidelity).
- **TypeScript:** `identity-wasm` only, no fallback (decision D2 (a), done in B3).

### 5.5 Measurement

Bar: no wall or peak-RSS regression on the `apply_batch` cold path at 1M and 5M,
SQLite and Postgres, using `scripts/bench_identity_control_plane.py` with
`_RJEM_MALLOC_CONF` set as the root CLAUDE.md requires. No workflow runs that
bench today, and the scale runs need the 64 GB runner, so dispatching it needs
Ben's go-ahead (no paid-runner schedules). A per-cluster FFI call would regress at
5M; that's why §5.3 batches per chunk.

**Result (B2, 2026-12-15).** `bench-identity-control-plane.yml` on the 64 GB
runner, base = the commit before B1 (`d0bfc2fd2`), head = `main` with B1, median of
3 runs per cell, cold and with half the clusters re-resolved (incremental):

| rows | phase | SQLite head/base wall | Postgres head/base wall | peak RSS head/base |
|---|---|---|---|---|
| 1M | cold | 1.014, 1.023 | 1.008 | 1.008 to 1.010 |
| 1M | incremental | 1.001, 0.996 | 1.029 | 0.999 to 1.008 |
| 5M | cold | 1.015, 1.025 | 1.014 | 1.004 to 1.005 |
| 5M | incremental | 1.010, 1.030 | 1.023 | 1.001 to 1.004 |

(Two SQLite runs, runs 49620933571 and 49627958751; Postgres from the second, after
#3420 added the missing `postgres` extra.) The Rust core is within 1 to 3% of the
Python decision on wall and within 1% on peak RSS, and the gap is consistent
rather than noise: on cold paths the slowest base run is usually faster than the
fastest head run. Ben's call: that is a pass. The Python path and both stores had
been tuned hard for this workload, and the point of B was one owner for the rule,
which the core matches out of the box. The likely cost is the Python-side encoding
of each chunk into the core's integer arrays; it has not been profiled.

## 6. Decisions needed from the owner

**Decided 2026-12-15:** D1 yes, build Phase B. D2 (a), delete the TS decision code
and route TS identity to `identity-wasm`. The reasoning below is kept as the record.

**D1. Do Phase B at all, or stop after Phase A?** Phase B doesn't reduce the
implementation count by itself: today there are two (Python, TS). After Phase B
there's Rust plus the Python fallback the install policy requires, plus the TS port
unless D2 removes it. The gain is that TS stops being an independent, reduced
reimplementation, and the Python fallback becomes a fixture-checked fallback
rather than the definition.
*Recommendation:* decide after Phase A, from two numbers: how many divergences
the suite finds, and whether TS identity has real users (npm downloads can't
split this out, so it would be an ask). If TS identity is lightly used, a
cheaper end state is Phase A plus declaring TS identity a reduced, conformance-checked
subset, and skipping Rust.

**D2. If Phase B goes ahead, what does TS do?**
- (a) Delete the TS decision code. The batteries entry (`goldenmatch`) routes
  identity to `identity-wasm` by default (as score and cluster do); `goldenmatch/core`
  gets it through an opt-in subpath. Workers users need a build-time wasm
  module (workerd bans runtime compile). One source of truth in TS.
- (b) Keep the TS port as a conformance-tested fallback for the lean core and
  route batteries to WASM. Three implementations, all fixture-checked.
*Recommendation:* (a). It's what frame decision 3 ("TypeScript progressively
WASM-first") means, and (b) leaves two hand ports in play for good.

## 7. PR plan

| PR | Content |
|---|---|
| A1 | This doc. Fixture format, `emit_identity_conformance.py`, scenarios A.1–A.6 + A.13, the Python runner. Fix the stale manifesto status and `resolution_batch.py` docstring |
| A2 | The TS runner. Fix the #2197 divergence in `resolve.ts`. Ledger entry for the TS port. Declare `not_ported` scenarios |
| A3 | Scenarios A.7–A.12 + A.14 and the `identity-transitions.md` prose entries. Any divergences found are fixed or declared |
| Gate | **Gate:** D1 and D2 |
| B0 | Split `apply_batch` into `decide` / `commit` in Python, byte-identical |
| B1 | `identity-core` + native binding, passing the suite; Python routes to it by default |
| B2 | Measurement at 1M / 5M (needs a dispatch go-ahead) |
| B3 | `identity-wasm`, TS routing per D2, delete or demote the TS port |
| B4 | The manual operations (merge, split, claim, claim lifecycle, mediation, open conflicts) into `identity-core`, Python routed with its fallback |
| B5 | TS manual operations through `identity-wasm`, TS copies deleted |

## 8. Risks

- **B0 breaks something subtle in `apply_batch`.** Mitigated by doing it in Python
  first, behind the full existing suite plus Phase A, before any Rust exists.
- **The bulk fast path's payload-drop trap** (frame §9): routing clusters through a
  different path can silently drop payloads. B0 keeps the bulk path inside
  `commit` and unchanged; `test_postgres_bulk_payload_parity` stays the guard.
- **Normalization hides a real difference.** Relabeling entities could mask a
  wrong merge winner if two entities swap roles symmetrically. A.3 scenarios use
  unequal member counts and distinct ages so the winner is unambiguous.
- **Fixtures encode a Python bug as the spec.** When writing the prose entries, a
  behavior that looks wrong gets an issue and a decision, not a quiet fixture.
