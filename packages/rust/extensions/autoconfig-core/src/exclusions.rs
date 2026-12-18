//! The auto-config column-exclusion decision (`decide_exclusions`): which
//! columns the six GoldenCheck preflight detectors take out of the matchkey and
//! blocking candidate pool before the controller starts, after the caller's
//! force-include / force-exclude overrides.
//!
//! Migration M6 of `docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md`
//! (section 4, "Exclusions"). Port oracle: `goldenmatch/core/quality_exclusions.py`
//! (`detect_autoconfig_exclusions` and the six `detect_*` functions).
//!
//! The host measures, the core decides (section 3, rule 2). Per column the host
//! measures the detector profile (cardinality ratio, null rate, distinct count
//! with null counted as a value, the dtype string, mean string length in code
//! points for text columns) and the first `sample_size` non-null values,
//! rendered as `str(v)`. Measuring reads the whole column, so it crosses as a
//! `need` round-trip: the first call names the columns that reach a detector
//! (not skipped, not force-included, not force-excluded), the second decides.
//! Source-correlated exclusions (#858) read the frame; the host computes them
//! and folds them into `force_exclude`.
use indexmap::IndexMap;
use once_cell::sync::Lazy;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::refit::pyfmt::fixed;

// ---------------------------------------------------------------------------
// Wire types
// ---------------------------------------------------------------------------

