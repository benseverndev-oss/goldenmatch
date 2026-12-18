//! The auto-config blocking builder (`decide_blocking`) and its promotions
//! (`decide_blocking_promotion`).
//!
//! Migration M7 of `docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md`
//! (section 4, "Blocking builder"). Port oracle: `goldenmatch/core/autoconfig.py`
//! `_build_blocking_pure` (the body `build_blocking` ran before M7) and its
//! helpers (`_build_compound_blocking`, `_scale_safe_bounded_compound`,
//! `_typed_projected_block`, `_text_corpus_blocking`, the `blocking_candidates`
//! gates), plus the adaptive and learned-blocking promotions that
//! `_legacy_auto_configure_v0` applies after it.
//!
//! Two phases, like the strong-ID union (`select_blocking.rs`), which this
//! reuses. The host measures, the core decides (section 3, rule 2):
//!
//! 1. The first call carries the column profiles, `n_rows_full`, the
//!    native-scoring flag and the resolved knobs, and no measurements. The core
//!    returns `need`: the candidate keys it wants measured on the sample (null
//!    rates first, then each candidate's max group size and distinct groups).
//! 2. Later calls carry the answers. The decision is a chain (the compound
//!    search groups on the column that won the cardinality sort), so the core
//!    may ask again; each `need` lists every measurement the next step reads,
//!    batched across independent candidates, and never one Python's builder did
//!    not take. The last call returns `decided`: the `BlockingConfig` fields the
//!    builder sets, its log lines, and whether the host's LLM suggestion won.
//!
//! The LLM key suggestion and the text-embedder probe stay host-side (they call
//! out of process) and cross as answers to a `need`, like any measurement.
use std::collections::HashMap;

use indexmap::IndexMap;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};

use crate::classify::{classify_by_name, ColType};
use crate::refit::pyfmt::{fixed, str_list_repr, str_repr};
use crate::select_blocking::{
    assemble_strong_id_union, finalize_strong_id_union, BlockingColumnInput, UnionFinalizeInput,
};

// ---------------------------------------------------------------------------
// Wire types
// ---------------------------------------------------------------------------

/// One column profile (`autoconfig.ColumnProfile`), in profile order.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct BlockingColumn {
    pub name: String,
    /// The profile's `col_type` string, passed through as is.
    pub col_type: String,
    pub cardinality_ratio: f64,
    /// The exact full-frame ratio when the host computed it (`_is_perfect_surrogate`).
    pub full_cardinality_ratio: Option<f64>,
    pub avg_len: f64,
}

/// Resolved `GOLDENMATCH_*` knobs (section 3, rule 3). Defaults are the
/// unset-environment values.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct BlockingKnobs {
    /// `GOLDENMATCH_BLOCKING_MAX_RATIO`.
    pub blocking_max_ratio: f64,
    /// `GOLDENMATCH_BLOCKING_MIN_RATIO`.
    pub blocking_min_ratio: f64,
    /// `GOLDENMATCH_BLOCKING_PAIRS_PER_ROW`.
    pub pairs_per_row_budget: i64,
    /// `GOLDENMATCH_BLOCKING_CARDINALITY_SCALER=observed`.
    pub cardinality_scaler_observed: bool,
    /// `GOLDENMATCH_BLOCKING_COST_AWARE` (#2021).
    pub cost_aware: bool,
}

