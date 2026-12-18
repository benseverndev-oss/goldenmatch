//! Thin PyO3 shims over goldenmatch-autoconfig-core (JSON in / JSON out).
//! The structured contract lives in the core crate; Python serializes the
//! input dict to JSON, this deserializes -> calls the core -> serializes back.
use goldenmatch_autoconfig_core::{
    assemble_strong_id_union, classify_columns, decide_plan, exact_matchkey_floor,
    extrapolate_pair_count, finalize_strong_id_union, sparse_match_floor, BlockingColumnInput,
    ColumnStats, ExtrapolationInput, PlannerInput, UnionFinalizeInput,
};
use goldenmatch_autoconfig_core::{
    decide_fields, decide_refit, decide_stop, pick_committed, profile_health,
    refit::ComplexityProfile, CommitInput, FieldsInput, RefitInput, StopInput,
};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

#[pyfunction]
pub fn autoconfig_decide_plan(input_json: &str) -> PyResult<String> {
    let input: PlannerInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad PlannerInput json: {e}")))?;
    let plan = decide_plan(&input);
    serde_json::to_string(&plan).map_err(|e| PyValueError::new_err(e.to_string()))
}

#[pyfunction]
pub fn autoconfig_classify_columns(cols_json: &str) -> PyResult<String> {
    let cols: Vec<ColumnStats> = serde_json::from_str(cols_json)
        .map_err(|e| PyValueError::new_err(format!("bad ColumnStats json: {e}")))?;
    let out = classify_columns(&cols);
    serde_json::to_string(&out).map_err(|e| PyValueError::new_err(e.to_string()))
}