/// One column's host measurement (Python `quality_exclusions.ColumnProfile`
/// plus the head sample).
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct ExclusionColumn {
    pub cardinality_ratio: f64,
    pub null_rate: f64,
    pub distinct_count: i64,
    pub dtype: String,
    /// `None` for non-text columns, and for a text column with no non-null value.
    pub mean_string_length: Option<f64>,
    /// Up to `sample_size` non-null values, in frame order, as `str(v)`.
    pub sample: Vec<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct ExclusionsInput {
    /// Every column of the frame, in frame order.
    pub columns: Vec<String>,
    /// Columns never scanned and never reported (internal bookkeeping).
    pub skip: Vec<String>,
    pub force_exclude: Vec<String>,
    /// Wins over every detector and over `force_exclude`.
    pub force_include: Vec<String>,
    /// The measurements the host has answered so far.
    pub measured: IndexMap<String, ExclusionColumn>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ExcludedColumnOut {
    pub column: String,
    pub detector: String,
    pub reason: String,
    pub evidence: IndexMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ExclusionsOutput {
    /// Measure these columns, then call again.
    Need { measure: Vec<String> },
    /// One entry per excluded column, in frame order.
    Decided { excluded: Vec<ExcludedColumnOut> },
}

// ---------------------------------------------------------------------------
// Python string semantics
// ---------------------------------------------------------------------------

/// `str.isspace()`: Unicode White_Space plus the four separators U+001C..U+001F
/// (bidi class B / S), which Python's `\s` and `strip()` also take.
fn py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Python `re` with `IGNORECASE` when `icase`; `$` there also matches before a
/// final newline, which `(?=\n?\z)` reproduces.
fn re(pattern: &str, icase: bool) -> fancy_regex::Regex {
    let p = pattern.replace('$', r"(?=\n?\z)");
    let flags = if icase { "(?i)" } else { "" };
    fancy_regex::Regex::new(&format!("{flags}{p}")).expect("exclusions pattern")
}

/// `pattern.match(s)`: anchored at the start.
fn re_match(pattern: &str, icase: bool) -> fancy_regex::Regex {
    re(&format!("^(?:{pattern})"), icase)
}

fn hit(r: &fancy_regex::Regex, s: &str) -> bool {
    r.is_match(s).unwrap_or(false)
}

/// Python `round(x, n)`: correctly rounded, ties to even on the binary value,
/// which `{:.n}` matches (see `refit::pyfmt`).
fn py_round(x: f64, n: usize) -> f64 {
    fixed(x, n).parse().unwrap_or(x)
}

// ---------------------------------------------------------------------------
// Sentinel sets and name patterns (`quality_exclusions.py`)
// ---------------------------------------------------------------------------

const GENERIC_STRING_SENTINELS: &[&str] = &[
    "unknown",
    "n/a",
    "na",
    "none",
    "null",
    "tbd",
    "test",
    "test_data",
    "placeholder",
    "fixme",
    "not provided",
    "not available",
    "no data",
    "?",
    "??",
    "-",
    "--",
    "",
];

const PHONE_SENTINELS: &[&str] = &[
    "0000000000",
    "1111111111",
    "9999999999",
    "1234567890",
    "5555555555",
    "0000000",
    "1234567",
    "555-555-5555",
    "(000) 000-0000",
    "(555) 555-5555",
];

const EMAIL_SENTINEL_SUBSTRINGS: &[&str] = &[
    "noreply@",
    "noemail@",
    "no-reply@",
    "donotreply@",
    "do-not-reply@",
    "null@",
    "none@",
    "n/a@",
    "test@",
    "fake@",
    "@test.com",
];

const ZIP_SENTINELS: &[&str] = &["00000", "99999", "12345", "00000-0000", "99999-9999"];

/// Share of sampled values that must be sentinels (`detect_sentinel_values`).
const SENTINEL_THRESHOLD: f64 = 0.10;

static AUDIT_NAME_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re_match(
        r"^(created|updated|modified|inserted|deleted|last_seen|first_seen|sync)_(at|on|date|time|ts|timestamp)$|^.+_(at|on|timestamp|ts)$|^(created|updated|modified|inserted|deleted)$",
        true,
    )
});
static FOREIGN_ID_NAME_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re(
        r"external_id|legacy_id|source_id|etl_batch|migration_id|.+_(pk|uuid|guid)$|^(pk|uuid|guid)$",
        true,
    )
});
static LIFECYCLE_NAME_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re_match(
        r"^(is_|has_|can_|should_)|^(deleted|active|status|state|enabled|disabled|published|archived)(_.+)?$",
        true,
    )
});
static FREE_TEXT_NAME_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re_match(
        r"^(.*_)?(notes?|comments?|description|remarks|memo|details?|free_text|narrative)(_.*)?$",
        true,
    )
});
static HASH_NAME_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re(
        r"hash|digest|checksum|signature|dedup_token|fingerprint|^(md5|sha1|sha256)$",
        true,
    )
});
static HEX_VALUE_RE: Lazy<fancy_regex::Regex> =
    Lazy::new(|| re_match(r"^[0-9a-fA-F]{16,128}$", false));
static BASE64_VALUE_RE: Lazy<fancy_regex::Regex> =
    Lazy::new(|| re_match(r"^[A-Za-z0-9+/]{16,}={0,2}$", false));

// ---------------------------------------------------------------------------
// Detectors (first hit wins, in `_DETECTORS` order)
// ---------------------------------------------------------------------------

fn excluded(
    column: &str,
    detector: &str,
    reason: String,
    evidence: IndexMap<String, Value>,
) -> ExcludedColumnOut {
    ExcludedColumnOut {
        column: column.to_string(),
        detector: detector.to_string(),
        reason,
        evidence,
    }
}

fn audit_column(name: &str, c: &ExclusionColumn) -> Option<ExcludedColumnOut> {
    if !hit(&AUDIT_NAME_RE, name) {
        return None;
    }
    let dt = c.dtype.to_lowercase();
    let is_temporal = dt.contains("datetime") || dt.contains("date") || dt.contains("time");
    if !is_temporal && c.cardinality_ratio < 0.5 {
        return None;
    }
    let mut ev = IndexMap::new();
    ev.insert("dtype".into(), json!(c.dtype));
    ev.insert(
        "cardinality_ratio".into(),
        json!(py_round(c.cardinality_ratio, 3)),
    );
    Some(excluded(
        name,
        "audit_column",
        "audit timestamp column (high cardinality, no identity signal)".into(),
        ev,
    ))
}