impl Default for BlockingKnobs {
    fn default() -> Self {
        Self {
            blocking_max_ratio: 0.5,
            blocking_min_ratio: 0.001,
            pairs_per_row_budget: 50,
            cardinality_scaler_observed: false,
            cost_aware: false,
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct BlockingInput {
    pub columns: Vec<BlockingColumn>,
    /// Rows in the frame the builder measures on (`df.height`).
    pub sample_n: i64,
    /// Full-population rows; `None` means the frame is the population.
    pub n_rows_full: Option<i64>,
    /// `native_enabled("block_scoring")`: lifts the max-safe-block ceiling.
    pub native_scoring: bool,
    /// An LLM provider was given (`llm_provider`): the compound step asks the
    /// host for a suggestion first.
    pub llm: bool,
    pub knobs: BlockingKnobs,
    /// Host answers, keyed by the request `key`.
    pub measured: IndexMap<String, Value>,
}

/// One measurement the core asks for. `key` is what the host files the answer
/// under in `measured`; the value shape depends on `kind`:
///
/// - `null_rate` (one field): `null_count / height`, 0.0 on an empty frame.
/// - `overlap` (one field): `_check_source_overlap` (1.0 with one source).
/// - `n_unique` (one field): distinct values, null counted as a value.
/// - `group` (fields): `{"max": int|null, "distinct": int}` from one null-inclusive
///   group-by (`max` null on an empty frame), or `null` if the group-by failed.
/// - `valid_group` (one field): `{"rows", "max", "distinct"}` over the rows whose
///   key is valid (not null, not a sentinel), as the static blocker keeps them.
/// - `nonnull_ratio` (one field): distinct / non-null over the non-null values,
///   1.0 when there are none.
/// - `coverage` (`passes`): fraction of rows non-null on every field of at least
///   one pass.
/// - `joint` (two fields): `len(set(zip(c1, c2)))`, or `null` on failure.
/// - `bibliographic`: `core.domain.detect_domain(names) == "bibliographic"`
///   (bool; domain detection moves to the core with M10).
/// - `embedder`: a semantic embedder is reachable (bool).
/// - `llm`: the host's validated LLM suggestion was accepted (bool); the host
///   keeps the config it built.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct MeasureRequest {
    pub key: String,
    pub kind: String,
    #[serde(default)]
    pub fields: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub passes: Vec<Vec<String>>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct BlockingLog {
    pub level: String,
    pub msg: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum BlockingOutput {
    /// Measure these, then call again.
    Need { measure: Vec<MeasureRequest> },
    /// `config`: the `BlockingConfig` keyword arguments the builder passes
    /// (fields it leaves at their defaults are absent). `from_llm`: use the
    /// host's LLM-suggested config instead (`config` is null).
    Decided {
        config: Value,
        from_llm: bool,
        logs: Vec<BlockingLog>,
    },
}

// ---------------------------------------------------------------------------
// Constants (`autoconfig.py`)
// ---------------------------------------------------------------------------

/// `max_null_rate` / `NULL_RATE_CEILING` in `build_blocking`.
const MAX_NULL_RATE: f64 = 0.20;
/// `_build_compound_blocking`: the relaxed null ceiling for a component.
const COMPONENT_NULL_CEILING: f64 = 0.6;
const EXACT_TYPES: [&str; 6] = [
    "email",
    "phone",
    "zip",
    "identifier",
    "year",
    "exact_derived",
];
const HIGH_CARD_TYPES: [&str; 5] = ["identifier", "zip", "email", "phone", "exact_derived"];
/// `_SHORT_FREE_TEXT_MAX_LEN`.
const SHORT_FREE_TEXT_MAX_LEN: f64 = 120.0;
/// `DEFAULT_COMPOSITE_TARGET_AVG_BLOCK_SIZE`.
const COMPOSITE_TARGET_AVG_BLOCK: i64 = 20;

/// `_BLOCKING_DOMAIN_CAP`: bounded-domain col_types and their domain size.
fn domain_cap(col_type: &str) -> Option<i64> {
    match col_type {
        "zip" => Some(100_000),
        "year" => Some(300),
        "month" => Some(12),
        "boolean" => Some(2),
        _ => None,
    }
}

/// `_compute_max_safe_block`.
pub fn compute_max_safe_block(height: i64, native_scoring: bool) -> i64 {
    let ceiling = if native_scoring { 50_000 } else { 10_000 };
    1000.max(ceiling.min(height.div_euclid(40)))
}

/// `scale_cardinality_ratio_to_full_population` (#410 Chao1-style projection).
fn scale_ratio(sample_distinct: i64, sample_n: i64, full_n: i64, observed: bool) -> f64 {
    if sample_n <= 0 || full_n <= 0 {
        return 0.0;
    }
    if observed || sample_n >= full_n {
        return (sample_distinct as f64 / sample_n as f64).min(1.0);
    }
    let scaled = sample_distinct as f64 * (full_n as f64 / sample_n as f64).sqrt();
    (scaled / full_n as f64).min(1.0)
}

/// `project_max_block_size` (Python `round` is ties-to-even).
fn project_max_block(sample_max: i64, sample_n: i64, full_n: i64) -> i64 {
    if sample_n <= 0 || sample_max <= 0 {
        return sample_max.max(0);
    }
    if full_n <= sample_n {
        return sample_max;
    }
    let projected =
        (sample_max as f64 * (full_n as f64 / sample_n as f64)).round_ties_even() as i64;
    projected.min(full_n)
}

/// `_project_pairs_per_row`.
fn pairs_per_row(proj_block: i64) -> i64 {
    0.max((proj_block - 1).div_euclid(2))
}

/// `_is_perfect_surrogate`.
fn is_perfect_surrogate(c: &BlockingColumn) -> bool {
    match c.full_cardinality_ratio {
        Some(r) => r >= 1.0,
        None => c.cardinality_ratio >= 1.0,
    }
}

fn by_name_is(name: &str, t: ColType) -> bool {
    classify_by_name(name) == Some(t)
}

fn key_of(kind: &str, fields: &[String]) -> String {
    format!("{kind}:{}", fields.join("\u{1f}"))
}

fn s(v: &str) -> String {
    v.to_string()
}

fn sv(v: &[&str]) -> Vec<String> {
    v.iter().map(|x| x.to_string()).collect()
}

/// `BlockingKeyConfig(fields=..., transforms=...)`.
#[derive(Debug, Clone, PartialEq)]
struct Key {
    fields: Vec<String>,
    transforms: Vec<String>,
}

impl Key {
    fn new(fields: Vec<String>, transforms: &[&str]) -> Self {
        Self {
            fields,
            transforms: sv(transforms),
        }
    }
    fn to_json(&self) -> Value {
        json!({"fields": self.fields, "transforms": self.transforms})
    }
    /// `(fields, transforms)` as Python's `%s` renders the tuple.
    fn repr(&self) -> String {
        format!(
            "({}, {})",
            str_list_repr(&self.fields),
            str_list_repr(&self.transforms)
        )
    }
}

fn keys_json(keys: &[Key]) -> Value {
    Value::Array(keys.iter().map(Key::to_json).collect())
}

/// Insertion-ordered object (`serde_json` here has `preserve_order` off, so the
/// key order is irrelevant on the wire; hosts read by name).
fn obj(pairs: Vec<(&str, Value)>) -> Value {
    let mut m = Map::new();
    for (k, v) in pairs {
        m.insert(k.to_string(), v);
    }
    Value::Object(m)
}

fn multi_pass(primary: &Key, passes: &[Key], max_safe_block: i64) -> Value {
    obj(vec![
        ("keys", keys_json(std::slice::from_ref(primary))),
        ("strategy", json!("multi_pass")),
        ("passes", keys_json(passes)),
        ("max_block_size", json!(max_safe_block)),
        ("skip_oversized", json!(true)),
    ])
}

/// `_degenerate_blocking_config`.
fn degenerate(max_safe_block: i64) -> Value {
    obj(vec![
        ("keys", json!([])),
        ("auto_suggest", json!(true)),
        ("max_block_size", json!(max_safe_block)),
        ("skip_oversized", json!(true)),
    ])
}

// ---------------------------------------------------------------------------
// The measurement ledger
// ---------------------------------------------------------------------------

#[derive(Clone, Copy)]
struct Group {
    /// `None` when the group-by failed.
    ok: Option<(Option<i64>, i64)>,
}

/// Reads the host's answers; a missing one is queued as a request and reads as
/// `None`, so a stage can evaluate every independent candidate it can before
/// the core returns `need`.
struct Ledger<'a> {
    measured: &'a IndexMap<String, Value>,
    pending: Vec<MeasureRequest>,
}

impl<'a> Ledger<'a> {
    fn ask(&mut self, key: String, kind: &str, fields: Vec<String>, passes: Vec<Vec<String>>) {
        if !self.pending.iter().any(|r| r.key == key) {
            self.pending.push(MeasureRequest {
                key,
                kind: kind.to_string(),
                fields,
                passes,
            });
        }
    }

    fn raw(&mut self, kind: &str, fields: &[String]) -> Option<&'a Value> {
        let key = key_of(kind, fields);
        match self.measured.get(&key) {
            Some(v) => Some(v),
            None => {
                self.ask(key, kind, fields.to_vec(), Vec::new());
                None
            }
        }
    }

    fn f64_of(&mut self, kind: &str, col: &str) -> Option<f64> {
        self.raw(kind, &[s(col)]).map(|v| v.as_f64().unwrap_or(0.0))
    }

    fn null_rate(&mut self, col: &str) -> Option<f64> {
        self.f64_of("null_rate", col)
    }

    fn overlap(&mut self, col: &str) -> Option<f64> {
        self.f64_of("overlap", col)
    }

    fn nonnull_ratio(&mut self, col: &str) -> Option<f64> {
        self.f64_of("nonnull_ratio", col)
    }

    fn n_unique(&mut self, col: &str) -> Option<i64> {
        self.raw("n_unique", &[s(col)])
            .map(|v| v.as_i64().unwrap_or(0))
    }

    fn group(&mut self, fields: &[String]) -> Option<Group> {
        self.raw("group", fields).map(|v| {
            if v.is_null() {
                Group { ok: None }
            } else {
                let max = v.get("max").and_then(Value::as_i64);
                let distinct = v.get("distinct").and_then(Value::as_i64).unwrap_or(0);
                Group {
                    ok: Some((max, distinct)),
                }
            }
        })
    }

    /// `(rows, max or 0, distinct)` over the valid-key rows.
    fn valid_group(&mut self, field: &str) -> Option<(i64, i64, i64)> {
        self.raw("valid_group", &[s(field)]).map(|v| {
            (
                v.get("rows").and_then(Value::as_i64).unwrap_or(0),
                v.get("max").and_then(Value::as_i64).unwrap_or(0),
                v.get("distinct").and_then(Value::as_i64).unwrap_or(0),
            )
        })
    }

    fn joint(&mut self, a: &str, b: &str) -> Option<Option<i64>> {
        self.raw("joint", &[s(a), s(b)]).map(Value::as_i64)
    }

    fn coverage(&mut self, passes: &[Vec<String>]) -> Option<f64> {
        let key = format!(
            "coverage:{}",
            passes
                .iter()
                .map(|p| p.join("\u{1f}"))
                .collect::<Vec<_>>()
                .join("\u{1e}")
        );
        match self.measured.get(&key) {
            Some(v) => Some(v.as_f64().unwrap_or(0.0)),
            None => {
                self.ask(key, "coverage", Vec::new(), passes.to_vec());
                None
            }
        }
    }

    fn flag(&mut self, kind: &str) -> Option<bool> {
        match self.measured.get(kind) {
            Some(v) => Some(v.as_bool().unwrap_or(false)),
            None => {
                self.ask(kind.to_string(), kind, Vec::new(), Vec::new());
                None
            }
        }
    }

    fn blocked(&self) -> bool {
        !self.pending.is_empty()
    }
}

/// Early-return `need` when the stage queued requests.
macro_rules! settle {
    ($b:expr) => {
        if $b.led.blocked() {
            return Err(());
        }
    };
}

/// Unwrap a measurement inside a sequential step, returning `need` when absent.
macro_rules! m {
    ($b:expr, $e:expr) => {
        match $e {
            Some(v) => v,
            None => return Err(()),
        }
    };
}

// ---------------------------------------------------------------------------
// The builder
// ---------------------------------------------------------------------------

struct Builder<'a> {
    inp: &'a BlockingInput,
    led: Ledger<'a>,
    logs: Vec<BlockingLog>,
    col_types: HashMap<&'a str, &'a str>,
    eff_full: i64,
    /// `sample_n = max(df.height, 1)`.
    sample_n: i64,
    max_safe_block: i64,
}

type Step<T> = Result<T, ()>;

enum Done {
    Config(Value),
    Llm,
}

impl<'a> Builder<'a> {
    fn info(&mut self, msg: String) {
        self.logs.push(BlockingLog {
            level: s("info"),
            msg,
        });
    }

