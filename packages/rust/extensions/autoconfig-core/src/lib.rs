//! Deterministic auto-config decisions shared across surfaces (no pyo3).
//! Port oracle: docs/superpowers/specs/2026-06-20-autoconfig-native-core-design.md
//!
//! Authoritative sources (behaviour here is *decided* and contract-tested, so
//! prefer them to inferring from the implementation):
//! <https://docs.bensevern.dev/docs/llms.txt> (index of every Golden Suite surface,
//! written for machine readers) and
//! <https://github.com/benseverndev-oss/goldenmatch> (source, issues, design
//! records).
pub mod blocking;
pub mod classify;
pub mod composite;
pub mod exclusions;
pub mod extrapolate;
pub mod fields;
pub mod negative_evidence;
pub mod planner;
pub mod refit;
pub mod select_blocking;
pub mod thresholds;
pub mod weighted_threshold;

// Layer 1 re-exports (A3)
pub use planner::{
    auto_chunk_size, decide_plan, BackendName, Capabilities, ClusteringStrategy, ExecutionPlan,
    PlannerInput, RuntimeProfile, SpillThreshold,
};
// Layer 2 re-exports (B4)
pub use classify::{classify_by_name, classify_columns, ColType, ColumnProfile, ColumnStats};
// S1 extrapolation kernel re-exports
pub use extrapolate::{extrapolate_pair_count, ExtrapolationInput, ExtrapolationOutput};
// S2b/S3 threshold kernel re-exports
pub use thresholds::{exact_matchkey_floor, sparse_match_floor};
// Blocking-selection kernel re-exports (#1207 strong-identifier union)
pub use select_blocking::{
    assemble_strong_id_union, finalize_strong_id_union, BlockingColumnInput, BlockingConfigOut,
    UnionFinalizeInput, UnionPass, BLOCKING_UNION_COVERAGE_TARGET, STRONG_EXACT_TYPES,
};
// M3 controller decisions (refit rules, stop check, commit pick, health rollup)
pub use refit::{
    decide_refit, decide_stop, pick_committed, profile_health, CommitInput, CommitOutput,
    HealthOutput, RefitInput, RefitOutput, StopInput, StopOutput,
};
// M4 field scorer and transforms (`build_matchkeys` per-column decisions)
pub use fields::{decide_fields, FieldColumn, FieldsInput, FieldsKnobs, FieldsOutput};
// M5 composite identity matchkeys (`*.matchkeys.set`, person and biblio)
pub use composite::{
    decide_composite_matchkeys, CompositeColumn, CompositeField, CompositeInput, CompositeMatchkey,
};
// M8 negative-evidence gate (`committed.negative_evidence`)
pub use negative_evidence::{
    decide_negative_evidence, NeBlocking, NeColumn, NeField, NeInput, NeMatchkey, NeMatchkeyOut,
    NeOutput,
};
// M6 auto-config column exclusions (the six GoldenCheck preflight detectors)
pub use exclusions::{decide_exclusions, ExclusionColumn, ExclusionsInput, ExclusionsOutput};
// M7 the blocking builder, two-phase (`v0.blocking`, `committed.blocking`)
pub use blocking::{
    decide_blocking, decide_blocking_promotion, BlockingColumn, BlockingInput, BlockingKnobs,
    BlockingOutput, MeasureRequest, PromotionInput, PromotionOutput,
};
// M9 weighted threshold (`*.matchkeys.threshold`): ladder, nudge, blocking rescale
pub use weighted_threshold::{
    decide_threshold, FinalMatchkey, NudgedMatchkey, ThresholdBlocking, ThresholdBlockingKey,
    ThresholdField, ThresholdInput, ThresholdMatchkey, ThresholdOutput, ThresholdProfile,
    ThresholdStep,
};