#[pyfunction]
pub fn autoconfig_extrapolate_pair_count(input_json: &str) -> PyResult<String> {
    let input: ExtrapolationInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad ExtrapolationInput json: {e}")))?;
    let out = extrapolate_pair_count(&input);
    serde_json::to_string(&out).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// S2b: JSON `{"estimated_pairs": N}` -> JSON `{"floor": M}`.
#[pyfunction]
pub fn autoconfig_sparse_match_floor(input_json: &str) -> PyResult<String> {
    let v: serde_json::Value = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad sparse_match_floor json: {e}")))?;
    let estimated_pairs = v
        .get("estimated_pairs")
        .and_then(|x| x.as_u64())
        .ok_or_else(|| PyValueError::new_err("missing/invalid estimated_pairs"))?;
    let floor = sparse_match_floor(estimated_pairs);
    Ok(serde_json::json!({ "floor": floor }).to_string())
}

/// S3: JSON `{"col_type": "email"}` -> JSON `{"floor": 0.7}`.
#[pyfunction]
pub fn autoconfig_exact_matchkey_floor(input_json: &str) -> PyResult<String> {
    let v: serde_json::Value = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad exact_matchkey_floor json: {e}")))?;
    let col_type = v
        .get("col_type")
        .and_then(|x| x.as_str())
        .ok_or_else(|| PyValueError::new_err("missing/invalid col_type"))?;
    let floor = exact_matchkey_floor(col_type);
    Ok(serde_json::json!({ "floor": floor }).to_string())
}

/// Blocking selection, phase 1 (#1207 strong-identifier union): a JSON array of
/// `BlockingColumnInput` -> a JSON array of `UnionPass` (candidate passes) or `null`.
#[pyfunction]
pub fn autoconfig_assemble_strong_id_union(cols_json: &str) -> PyResult<String> {
    let cols: Vec<BlockingColumnInput> = serde_json::from_str(cols_json)
        .map_err(|e| PyValueError::new_err(format!("bad BlockingColumnInput json: {e}")))?;
    let out = assemble_strong_id_union(&cols);
    serde_json::to_string(&out).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// Blocking selection, phase 2 (#1207 strong-identifier union): a JSON
/// `UnionFinalizeInput` -> a JSON `BlockingConfigOut` (the emitted `multi_pass`
/// union) or `null`.
#[pyfunction]
pub fn autoconfig_finalize_strong_id_union(input_json: &str) -> PyResult<String> {
    let input: UnionFinalizeInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad UnionFinalizeInput json: {e}")))?;
    let out = finalize_strong_id_union(&input);
    serde_json::to_string(&out).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// M3: the controller's refit decision (`HeuristicRefitPolicy.propose` over
/// `DEFAULT_RULES`). JSON `RefitInput` -> JSON `RefitOutput`
/// (`satisfied` / `propose` / `need`).
#[pyfunction]
pub fn autoconfig_decide_refit(input_json: &str) -> PyResult<String> {
    let input: RefitInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad RefitInput json: {e}")))?;
    serde_json::to_string(&decide_refit(&input)).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// M3: the controller's per-iteration stop check. JSON `StopInput` -> JSON `StopOutput`.
#[pyfunction]
pub fn autoconfig_decide_stop(input_json: &str) -> PyResult<String> {
    let input: StopInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad StopInput json: {e}")))?;
    serde_json::to_string(&decide_stop(&input)).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// M3: `RunHistory.pick_committed`. JSON `CommitInput` -> JSON `{"index": i|null}`.
#[pyfunction]
pub fn autoconfig_pick_committed(input_json: &str) -> PyResult<String> {
    let input: CommitInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad CommitInput json: {e}")))?;
    serde_json::to_string(&pick_committed(&input)).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// M3: the `ComplexityProfile` health rollup. JSON profile -> JSON
/// `{"health": ..., "red_reasons": [...]}`.
#[pyfunction]
pub fn autoconfig_profile_health(profile_json: &str) -> PyResult<String> {
    let p: ComplexityProfile = serde_json::from_str(profile_json)
        .map_err(|e| PyValueError::new_err(format!("bad ComplexityProfile json: {e}")))?;
    serde_json::to_string(&profile_health(&p)).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// M4: the matchkey field decision (`build_matchkeys`' per-column loop). JSON
/// `FieldsInput` -> JSON `FieldsOutput` (`need` / `decided`).
#[pyfunction]
pub fn autoconfig_decide_fields(input_json: &str) -> PyResult<String> {
    let input: FieldsInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad FieldsInput json: {e}")))?;
    serde_json::to_string(&decide_fields(&input)).map_err(|e| PyValueError::new_err(e.to_string()))
}

// M5: composite identity matchkeys (`autoconfig-core/src/composite.rs`).
use goldenmatch_autoconfig_core::{decide_composite_matchkeys, CompositeInput};

/// M5: the composite exact matchkeys `build_matchkeys` ORs in (`exact_identity`,
/// `phonetic_identity`, `exact_identity_name`). JSON `CompositeInput` -> JSON
/// array of `{name, type, fields: [{field, transforms}]}`.
#[pyfunction]
pub fn autoconfig_decide_composite_matchkeys(input_json: &str) -> PyResult<String> {
    let input: CompositeInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad CompositeInput json: {e}")))?;
    serde_json::to_string(&decide_composite_matchkeys(&input))
        .map_err(|e| PyValueError::new_err(e.to_string()))
}

// M8: the negative-evidence gate (`autoconfig-core/src/negative_evidence.rs`).
use goldenmatch_autoconfig_core::{decide_negative_evidence, NeInput};

/// M8: `promote_negative_evidence`'s gate. JSON `NeInput` -> JSON `NeOutput`
/// (`need` the host measures and answers, or `decided`).
#[pyfunction]
pub fn autoconfig_decide_negative_evidence(input_json: &str) -> PyResult<String> {
    let input: NeInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad NeInput json: {e}")))?;
    serde_json::to_string(&decide_negative_evidence(&input))
        .map_err(|e| PyValueError::new_err(e.to_string()))
}

/// M6: the auto-config column-exclusion decision (the six GoldenCheck
/// preflight detectors). JSON `ExclusionsInput` -> JSON `ExclusionsOutput`
/// (`need` / `decided`).
#[pyfunction]
pub fn autoconfig_decide_exclusions(input_json: &str) -> PyResult<String> {
    let input: goldenmatch_autoconfig_core::ExclusionsInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad ExclusionsInput json: {e}")))?;
    serde_json::to_string(&goldenmatch_autoconfig_core::decide_exclusions(&input))
        .map_err(|e| PyValueError::new_err(e.to_string()))
}

/// M7: the blocking builder, two-phase. JSON `BlockingInput` -> JSON
/// `BlockingOutput` (`need` the candidate measurements / `decided`).
#[pyfunction]
pub fn autoconfig_decide_blocking(input_json: &str) -> PyResult<String> {
    let input: goldenmatch_autoconfig_core::BlockingInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad BlockingInput json: {e}")))?;
    serde_json::to_string(&goldenmatch_autoconfig_core::decide_blocking(&input))
        .map_err(|e| PyValueError::new_err(e.to_string()))
}

/// M7: the adaptive and learned-blocking promotions after the builder.
/// JSON `PromotionInput` -> JSON `PromotionOutput`.
#[pyfunction]
pub fn autoconfig_decide_blocking_promotion(input_json: &str) -> PyResult<String> {
    let input: goldenmatch_autoconfig_core::PromotionInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad PromotionInput json: {e}")))?;
    serde_json::to_string(&goldenmatch_autoconfig_core::decide_blocking_promotion(
        &input,
    ))
    .map_err(|e| PyValueError::new_err(e.to_string()))
}
// M9: the weighted threshold (`autoconfig-core/src/weighted_threshold.rs`).
use goldenmatch_autoconfig_core::{decide_threshold, ThresholdInput};

/// M9: the weighted-matchkey threshold, one step per call (`ladder`, `nudge`,
/// `finalize`). JSON `ThresholdInput` (tagged by `step`) -> JSON `ThresholdOutput`.
#[pyfunction]
pub fn autoconfig_decide_threshold(input_json: &str) -> PyResult<String> {
    let input: ThresholdInput = serde_json::from_str(input_json)
        .map_err(|e| PyValueError::new_err(format!("bad ThresholdInput json: {e}")))?;
    serde_json::to_string(&decide_threshold(&input))
        .map_err(|e| PyValueError::new_err(e.to_string()))
}