    fn warn(&mut self, msg: String) {
        self.logs.push(BlockingLog {
            level: s("warning"),
            msg,
        });
    }

    fn ctype(&self, f: &str) -> &'a str {
        self.col_types.get(f).copied().unwrap_or("")
    }

    /// `_projected_ratio` (#408/#410/#876).
    fn projected_ratio(&self, c: &BlockingColumn) -> f64 {
        if self.eff_full <= self.sample_n || domain_cap(&c.col_type).is_none() {
            return c.cardinality_ratio;
        }
        let sample_distinct = ((c.cardinality_ratio * self.sample_n as f64) as i64).max(1);
        scale_ratio(
            sample_distinct,
            self.sample_n,
            self.eff_full,
            self.inp.knobs.cardinality_scaler_observed,
        )
    }

    /// `_typed_projected_block`.
    fn typed_projected(&self, fields: &[String], sb: i64, sd: i64) -> i64 {
        let mut domain: i128 = 1;
        let mut all_bounded = true;
        for f in fields {
            match domain_cap(self.ctype(f)) {
                Some(cap) => domain = domain.saturating_mul(cap as i128),
                None => {
                    all_bounded = false;
                    break;
                }
            }
        }
        if all_bounded && domain > 0 {
            let full = self.eff_full as i128;
            let ceil = -((-full).div_euclid(domain));
            return sb.max(ceil as i64);
        }
        let joint_ratio = if self.sample_n > 0 {
            sd as f64 / self.sample_n as f64
        } else {
            1.0
        };
        if joint_ratio >= self.inp.knobs.blocking_max_ratio {
            return sb;
        }
        project_max_block(sb, self.sample_n, self.eff_full)
    }

    /// `_sample_block_and_distinct`: a failed group-by reads as maximally
    /// oversized and concentrated.
    fn sample_block(&mut self, fields: &[String]) -> Option<(i64, i64)> {
        let g = self.led.group(fields)?;
        Some(match g.ok {
            Some((max, distinct)) => (max.unwrap_or(0), distinct),
            None => (self.eff_full, 1),
        })
    }

    fn projected_block(&mut self, fields: &[String]) -> Option<i64> {
        let (sb, sd) = self.sample_block(fields)?;
        Some(self.typed_projected(fields, sb, sd))
    }

    fn pairs_gate(&self, pb: i64, sb: i64) -> bool {
        if pb > self.max_safe_block {
            return false;
        }
        if pb > sb {
            return pairs_per_row(pb) <= self.inp.knobs.pairs_per_row_budget;
        }
        true
    }

    /// `_is_scale_safe`.
    fn scale_safe(&mut self, fields: &[String]) -> Option<bool> {
        let (sb, sd) = self.sample_block(fields)?;
        let pb = self.typed_projected(fields, sb, sd);
        Some(self.pairs_gate(pb, sb))
    }

    /// `_id_pass_scale_safe_nonnull` (#1207).
    fn id_pass_safe(&mut self, field: &str) -> Option<bool> {
        let (rows, sb, sd) = self.led.valid_group(field)?;
        if rows == 0 {
            return Some(false);
        }
        let pb = self.typed_projected(&[s(field)], sb, sd);
        Some(self.pairs_gate(pb, sb))
    }