fn system_hash(name: &str, c: &ExclusionColumn) -> Option<ExcludedColumnOut> {
    if !hit(&HASH_NAME_RE, name) || c.cardinality_ratio < 0.99 || c.sample.is_empty() {
        return None;
    }
    let checks = &c.sample[..c.sample.len().min(20)];
    let n = checks.len() as f64;
    let hex_hits = checks.iter().filter(|v| hit(&HEX_VALUE_RE, v)).count();
    let b64_hits = checks.iter().filter(|v| hit(&BASE64_VALUE_RE, v)).count();
    if (hex_hits as f64) / n < 0.75 && (b64_hits as f64) / n < 0.75 {
        return None;
    }
    let shape = if hex_hits >= b64_hits {
        "hex"
    } else {
        "base64"
    };
    let mut ev = IndexMap::new();
    ev.insert(
        "cardinality_ratio".into(),
        json!(py_round(c.cardinality_ratio, 3)),
    );
    ev.insert("value_shape".into(), json!(shape));
    Some(excluded(
        name,
        "system_hash",
        "system-generated hash/digest (unique but encodes no identity)".into(),
        ev,
    ))
}

fn soft_delete_flag(name: &str, c: &ExclusionColumn) -> Option<ExcludedColumnOut> {
    if !hit(&LIFECYCLE_NAME_RE, name) || c.distinct_count > 10 || c.cardinality_ratio >= 0.10 {
        return None;
    }
    // First five distinct sampled values, in sample order.
    let mut distinct: Vec<&str> = Vec::new();
    for v in &c.sample {
        if distinct.len() == 5 {
            break;
        }
        if !distinct.contains(&v.as_str()) {
            distinct.push(v);
        }
    }
    let mut ev = IndexMap::new();
    ev.insert("distinct_count".into(), json!(c.distinct_count));
    ev.insert("distinct_sample".into(), json!(distinct));
    ev.insert(
        "cardinality_ratio".into(),
        json!(py_round(c.cardinality_ratio, 4)),
    );
    Some(excluded(
        name,
        "soft_delete_flag",
        "lifecycle/flag column (low cardinality, no identity signal)".into(),
        ev,
    ))
}

fn free_text_notes(name: &str, c: &ExclusionColumn) -> Option<ExcludedColumnOut> {
    if !hit(&FREE_TEXT_NAME_RE, name) {
        return None;
    }
    let mean = c.mean_string_length.filter(|m| *m > 50.0)?;
    let mut ev = IndexMap::new();
    ev.insert("mean_length".into(), json!(py_round(mean, 1)));
    Some(excluded(
        name,
        "free_text_notes",
        "free-text notes column (high mean length, routes to fuzzy text scoring with no precision signal)"
            .into(),
        ev,
    ))
}

fn foreign_system_id(name: &str, c: &ExclusionColumn) -> Option<ExcludedColumnOut> {
    let m = FOREIGN_ID_NAME_RE.find(name).ok().flatten()?;
    if c.cardinality_ratio < 0.95 {
        return None;
    }
    let mut ev = IndexMap::new();
    ev.insert(
        "cardinality_ratio".into(),
        json!(py_round(c.cardinality_ratio, 3)),
    );
    ev.insert("name_match".into(), json!(m.as_str()));
    Some(excluded(
        name,
        "foreign_system_id",
        "foreign-system ID (high cardinality, per-source -- cross-source dedupe treats as distinct)"
            .into(),
        ev,
    ))
}

