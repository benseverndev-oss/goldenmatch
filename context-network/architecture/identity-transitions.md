# Identity transitions: the rules

What the identity control plane does to its state, written as rules. Each rule names
the conformance scenarios that check it. The scenarios live in
`packages/typescript/goldenmatch/tests/parity/fixtures/identity/conformance/`; the
Python emitter `packages/python/goldenmatch/scripts/emit_identity_conformance.py`
writes them, and every implementation and store backend has to reproduce them.
Python is the reference today. Phase B of
`docs/superpowers/specs/2026-12-15-identity-transition-core-design.md` moves the
decisions into one Rust core that has to pass the same scenarios.

Where this page and a scenario disagree, the scenario is what CI checks. Fix the one
that's wrong.

The create / absorb / merge decision (A.1 to A.3) is owned by the Rust crate
`packages/rust/extensions/identity-core`. Python calls it through the native
module, one call per chunk of clusters, and falls back to `decide_action` in
`goldenmatch/identity/transitions.py` when the wheel lacks it; the two must decide
the same way (`tests/identity/test_transitions.py` checks them against each other).
TypeScript calls the same core through `identity-wasm` and has no copy of the rule
(`goldenmatch/core` callers enable it from `goldenmatch/core/identity-wasm`).
The evidence that follows a decision (A.4, A.5) and `carried_conflicts` are still
Python only. `apply_batch` does every read and write around them.

## Resolution (`resolve_clusters`)

A run hands the control plane a partition of records into clusters. Clusters are
processed in ascending cluster id order.

**Create (A.1).** A cluster none of whose records belongs to an entity becomes one
new active entity holding all of them, with one `created` event. With
`emit_singletons` off, a one-record cluster creates nothing.
*Scenarios:* `create_with_singletons`, `create_without_singletons`.

**Absorb (A.2).** A cluster whose known records all belong to one entity adds its
new records to that entity, one `absorbed_record` event per new record.
*Scenario:* `absorb_new_record`.

**Merge (A.3).** A cluster whose records span several entities merges them. The
winner is the entity holding the most of the cluster's records (a record listed
twice counts once); on a tie, the oldest; on a tie in age too, the entity met first
in the cluster. An entity the store has no node for counts as younger than every
real one. Losers are retired with status `merged_into` and `merged_into` set to the
winner, and their records move to it. The winner logs `merged_with` with the
losers' ids; each loser logs `merged_with` with the winner's.
*Scenarios:* `merge_most_members_wins`, `merge_tie_oldest_wins`.