    /// `_gate_passes` (#715). `None` primary when nothing is bounded.
    fn gate_passes(&mut self, primary: &Key, passes: &[Key]) -> Step<(Option<Key>, Vec<Key>)> {
        let mut verdicts = Vec::with_capacity(passes.len());
        for p in passes {
            verdicts.push(self.scale_safe(&p.fields));
        }
        let primary_ok = self.scale_safe(&primary.fields);
        settle!(self);
        let primary_ok = primary_ok.unwrap_or(false);
        let mut bounded = Vec::new();
        let mut dropped = Vec::new();
        for (p, v) in passes.iter().zip(verdicts) {
            if v.unwrap_or(false) {
                bounded.push(p.clone());
            } else {
                dropped.push(p.clone());
            }
        }
        if !dropped.is_empty() {
            let reprs: Vec<String> = dropped.iter().map(Key::repr).collect();
            self.info(format!(
                "Dropping {} oversized blocking pass(es) by projected full-N block size (> {}, full_n={}): [{}]. See #715.",
                dropped.len(),
                self.max_safe_block,
                self.eff_full,
                reprs.join(", ")
            ));
        }
        if primary_ok {
            return Ok((Some(primary.clone()), bounded));
        }
        if let Some(first) = bounded.first().cloned() {
            self.info(format!(
                "Primary blocking key {} projects oversized (> {}); promoting first bounded pass {} to primary. See #715.",
                str_list_repr(&primary.fields),
                self.max_safe_block,
                str_list_repr(&first.fields)
            ));
            return Ok((Some(first), bounded));
        }
        self.warn(format!(
            "All name-fallback blocking keys/passes project oversized at full_n={} (> {} max_safe_block); emitting empty (degenerate) blocking config so the controller refuses. See #715.",
            self.eff_full, self.max_safe_block
        ));
        Ok((None, Vec::new()))
    }

    /// `_scale_safe_bounded_compound`: AND bounded keys, largest domain first.
    fn bounded_compound(&mut self, candidates: &[&'a BlockingColumn]) -> Step<Option<Key>> {
        let mut bounded: Vec<&BlockingColumn> = candidates
            .iter()
            .copied()
            .filter(|c| domain_cap(&c.col_type).is_some())
            .collect();
        if bounded.len() < 2 {
            return Ok(None);
        }
        bounded.sort_by_key(|c| std::cmp::Reverse(domain_cap(&c.col_type)));
        let mut fields: Vec<String> = Vec::new();
        for c in bounded {
            fields.push(c.name.clone());
            if fields.len() >= 2 && m!(self, self.scale_safe(&fields)) {
                return Ok(Some(Key::new(fields, &["lowercase", "strip"])));
            }
        }
        Ok(None)
    }

    fn exact_transforms(c: &BlockingColumn) -> &'static [&'static str] {
        if c.col_type == "email" || c.col_type == "exact_derived" {
            &["lowercase", "strip"]
        } else {
            &["strip"]
        }
    }