fn sentinel_values(name: &str, c: &ExclusionColumn) -> Option<ExcludedColumnOut> {
    if c.sample.is_empty() {
        return None;
    }
    if c.mean_string_length.is_none() && !c.dtype.contains("Utf") {
        return None;
    }
    // (stripped value, hits) in first-seen order: Python's dict.
    let mut hits: Vec<(String, i64)> = Vec::new();
    let mut total: i64 = 0;
    for v in &c.sample {
        let sv = v.trim_matches(py_space);
        if sv.is_empty() {
            continue;
        }
        total += 1;
        let lower = sv.to_lowercase();
        let digits: String = sv
            .chars()
            .filter(|ch| !(py_space(*ch) || matches!(ch, '-' | '(' | ')' | '.' | '+')))
            .collect();
        let is_hit = GENERIC_STRING_SENTINELS.contains(&lower.as_str())
            || (!digits.is_empty() && PHONE_SENTINELS.contains(&digits.as_str()))
            || PHONE_SENTINELS.contains(&sv)
            || (lower.contains('@') && EMAIL_SENTINEL_SUBSTRINGS.iter().any(|p| lower.contains(p)))
            || ZIP_SENTINELS.contains(&sv);
        if is_hit {
            match hits.iter_mut().find(|(k, _)| k == sv) {
                Some((_, n)) => *n += 1,
                None => hits.push((sv.to_string(), 1)),
            }
        }
    }
    if total == 0 {
        return None;
    }
    let count: i64 = hits.iter().map(|(_, n)| n).sum();
    let rate = count as f64 / total as f64;
    if rate < SENTINEL_THRESHOLD {
        return None;
    }
    // `sorted(hits.items(), key=lambda kv: -kv[1])[:5]`: stable.
    hits.sort_by_key(|(_, n)| -n);
    hits.truncate(5);
    let mut ev = IndexMap::new();
    ev.insert("sentinel_rate".into(), json!(py_round(rate, 3)));
    ev.insert(
        "top_sentinels".into(),
        Value::Array(hits.iter().map(|(k, n)| json!([k, n])).collect()),
    );
    ev.insert("sample_size".into(), json!(total));
    Some(excluded(
        name,
        "sentinel_values",
        format!(
            "sentinel/placeholder values in {}% of records -- matching collapses these into spurious mega-clusters",
            (rate * 100.0).trunc() as i64
        ),
        ev,
    ))
}

type Detector = fn(&str, &ExclusionColumn) -> Option<ExcludedColumnOut>;

/// Specific patterns first, general later; a column keeps its first hit.
const DETECTORS: &[Detector] = &[
    audit_column,
    system_hash,
    soft_delete_flag,
    free_text_notes,
    foreign_system_id,
    sentinel_values,
];

// ---------------------------------------------------------------------------
// Orchestrator
// ---------------------------------------------------------------------------

/// The exclusion decision. Asks for the measurements of every column that
/// reaches a detector, then decides.
pub fn decide_exclusions(input: &ExclusionsInput) -> ExclusionsOutput {
    let has = |list: &[String], c: &str| list.iter().any(|x| x == c);
    let scanned = || {
        input.columns.iter().filter(|c| {
            !has(&input.skip, c) && !has(&input.force_include, c) && !has(&input.force_exclude, c)
        })
    };
    let measure: Vec<String> = scanned()
        .filter(|c| !input.measured.contains_key(c.as_str()))
        .cloned()
        .collect();
    if !measure.is_empty() {
        return ExclusionsOutput::Need { measure };
    }
    let mut out = Vec::new();
    for col in &input.columns {
        if has(&input.skip, col) || has(&input.force_include, col) {
            continue;
        }
        if has(&input.force_exclude, col) {
            out.push(excluded(
                col,
                "user_force_exclude",
                "caller-supplied force-exclude (config.quality.autoconfig_force_exclude)".into(),
                IndexMap::new(),
            ));
            continue;
        }
        let c = &input.measured[col.as_str()];
        if let Some(hit) = DETECTORS.iter().find_map(|d| d(col, c)) {
            out.push(hit);
        }
    }
    ExclusionsOutput::Decided { excluded: out }
}