**Evidence only for what changed (A.4, #2197).** A run writes `same_as` edges only
if it created, merged or absorbed at least one record, and then only for scored
pairs that touch a record it changed. A cluster seen again unchanged under a new run
name writes nothing. Replaying the same run name is a no-op. A merge re-emits every
pair in the merged cluster under the merge run.
*Scenarios:* `reobserve_new_run_writes_nothing`, `replay_same_run_is_noop`.

**Weak-cluster conflict (A.5).** When a changed cluster's confidence is below
`weak_confidence_threshold` and it has a bottleneck pair, that pair gets a
`conflicts_with` edge scored with the pair's score, with negative evidence
`{reason: weak_cluster_bottleneck, cluster_confidence, threshold}`. A threshold of 0
turns this off.
*Scenarios:* `weak_cluster_flags_bottleneck`, `weak_threshold_zero_disables`.

**Conflicts survive a merge (A.6).** A merge copies each loser's `conflicts_with`
edges onto the winner, with negative evidence
`{reason: carried_forward_from_merge, from_entity, original_run}`, so a steward
re-checks them. Losers are taken in rank order, so when two losers carry the same
pair, the higher-ranked loser is the `from_entity` that's kept.
*Scenario:* `merge_carries_prior_conflict`.

**Deterministic merge keys (A.7).** After resolution, entities that share a
non-null value of a configured key (for example an NPI) collapse into one. The
survivor is the oldest entity; ties go to the entity holding the smallest record id.
A value held by more than `max_group` entities is treated as a placeholder and
skipped.
*Scenario:* `deterministic_merge_shared_key`.

**Golden record (A.8).** Each field of an entity's golden record takes the most
complete value among its records, unless `field_strategies` names a survivorship
strategy for that field. A field that is null in every record is left out.
*Scenarios:* `golden_most_complete_default`, `golden_field_strategy`.

**Record ids (A.13).** With a primary-key column, a record's id is
`<source>:<pk>`. Without one, it is `<source>:h1:<first 12 hex of the canonical
record fingerprint>`, so the same content resolves to the same record on a later
run.
*Scenarios:* `record_id_from_source_and_pk`, `record_id_from_content_without_pk`.

**Provenance.** Every event and edge a pipeline run writes carries actor
`pipeline`. Events carry the cluster's confidence as trust; `same_as` edges carry
the pair's score.

## Steward operations

The checks and choices in this section (which entity may be merged into which,
which records a split moves, whether a claim moves anything, which conflicts are
still open) are owned by `identity-core`'s `ops` module, reached through one JSON
entry point (`identity_manual_op`). `goldenmatch/identity/manual_ops.py` is the
Python fallback and `tests/identity/test_manual_ops.py` checks the two against
each other. TypeScript asks the same entry point through `identity-wasm` and has
no copy of these checks. The host reads the store, asks the core, and makes the
writes; it also turns the core's error code into its message.

**Manual merge and split (A.9).** A manual merge moves the absorbed entity's
records to the kept one, retires the absorbed entity, and logs `manual_merge` on
both; the kept entity must be active and both must exist. A manual split moves
the named records that the entity holds to a new entity (a record listed twice
moves once, others are skipped) and logs `manual_split` on both.
*Scenarios:* `manual_merge`, `manual_split`.

**Claims (A.10).** Claiming a record for an entity moves it there and logs `claimed`
on both entities. Claiming a record the entity already holds changes nothing. A
claim's authority can be promoted, amended and revoked; each step is a new event
chained to the one it changes through `previous_claim_id`, and nothing is deleted.
*Scenarios:* `claim_moves_record_and_is_idempotent`, `claim_lifecycle`.

**Mediation (A.11).** A flagged pair is resolved `same` (keep the entity),
`distinct` (split the second record into its own entity) or `defer` (log only).
Each verdict is a `mediation_verdict` edge plus a `conflict_mediated` event, under a
run name unique to that call, so mediating the same pair again appends a verdict
and the latest one wins. The original `conflicts_with` edge stays. The open list
has one item per record pair (its newest conflict edge); `same` and `distinct`
close a pair, `defer` keeps it open and marked. A latest verdict whose resolution
is empty or unrecognized counts as no verdict everywhere, in the open list, the
summary and `pair_verdict` alike (before B4 the summary counted it as neither open
nor resolved).
*Scenarios:* `mediate_distinct_splits`, `mediate_same_then_defer_appends`.

**Audit (A.12).** A seal records a chained hash over every event so far; a later
seal chains onto the previous one. Verification recomputes every event's content
hash and replays every seal.
*Scenario:* `audit_seal_then_verify`. That a tampered event fails verification is
checked by `packages/python/goldenmatch/tests/identity/test_audit_chain.py`, not by a scenario: tampering means
writing to a store behind its back, which no implementation-neutral op can do.

**Stabilization (A.14).** Two active entities linked by cross-entity evidence
(`same_as` or `possible_same_as`) in at least `min_runs` distinct runs consolidate
into one, chosen by `winner_strategy` (default: most records). A dry run reports and
changes nothing.
*Scenario:* `stabilize_consolidates_persistent_overlap`.

## Known gaps

The scenarios record these behaviors as they are, so a change to any of them shows
up as a fixture change in review. Phase B decides each one.

- **Golden records go stale after manual operations.** A manual merge, manual split,
  claim or deterministic merge moves records but does not recompute golden records.
  After a split, the original entity's golden record can still hold values from the
  record that left, and the new entity has none.
- **Deterministic merges write no audit events.** Every other merge logs
  `merged_with` or `manual_merge`; a deterministic merge only updates the rows.
- **A claim can leave an empty, active entity.** Claiming an entity's last record
  away leaves it active with no records, where a merge would retire it.
- **"Oldest" reads a wall clock.** Merge ties and the deterministic-merge survivor
  rank entities by `created_at`. Entities created close together can tie on a coarse
  clock (JavaScript dates are millisecond-precision), and the result then depends on
  the next tie-break. The Rust core should rank by a creation sequence, not a clock.
- **Snowflake ranks the deterministic-merge survivor by entity id.** The SQLite and
  Postgres backends use the rule above. The Snowflake backend keeps its own copy of
  the merge and still picks the smallest entity id, which is random for entities
  created in the same millisecond.