    /// The exact-key branch. `Some` when it returns a config.
    fn exact_branch(
        &mut self,
        exact_cols: &[&'a BlockingColumn],
        name_cols_nonempty: bool,
    ) -> Step<Option<Value>> {
        // Sort by n_unique, descending and stable (`sorted(..., reverse=True)`).
        let mut nu: Vec<Option<i64>> = Vec::new();
        for c in exact_cols {
            nu.push(self.led.n_unique(&c.name));
        }
        settle!(self);
        let mut sorted: Vec<(&BlockingColumn, i64)> = exact_cols
            .iter()
            .copied()
            .zip(nu.into_iter().map(|v| v.unwrap_or(0)))
            .collect();
        sorted.sort_by_key(|x| std::cmp::Reverse(x.1));
        let sorted: Vec<(&BlockingColumn, i64)> = sorted
            .into_iter()
            .filter(|(c, _)| !is_perfect_surrogate(c))
            .collect();
        let candidates: Vec<(&BlockingColumn, i64)> = sorted.into_iter().take(5).collect();
        let cand_cols: Vec<&BlockingColumn> = candidates.iter().map(|(c, _)| *c).collect();

        let mut verdicts = Vec::new();
        for (c, _) in &candidates {
            verdicts.push(self.scale_safe(std::slice::from_ref(&c.name)));
        }
        settle!(self);
        let mut safe_exact: Vec<(&BlockingColumn, i64)> = candidates
            .iter()
            .zip(verdicts)
            .filter(|(_, v)| v.unwrap_or(false))
            .map(|(c, _)| *c)
            .collect();

        if self.inp.knobs.cost_aware
            && !safe_exact.is_empty()
            && !m!(self, self.led.flag("bibliographic"))
        {
            let non_growing: Vec<(&BlockingColumn, i64)> = safe_exact
                .iter()
                .copied()
                .filter(|(c, _)| c.col_type != "year" && c.col_type != "date")
                .collect();
            if !non_growing.is_empty() {
                safe_exact = non_growing;
            } else if name_cols_nonempty || self.bounded_compound(&cand_cols)?.is_some() {
                safe_exact = Vec::new();
            }
        }

        if !safe_exact.is_empty() {
            // `max(..., key=n_unique)`: the first maximal.
            let mut best = safe_exact[0];
            for e in &safe_exact[1..] {
                if e.1 > best.1 {
                    best = *e;
                }
            }
            let best = best.0;
            let transforms = Self::exact_transforms(best);
            if m!(self, self.led.flag("bibliographic")) {
                let years: Vec<&BlockingColumn> = safe_exact
                    .iter()
                    .map(|(c, _)| *c)
                    .filter(|c| {
                        c.name != best.name && (c.col_type == "year" || c.col_type == "date")
                    })
                    .collect();
                if !years.is_empty() {
                    let mut blocks = Vec::new();
                    for y in &years {
                        blocks.push(self.sample_block(&[best.name.clone(), y.name.clone()]));
                    }
                    let best_single = self.sample_block(std::slice::from_ref(&best.name));
                    settle!(self);
                    // `min(..., key=...)`: the first minimal.
                    let mut ri = 0usize;
                    for (i, b) in blocks.iter().enumerate() {
                        if b.unwrap().0 < blocks[ri].unwrap().0 {
                            ri = i;
                        }
                    }
                    let refine = years[ri];
                    let compound_block = blocks[ri].unwrap().0;
                    if compound_block < best_single.unwrap().0 {
                        return Ok(Some(obj(vec![(
                            "keys",
                            keys_json(&[Key::new(
                                vec![best.name.clone(), refine.name.clone()],
                                transforms,
                            )]),
                        )])));
                    }
                }
            }
            return Ok(Some(obj(vec![(
                "keys",
                keys_json(&[Key::new(vec![best.name.clone()], transforms)]),
            )])));
        }

        if let Some(compound) = self.bounded_compound(&cand_cols)? {
            self.info(format!(
                "Scale-safe bounded compound blocking: {} (no single exact key is scale-safe at full_n={}; ANDed bounded exact keys to bound the block). See #876.",
                str_list_repr(&compound.fields),
                self.eff_full
            ));
            return Ok(Some(obj(vec![
                ("keys", keys_json(&[compound])),
                ("strategy", json!("static")),
            ])));
        }
        self.warn(format!(
            "Exact blocking columns all produce oversized blocks (>{}), falling through to name-based blocking",
            self.max_safe_block
        ));
        Ok(None)
    }

    /// `_is_text_corpus` (#1082).
    fn is_text_corpus(&self) -> bool {
        let cols = &self.inp.columns;
        if !cols.iter().any(|c| c.col_type == "description") {
            return false;
        }
        !cols.iter().any(|c| {
            (c.col_type == "name" || c.col_type == "multi_name") && c.cardinality_ratio >= 0.1
        })
    }

    /// `_text_corpus_blocking` (token / simhash / lsh on the sketch column).
    fn text_corpus(&mut self) -> Step<Value> {
        let descs: Vec<&BlockingColumn> = self
            .inp
            .columns
            .iter()
            .filter(|c| c.col_type == "description")
            .collect();
        // `_best_sketch_column`: max by (round(cardinality, 3), avg_len), first maximal.
        let rank = |c: &BlockingColumn| -> (f64, f64) {
            (
                fixed(c.cardinality_ratio, 3)
                    .parse()
                    .unwrap_or(c.cardinality_ratio),
                c.avg_len,
            )
        };
        let mut chosen = descs[0];
        for c in &descs[1..] {
            let (a, b) = (rank(c), rank(chosen));
            if a.0 > b.0 || (a.0 == b.0 && a.1 > b.1) {
                chosen = c;
            }
        }
        let col = chosen.name.clone();
        if 0.0 < chosen.avg_len && chosen.avg_len <= SHORT_FREE_TEXT_MAX_LEN {
            return Ok(obj(vec![
                ("strategy", json!("token")),
                (
                    "token",
                    json!({"column": col, "min_token_length": 3, "max_df_ratio": 0.02}),
                ),
            ]));
        }
        if m!(self, self.led.flag("embedder")) {
            return Ok(obj(vec![
                ("strategy", json!("simhash")),
                (
                    "simhash",
                    json!({"column": col, "num_planes": 256, "num_bands": 32, "seed": 0}),
                ),
            ]));
        }
        Ok(obj(vec![
            ("strategy", json!("lsh")),
            (
                "lsh",
                json!({"column": col, "mode": "word", "k": 2, "num_perms": 128, "threshold": 0.5, "seed": 0}),
            ),
        ]))
    }

    /// The #1207 strong-identifier union through `select_blocking`.
    fn union_branch(&mut self) -> Step<Option<Value>> {
        let mut nulls = Vec::new();
        for c in &self.inp.columns {
            nulls.push(self.led.null_rate(&c.name));
        }
        settle!(self);
        let cols: Vec<BlockingColumnInput> = self
            .inp
            .columns
            .iter()
            .zip(nulls)
            .map(|(c, n)| BlockingColumnInput {
                name: c.name.clone(),
                col_type: serde_json::from_value(Value::String(c.col_type.clone()))
                    .unwrap_or(ColType::String),
                null_rate: n.unwrap_or(0.0),
                cardinality_ratio: c.cardinality_ratio,
            })
            .collect();
        let Some(cand) = assemble_strong_id_union(&cols) else {
            return Ok(None);
        };
        let pass_fields: Vec<Vec<String>> = cand.iter().map(|p| p.fields.clone()).collect();
        let cov = self.led.coverage(&pass_fields);
        let mut survives = Vec::new();
        for p in &cand {
            survives.push(if p.is_strong_id {
                self.id_pass_safe(&p.fields[0])
            } else {
                self.scale_safe(&p.fields)
            });
        }
        settle!(self);
        let out = finalize_strong_id_union(&UnionFinalizeInput {
            passes: cand,
            coverage: cov.unwrap_or(0.0),
            pass_survives: survives.into_iter().map(|v| v.unwrap_or(false)).collect(),
            max_safe_block: self.max_safe_block.max(0) as usize,
        });
        let Some(out) = out else {
            return Ok(None);
        };
        self.info(format!(
            "Auto-selecting strong-identifier blocking UNION via the shared native core ({} passes) on null-sparse data. See #1207/#1317.",
            out.passes.len()
        ));
        let to_key = |p: &crate::select_blocking::UnionPass| json!({"fields": p.fields, "transforms": p.transforms});
        Ok(Some(obj(vec![
            ("keys", Value::Array(out.keys.iter().map(to_key).collect())),
            ("strategy", json!("multi_pass")),
            (
                "passes",
                Value::Array(out.passes.iter().map(to_key).collect()),
            ),
            ("max_block_size", json!(out.max_block_size)),
            ("skip_oversized", json!(true)),
        ])))
    }

    /// `_build_compound_blocking`.
    fn compound(&mut self) -> Step<Option<(Key, Vec<Key>)>> {
        let max_ratio = self.inp.knobs.blocking_max_ratio;
        let comp_ceiling = MAX_NULL_RATE.max(COMPONENT_NULL_CEILING);
        // Admissibility, per column, evaluated as far as the answers reach.
        let cols: Vec<&'a BlockingColumn> = self.inp.columns.iter().collect();
        let mut admit: Vec<Option<bool>> = Vec::new();
        for c in &cols {
            admit.push(self.admissible(c, max_ratio, comp_ceiling));
        }
        settle!(self);
        let candidates: Vec<&BlockingColumn> = cols
            .iter()
            .zip(admit)
            .filter(|(_, a)| a.unwrap_or(false))
            .map(|(c, _)| *c)
            .collect();
        if candidates.len() < 2 {
            return Ok(None);
        }
        let mut nu = Vec::new();
        for c in &candidates {
            nu.push(self.led.n_unique(&c.name));
        }
        settle!(self);
        let mut ranked: Vec<(&BlockingColumn, i64)> = candidates
            .into_iter()
            .zip(nu.into_iter().map(|v| v.unwrap_or(0)))
            .collect();
        ranked.sort_by_key(|x| std::cmp::Reverse(x.1));
        let best = ranked[0].0;
        let others: Vec<&BlockingColumn> = ranked.iter().skip(1).take(5).map(|(c, _)| *c).collect();
        let mut groups = Vec::new();
        for o in &others {
            groups.push(self.led.group(&[best.name.clone(), o.name.clone()]));
        }
        settle!(self);
        let mut pair_results: Vec<(&BlockingColumn, i64)> = Vec::new();
        for (o, g) in others.iter().zip(groups) {
            if let Some((max, _)) = g.unwrap().ok {
                pair_results.push((o, max.unwrap_or(0)));
            }
        }
        if pair_results.is_empty() {
            return Ok(None);
        }
        pair_results.sort_by_key(|x| x.1);
        let (winner, winner_block) = pair_results[0];
        if winner_block > self.max_safe_block {
            self.info(format!(
                "Best compound pair [{}, {}] still produces blocks of {} (> {}). No compound key is safe enough.",
                best.name, winner.name, winner_block, self.max_safe_block
            ));
            return Ok(None);
        }
        self.info(format!(
            "Compound blocking: [{}, {}] -> max_block={}",
            best.name, winner.name, winner_block
        ));
        let mut passes = vec![Key::new(
            vec![best.name.clone(), winner.name.clone()],
            &["lowercase", "strip"],
        )];
        if pair_results.len() > 1 {
            let (ru, ru_block) = pair_results[1];
            if ru_block <= self.max_safe_block && ru.name != winner.name {
                passes.push(Key::new(
                    vec![best.name.clone(), ru.name.clone()],
                    &["lowercase", "strip"],
                ));
            }
        }
        passes.push(Key::new(vec![best.name.clone()], &["lowercase", "soundex"]));
        Ok(Some((passes[0].clone(), passes)))
    }

    /// `_is_admissible` inside `_build_compound_blocking`; `None` = waiting.
    fn admissible(
        &mut self,
        c: &BlockingColumn,
        max_ratio: f64,
        comp_ceiling: f64,
    ) -> Option<bool> {
        let groups_records = |b: &mut Self| -> Option<bool> {
            let g = b.led.group(std::slice::from_ref(&c.name))?;
            let max_block = g.ok.and_then(|(m, _)| m).unwrap_or(0);
            if !(max_block > 1 && !is_perfect_surrogate(c)) {
                return Some(false);
            }
            Some(b.led.nonnull_ratio(&c.name)? < max_ratio)
        };
        if c.col_type == "numeric" || c.col_type == "date" {
            if !groups_records(self)? {
                return Some(false);
            }
            return Some(self.led.null_rate(&c.name)? <= comp_ceiling);
        }
        if self.led.overlap(&c.name)? <= 0.0 {
            return Some(false);
        }
        if HIGH_CARD_TYPES.contains(&c.col_type.as_str()) {
            if !groups_records(self)? {
                return Some(false);
            }
            return Some(self.led.null_rate(&c.name)? <= comp_ceiling);
        }
        Some(self.led.null_rate(&c.name)? <= MAX_NULL_RATE)
    }

    /// The #410 composite fallback (`classify_column_role` + `find_composite_blocking_keys`).
    fn composite(&mut self) -> Step<Option<Value>> {
        let mut overlaps = Vec::new();
        for c in &self.inp.columns {
            overlaps.push(self.led.overlap(&c.name));
        }
        settle!(self);
        let k = &self.inp.knobs;
        let mut mid: Vec<String> = Vec::new();
        for (c, ov) in self.inp.columns.iter().zip(overlaps) {
            if ov.unwrap_or(0.0) <= 0.0 {
                continue;
            }
            // `_make_quality_column_profile` + `classify_column_role`.
            let distinct = ((c.cardinality_ratio * self.eff_full.max(1) as f64) as i64).max(1);
            let mut ratio = c.cardinality_ratio;
            if self.eff_full > self.sample_n && self.sample_n > 0 {
                ratio = scale_ratio(
                    distinct,
                    self.sample_n,
                    self.eff_full,
                    k.cardinality_scaler_observed,
                );
            }
            let blocking = !(ratio > 0.95
                || ratio > k.blocking_max_ratio
                || (ratio < k.blocking_min_ratio && distinct > 10)
                || distinct <= 10);
            if blocking {
                mid.push(c.name.clone());
            }
        }
        let n_rows = self.inp.sample_n;
        if n_rows < 2 || mid.len() < 2 {
            return Ok(None);
        }
        let target = (n_rows.div_euclid(COMPOSITE_TARGET_AVG_BLOCK)).max(1);
        let lo = (n_rows.div_euclid(100)).max(1);
        let hi = (n_rows.div_euclid(2)).max(1);
        let mut joints = Vec::new();
        for i in 0..mid.len() {
            for j in (i + 1)..mid.len() {
                joints.push(((i, j), self.led.joint(&mid[i], &mid[j])));
            }
        }
        settle!(self);
        let mut best: Option<((usize, usize), i64)> = None;
        let mut best_distance = i64::MAX;
        for ((i, j), jc) in joints {
            let Some(jc) = jc.unwrap() else { continue };
            if jc < lo || jc > hi {
                continue;
            }
            let distance = (jc - target).abs();
            if distance < best_distance {
                best_distance = distance;
                best = Some(((i, j), jc));
            }
        }
        let Some(((i, j), joint_card)) = best else {
            return Ok(None);
        };
        let fields = vec![mid[i].clone(), mid[j].clone()];
        let avg_block = (self.eff_full.div_euclid(joint_card.max(1))).max(1);
        self.info(format!(
            "Composite blocking: {} -> ~{} rows/block (joint cardinality {}). See #410.",
            str_list_repr(&fields),
            avg_block,
            joint_card
        ));
        Ok(Some(obj(vec![
            ("keys", keys_json(&[Key::new(fields, &["lowercase"])])),
            ("max_block_size", json!(self.max_safe_block)),
            ("skip_oversized", json!(true)),
        ])))
    }

    fn run(&mut self) -> Step<Done> {
        let inp = self.inp;
        let cols = &inp.columns;
        let max_ratio = inp.knobs.blocking_max_ratio;

        // Phase 1: null rates for every column (one cheap pass on the host).
        let mut nulls: IndexMap<&str, f64> = IndexMap::new();
        for c in cols {
            if let Some(n) = self.led.null_rate(&c.name) {
                nulls.insert(&c.name, n);
            }
        }
        settle!(self);
        let null = |name: &str| nulls.get(name).copied().unwrap_or(0.0);

        // Exact candidates: type, null ceiling, projected ratio, then source overlap.
        let mut exact_cols: Vec<&BlockingColumn> = Vec::new();
        let mut gated: Vec<(&BlockingColumn, Option<f64>)> = Vec::new();
        for c in cols {
            if EXACT_TYPES.contains(&c.col_type.as_str())
                && null(&c.name) <= MAX_NULL_RATE
                && self.projected_ratio(c) <= max_ratio
            {
                let ov = self.led.overlap(&c.name);
                gated.push((c, ov));
            }
        }
        let mut name_ov = Vec::new();
        for c in cols.iter().filter(|c| c.col_type == "name") {
            name_ov.push((c, self.led.overlap(&c.name)));
        }
        settle!(self);
        for (c, ov) in &gated {
            if ov.unwrap() > 0.0 {
                exact_cols.push(*c);
            }
        }
        for c in cols {
            if !EXACT_TYPES.contains(&c.col_type.as_str()) {
                continue;
            }
            let projected = self.projected_ratio(c);
            if projected > max_ratio && projected < 1.0 {
                self.info(format!(
                    "Blocking candidate rejected: {} (projected_cardinality={} > {}, sample_n={}, full_n={}); would produce near-singleton blocks. Kept for matchkey consideration. See #408/#410.",
                    str_repr(&c.name),
                    fixed(projected, 3),
                    fixed(max_ratio, 2),
                    self.sample_n,
                    self.eff_full
                ));
            }
        }
        for (c, ov) in &gated {
            if ov.unwrap() == 0.0 {
                // The host renders this one: it lists the source values.
                self.logs.push(BlockingLog {
                    level: s("source_overlap_zero"),
                    msg: c.name.clone(),
                });
            }
        }
        let name_cols: Vec<&BlockingColumn> = name_ov
            .iter()
            .filter(|(_, ov)| ov.unwrap() > 0.0)
            .map(|(c, _)| *c)
            .collect();
        let text_cols: Vec<&BlockingColumn> = cols
            .iter()
            .filter(|c| matches!(c.col_type.as_str(), "description" | "string" | "address"))
            .collect();

        if !exact_cols.is_empty() {
            if let Some(cfg) = self.exact_branch(&exact_cols, !name_cols.is_empty())? {
                return Ok(Done::Config(cfg));
            }
        }

        if self.is_text_corpus() {
            let cfg = self.text_corpus()?;
            self.info(format!(
                "Auto-selecting {} blocking (text corpus): no bounded exact blocking key and no blockable structured column; routing the description corpus to near-duplicate blocking. See #1082.",
                cfg["strategy"].as_str().unwrap_or("")
            ));
            return Ok(Done::Config(cfg));
        }

        if let Some(cfg) = self.union_branch()? {
            return Ok(Done::Config(cfg));
        }

        // The name path's primary: a name-pattern column first.
        let primary_name: Option<&BlockingColumn> = name_cols
            .iter()
            .copied()
            .find(|c| by_name_is(&c.name, ColType::Name))
            .or_else(|| name_cols.first().copied());
        let mut all_single_oversized = true;
        if let Some(p) = primary_name {
            if m!(self, self.projected_block(std::slice::from_ref(&p.name))) <= self.max_safe_block
            {
                all_single_oversized = false;
            }
        }

        if all_single_oversized && (!name_cols.is_empty() || !text_cols.is_empty()) {
            if inp.llm {
                if m!(self, self.led.flag("llm")) {
                    self.info(s("Using LLM-suggested compound blocking keys"));
                    return Ok(Done::Llm);
                }
                self.info(s(
                    "LLM suggestions invalid or unavailable — trying greedy compound",
                ));
            }
            match self.compound()? {
                Some((c_primary, c_passes)) => {
                    let (gp, gpasses) = self.gate_passes(&c_primary, &c_passes)?;
                    if let Some(gp) = gp {
                        return Ok(Done::Config(multi_pass(&gp, &gpasses, self.max_safe_block)));
                    }
                    self.info(format!(
                        "Compound blocking config projects oversized at full_n={} -- falling through to single-column fallbacks. See #715.",
                        self.eff_full
                    ));
                }
                None => self.info(s(
                    "Compound blocking failed — falling through to single-column fallbacks",
                )),
            }
        }

        if let Some(best) = primary_name {
            let best_name = best.name.clone();
            let geo_cols: Vec<&BlockingColumn> = cols
                .iter()
                .filter(|c| c.col_type == "geo" && null(&c.name) <= MAX_NULL_RATE)
                .collect();
            let mut best_geo: Option<String> = None;
            if !geo_cols.is_empty() {
                let mut gs = Vec::new();
                for g in &geo_cols {
                    gs.push(self.led.group(&[g.name.clone(), best_name.clone()]));
                }
                settle!(self);
                let mut results: Vec<(&BlockingColumn, i64)> = Vec::new();
                for (g, grp) in geo_cols.iter().zip(gs) {
                    if let Some((Some(max), _)) = grp.unwrap().ok {
                        results.push((g, max));
                    }
                }
                if !results.is_empty() {
                    results.sort_by_key(|x| x.1);
                    let (cand, block) = results[0];
                    if block <= self.max_safe_block {
                        best_geo = Some(cand.name.clone());
                        self.info(format!(
                            "Geo-compound blocking: [{}, {}] -> max_block={}",
                            cand.name, best_name, block
                        ));
                    }
                }
            }
            let secondary: Option<String> = if name_cols.len() >= 2 {
                name_cols
                    .iter()
                    .find(|c| c.name != best_name)
                    .map(|c| c.name.clone())
            } else {
                None
            };
            // `_pick_date_blocking_col` (#438).
            let date_col: Option<String> = cols
                .iter()
                .find(|c| {
                    (c.col_type == "date" || by_name_is(&c.name, ColType::Date))
                        && null(&c.name) <= MAX_NULL_RATE
                })
                .map(|c| c.name.clone());
            let mut extra: Vec<Key> = Vec::new();
            if let Some(sn) = &secondary {
                extra.push(Key::new(vec![sn.clone()], &["lowercase", "soundex"]));
                extra.push(Key::new(vec![sn.clone()], &["lowercase", "substring:0:5"]));
            }
            if let Some(d) = &date_col {
                extra.push(Key::new(vec![d.clone()], &["lowercase", "strip"]));
            }
            let (primary, passes) = if let Some(geo) = best_geo {
                let gn = vec![geo.clone(), best_name.clone()];
                let mut passes = vec![
                    Key::new(gn.clone(), &["lowercase", "strip"]),
                    Key::new(gn.clone(), &["lowercase", "substring:0:5"]),
                    Key::new(vec![best_name.clone()], &["lowercase", "soundex"]),
                ];
                passes.extend(extra);
                (Key::new(gn, &["lowercase", "strip"]), passes)
            } else {
                let one = vec![best_name.clone()];
                let mut passes = vec![
                    Key::new(one.clone(), &["lowercase", "substring:0:5"]),
                    Key::new(one.clone(), &["lowercase", "soundex"]),
                    Key::new(one.clone(), &["lowercase", "token_sort", "substring:0:8"]),
                ];
                passes.extend(extra);
                (Key::new(one, &["lowercase", "soundex"]), passes)
            };
            let (gp, gpasses) = self.gate_passes(&primary, &passes)?;
            return Ok(Done::Config(match gp {
                Some(gp) => multi_pass(&gp, &gpasses, self.max_safe_block),
                None => degenerate(self.max_safe_block),
            }));
        }

        if let Some(cfg) = self.composite()? {
            return Ok(Done::Config(cfg));
        }

        if let Some(t) = text_cols.first() {
            let f = vec![t.name.clone()];
            return Ok(Done::Config(obj(vec![
                (
                    "keys",
                    keys_json(&[Key::new(f.clone(), &["lowercase", "substring:0:5"])]),
                ),
                ("strategy", json!("canopy")),
                (
                    "canopy",
                    json!({"fields": f, "loose_threshold": 0.3, "tight_threshold": 0.7}),
                ),
                ("skip_oversized", json!(true)),
            ])));
        }

        let first = cols
            .iter()
            .find(|c| c.col_type != "numeric")
            .or(cols.first());
        if let Some(f) = first {
            return Ok(Done::Config(obj(vec![
                (
                    "keys",
                    keys_json(&[Key::new(
                        vec![f.name.clone()],
                        &["lowercase", "substring:0:5"],
                    )]),
                ),
                ("skip_oversized", json!(true)),
            ])));
        }
        // Python raises IndexError on an empty profile list; hosts never send one.
        Ok(Done::Config(obj(vec![
            ("keys", json!([])),
            ("skip_oversized", json!(true)),
        ])))
    }
}

/// The blocking builder: `need` until every measurement the decision reads is
/// answered, then `decided`.
pub fn decide_blocking(input: &BlockingInput) -> BlockingOutput {
    let eff_full = input.n_rows_full.unwrap_or(input.sample_n);
    let mut b = Builder {
        inp: input,
        led: Ledger {
            measured: &input.measured,
            pending: Vec::new(),
        },
        logs: Vec::new(),
        col_types: input
            .columns
            .iter()
            .map(|c| (c.name.as_str(), c.col_type.as_str()))
            .collect(),
        eff_full,
        sample_n: input.sample_n.max(1),
        max_safe_block: compute_max_safe_block(input.sample_n, input.native_scoring),
    };
    match b.run() {
        Err(()) => BlockingOutput::Need {
            measure: b.led.pending,
        },
        Ok(Done::Config(config)) => BlockingOutput::Decided {
            config,
            from_llm: false,
            logs: b.logs,
        },
        Ok(Done::Llm) => BlockingOutput::Decided {
            config: Value::Null,
            from_llm: true,
            logs: b.logs,
        },
    }
}

// ---------------------------------------------------------------------------
// Promotions (`_maybe_promote_blocking_to_adaptive`, the >=50K learned upgrade)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct PromotionPass {
    pub fields: Vec<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct PromotionInput {
    pub strategy: String,
    pub has_keys: bool,
    pub passes: Vec<PromotionPass>,
    pub max_block_size: i64,
    /// Rows in the auto-config frame (the adaptive gate reads `df.height`).
    pub n_rows: i64,
    /// Full-population rows (the learned gate).
    pub total_rows: i64,
    pub native_scoring: bool,
    /// `name -> col_type` for the strong-identifier-union test.
    pub col_types: IndexMap<String, String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct LearnedPromotion {
    pub learned_sample_size: i64,
    pub learned_min_recall: f64,
    pub max_block_size: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PromotionOutput {
    /// `static` -> `adaptive` at >= 1M frame rows.
    pub adaptive: bool,
    /// Set when the >= 50K learned-blocking upgrade applies.
    pub learned: Option<LearnedPromotion>,
    /// Why the learned upgrade was skipped at >= 50K: `strong_id_union` or `no_keys`.
    pub kept: Option<String>,
}

const ADAPTIVE_MIN_ROWS: i64 = 1_000_000;
const LEARNED_MIN_ROWS: i64 = 50_000;
const LEARNED_SAMPLE_FLOOR: i64 = 5_000;
const LEARNED_SAMPLE_ANCHOR_ROWS: f64 = 1_000_000.0;
const LEARNED_SAMPLE_CEILING: i64 = 50_000;

/// `_learned_sample_size`: grows as sqrt(rows), anchored at 1M.
pub fn learned_sample_size(total_rows: i64) -> i64 {
    let scaled =
        LEARNED_SAMPLE_FLOOR as f64 * (total_rows as f64 / LEARNED_SAMPLE_ANCHOR_ROWS).sqrt();
    let target = LEARNED_SAMPLE_FLOOR
        .max(scaled as i64)
        .min(LEARNED_SAMPLE_CEILING);
    total_rows.div_euclid(4).min(target)
}

pub fn decide_blocking_promotion(input: &PromotionInput) -> PromotionOutput {
    let adaptive = input.n_rows >= ADAPTIVE_MIN_ROWS && input.strategy == "static";
    let strategy = if adaptive {
        "adaptive"
    } else {
        input.strategy.as_str()
    };
    let mut out = PromotionOutput {
        adaptive,
        learned: None,
        kept: None,
    };
    if input.total_rows < LEARNED_MIN_ROWS {
        return out;
    }
    // `_is_strong_identifier_union`.
    let strong_union = strategy == "multi_pass"
        && input.passes.len() >= 2
        && input.passes.iter().any(|p| {
            p.fields.len() == 1
                && input.col_types.get(&p.fields[0]).is_some_and(|t| {
                    matches!(
                        t.as_str(),
                        "identifier" | "email" | "phone" | "exact_derived"
                    )
                })
        });
    if strong_union {
        out.kept = Some(s("strong_id_union"));
    } else if !input.has_keys {
        out.kept = Some(s("no_keys"));
    } else {
        out.learned = Some(LearnedPromotion {
            learned_sample_size: learned_sample_size(input.total_rows),
            learned_min_recall: 0.95,
            max_block_size: input.max_block_size.max(compute_max_safe_block(
                input.total_rows,
                input.native_scoring,
            )),
        });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn max_safe_block_floor_and_ceiling() {
        assert_eq!(compute_max_safe_block(0, false), 1000);
        assert_eq!(compute_max_safe_block(100_000, false), 2500);
        assert_eq!(compute_max_safe_block(10_000_000, false), 10_000);
        assert_eq!(compute_max_safe_block(10_000_000, true), 50_000);
    }

    #[test]
    fn learned_sample_anchor() {
        assert_eq!(learned_sample_size(50_000), 5_000);
        assert_eq!(learned_sample_size(1_000_000), 5_000);
        assert_eq!(learned_sample_size(4_000_000), 10_000);
    }

    #[test]
    fn first_call_asks_for_null_rates() {
        let inp = BlockingInput {
            columns: vec![BlockingColumn {
                name: s("zip"),
                col_type: s("zip"),
                ..Default::default()
            }],
            sample_n: 100,
            ..Default::default()
        };
        match decide_blocking(&inp) {
            BlockingOutput::Need { measure } => {
                assert_eq!(measure.len(), 1);
                assert_eq!(measure[0].kind, "null_rate");
            }
            other => panic!("expected need, got {other:?}"),
        }
    }
}
