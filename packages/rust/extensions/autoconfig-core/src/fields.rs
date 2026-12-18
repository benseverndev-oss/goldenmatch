//! The per-column matchkey field decision (`decide_fields`): which columns back
//! an exact matchkey, which enter the weighted matchkey, with what scorer,
//! weight and transforms, and why an exact-eligible column was skipped.
//!
//! Migration M4 of `docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md`
//! (section 4, "Field scorer and transforms"). Port oracle: the per-column loop
//! of `build_matchkeys` in `goldenmatch/core/autoconfig.py`, the refdata hook
//! `refine_matchkey_field` (`goldenmatch/refdata/autoconfig_hooks.py`), the
//! fuzzy-field truncation and the confidence-gated weight cap.
//!
//! The host measures, the core decides (section 3, rule 2). Three kinds of fact
//! need the host, and each crosses as a `need` round-trip so the host measures
//! only what a column actually reaches, exactly when the Python loop would ask:
//!
//! - `packs`: whether a refdata pack (`surnames`, `given_names`, `business`,
//!   `addresses`, `industries`) is available. Loading one reads a data file, so
//!   it is asked only when a column name matches that pack's pattern.
//! - `demote`: the group-attribute demotion verdict for an exact column
//!   (`should_demote_attribute_field`, which reads the frame).
//! - `veto`: the discriminative-power veto for an exact column that cleared
//!   the cardinality gates (`should_veto_exact`, which reads the frame).
//!
//! What stays on the host: the composite exact matchkeys (M5), the weighted
//! threshold (M9), the TF table itself (the core marks the field with `tf`, the
//! host attaches `value_frequencies`), the all-columns-skipped warning text,
//! and the fallback matchkey when nothing at all was generated.
use std::collections::BTreeMap;

use once_cell::sync::Lazy;
use serde::{Deserialize, Serialize};

use crate::refit::pyfmt::fixed;
use crate::thresholds::exact_matchkey_floor;

// ---------------------------------------------------------------------------
// Wire types
// ---------------------------------------------------------------------------

/// One column profile, as the host's `ColumnProfile` carries it.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct FieldColumn {
    pub name: String,
    pub col_type: String,
    pub confidence: f64,
    pub null_rate: f64,
    pub cardinality_ratio: f64,
    /// Exact unique/total over the full frame, when the host computed it (the
    /// surrogate-key verdict prefers it over the sampled ratio).
    pub full_cardinality_ratio: Option<f64>,
    pub avg_len: f64,
    /// The profile's sample values (the short-code test reads them).
    pub sample_values: Vec<String>,
}

/// Env knobs, resolved by the host (section 3, rule 3). Defaults are Python's.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct FieldsKnobs {
    /// `GOLDENMATCH_NOISE_AWARE_SCORERS` (#662), default on.
    pub noise_aware_scorers: bool,
    /// `GOLDENMATCH_NOISE_AWARE_TARGET`, default `jaro_winkler`.
    pub noise_aware_target: String,
    /// `GOLDENMATCH_TF_NAME_WEIGHTING` (#1207 PR2a), default on.
    pub tf_name_weighting: bool,
}

impl Default for FieldsKnobs {
    fn default() -> Self {
        Self {
            noise_aware_scorers: true,
            noise_aware_target: "jaro_winkler".to_string(),
            tf_name_weighting: true,
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct FieldsInput {
    pub columns: Vec<FieldColumn>,
    pub multi_source: bool,
    pub knobs: FieldsKnobs,
    /// Refdata pack availability the host has answered so far.
    pub packs: BTreeMap<String, bool>,
    /// Group-attribute demotion verdicts the host has answered so far.
    pub demote: BTreeMap<String, bool>,
    /// Discriminative-power veto verdicts the host has answered so far.
    pub veto: BTreeMap<String, bool>,
}

/// An exact column the host must run the group-attribute demotion on.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct DemoteNeed {
    pub column: String,
    pub col_type: String,
    pub is_person_name: bool,
}

/// One exact matchkey's field (`exact_<field>`).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ExactField {
    pub field: String,
    pub transforms: Vec<String>,
}

/// One weighted-matchkey field. `field` is None (and `columns` set) for the
/// synthetic `record_embedding` field over the description columns.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct WeightedField {
    pub field: Option<String>,
    pub columns: Option<Vec<String>>,
    pub scorer: String,
    pub weight: f64,
    pub transforms: Vec<String>,
    /// Attach the per-dataset name-frequency table (host-built) to this field.
    pub tf: bool,
}

/// Why an exact-eligible column did not back an exact matchkey. `kind` picks
/// the host's log line; `reason` is the text Python records.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SkippedExact {
    pub column: String,
    pub kind: String,
    pub reason: String,
}

/// A weighted field demoted to blocking-only under multi-source (#858).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct DemotedWeighted {
    pub column: String,
    pub cardinality_ratio: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Truncation {
    pub before: usize,
    pub kept: usize,
    pub dropped: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum FieldsOutput {
    /// Answer these, add them to the input, call again.
    Need {
        packs: Vec<String>,
        demote: Vec<DemoteNeed>,
        veto: Vec<String>,
        /// Person-name columns: the co-agreement anchor the demotion measures
        /// against (`_person_name_basket`).
        person_name_basket: Vec<String>,
    },
    Decided {
        exact: Vec<ExactField>,
        /// Final weighted fields: truncated to the field budget, then capped.
        weighted: Vec<WeightedField>,
        skipped_exact: Vec<SkippedExact>,
        demoted_weighted: Vec<DemotedWeighted>,
        /// Columns whose type maps to an exact scorer (the host warns when
        /// all of them were skipped).
        exact_eligible: Vec<String>,
        truncation: Option<Truncation>,
        person_name_basket: Vec<String>,
    },
}

// ---------------------------------------------------------------------------
// Tables and patterns (Python `_SCORER_MAP`, refdata `autoconfig_hooks`)
// ---------------------------------------------------------------------------

/// `_SCORER_MAP`: col_type -> (scorer, weight, transforms).
fn scorer_map(col_type: &str) -> Option<(&'static str, f64, &'static [&'static str])> {
    Some(match col_type {
        "email" => ("exact", 1.0, &["lowercase", "strip"]),
        "phone" => ("exact", 0.8, &["digits_only"]),
        "zip" => ("exact", 0.5, &["strip"]),
        "name" => ("ensemble", 1.0, &["lowercase", "strip"]),
        "address" => ("token_sort", 0.8, &["lowercase", "strip"]),
        "identifier" => ("exact", 1.0, &["strip"]),
        "geo" => ("exact", 0.3, &["lowercase", "strip"]),
        "string" => ("token_sort", 0.5, &["lowercase", "strip"]),
        _ => return None,
    })
}

/// Python `re` with `IGNORECASE`. `$` there also matches before a final
/// newline, which `(?=\n?\z)` reproduces.
fn re(pattern: &str) -> fancy_regex::Regex {
    let p = pattern.replace('$', r"(?=\n?\z)");
    fancy_regex::Regex::new(&format!("(?i){p}")).expect("fields pattern")
}

fn hit(r: &fancy_regex::Regex, s: &str) -> bool {
    r.is_match(s).unwrap_or(false)
}

static LAST_NAME_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re(r"(^last.?name|^l.?name|^lname|surname|family.?name|^last$|^surname$|^family$)")
});
static FIRST_NAME_RE: Lazy<fancy_regex::Regex> =
    Lazy::new(|| re(r"(^first.?name|^f.?name|^fname|given.?name|forename|^first$|^given$)"));
static COMPANY_NAME_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re(
        r"(company|business(?!.?type)|org\b|organization|firm\b|employer|corp.?name|company.?name|legal.?name|entity.?name)",
    )
});
static ADDRESS_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re(r"(address|street|^addr$|addr.?line|line.?1|line.?2|street.?address|mailing.?addr)")
});
static INDUSTRY_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re(
        r"(^naics$|^sic$|naics.?code|sic.?code|industry.?code|industry.?class|industry$|^industry_|business.?type)",
    )
});
// `_ORG_ATTR_COLUMN_RE` / `_PERSON_NAME_COLUMN_RE` (#858).
static ORG_ATTR_COLUMN_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re(concat!(
        r"(?:^|[^a-z])(",
        r"company|employer|organi[sz]ation|org|firm|business|corp|",
        r"job|title|role|position|occupation|department|dept|division|team|group|",
        r"category|segment|industry|sector|brand|product",
        r")(?:[^a-z]|$)"
    ))
});
static PERSON_NAME_COLUMN_RE: Lazy<fancy_regex::Regex> = Lazy::new(|| {
    re(concat!(
        r"(?:^|[^a-z])(",
        r"first|last|given|family|sur|surname|middle|maiden|forename|fore|",
        r"nick|nickname|preferred|legal|full|display|fname|lname|mname|name|",
        r"person|contact|individual|party|customer|client|member|patient|applicant",
        r")(?:[^a-z]|$)"
    ))
});
static ALPHA_RE: Lazy<fancy_regex::Regex> =
    Lazy::new(|| fancy_regex::Regex::new(r"\p{L}").expect("ALPHA_RE"));
static DECIMAL_RE: Lazy<fancy_regex::Regex> =
    Lazy::new(|| fancy_regex::Regex::new(r"\p{Nd}").expect("DECIMAL_RE"));

/// The characters CPython's `str.isdigit` accepts outside category `Nd`
/// (superscripts, subscripts, circled and parenthesized digits; Unicode 15).
const EXTRA_DIGITS: &str = "²³¹፩፪፫፬፭፮፯፰፱᧚⁰⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉①②③④⑤⑥⑦⑧⑨⑴⑵⑶⑷⑸⑹⑺⑻⑼⒈⒉⒊⒋⒌⒍⒎⒏⒐⓪⓵⓶⓷⓸⓹⓺⓻⓼⓽⓿❶❷❸❹❺❻❼❽❾➀➁➂➃➄➅➆➇➈➊➋➌➍➎➏➐➑➒𐩀𐩁𐩂𐩃𐹠𐹡𐹢𐹣𐹤𐹥𐹦𐹧𐹨𑁒𑁓𑁔𑁕𑁖𑁗𑁘𑁙𑁚🄀🄁🄂🄃🄄🄅🄆🄇🄈🄉🄊";

fn is_alpha(c: char) -> bool {
    let mut buf = [0u8; 4];
    hit(&ALPHA_RE, c.encode_utf8(&mut buf))
}

fn is_digit(c: char) -> bool {
    if c.is_ascii_digit() {
        return true;
    }
    if c.is_ascii() {
        return false;
    }
    let mut buf = [0u8; 4];
    hit(&DECIMAL_RE, c.encode_utf8(&mut buf)) || EXTRA_DIGITS.contains(c)
}

/// `_is_person_name_column`: a `name`-typed column that is plausibly a PERSON
/// name, not a shared organization / role attribute. The org check wins.
pub fn is_person_name_column(column: &str) -> bool {
    if hit(&ORG_ATTR_COLUMN_RE, column) {
        return false;
    }
    hit(&PERSON_NAME_COLUMN_RE, column)
}

/// `_is_short_code` (#491): a short alphanumeric code column (SKU, part-no).
pub fn is_short_code(c: &FieldColumn) -> bool {
    if !(3.0..=12.0).contains(&c.avg_len) {
        return false;
    }
    if c.cardinality_ratio < 0.3 {
        return false;
    }
    if c.col_type != "string" && c.col_type != "identifier" {
        return false;
    }
    let samples: Vec<&String> = c.sample_values.iter().filter(|s| !s.is_empty()).collect();
    if samples.is_empty() {
        return false;
    }
    let code_like = samples
        .iter()
        .filter(|s| s.chars().any(is_alpha) && s.chars().any(is_digit))
        .count();
    code_like >= 1.max(samples.len().div_ceil(2))
}

/// `_is_perfect_surrogate`: a row PK (every record carries its own value).
fn is_perfect_surrogate(c: &FieldColumn) -> bool {
    match c.full_cardinality_ratio {
        Some(r) => r >= 1.0,
        None => c.cardinality_ratio >= 1.0,
    }
}

// ---------------------------------------------------------------------------
// decide_fields
// ---------------------------------------------------------------------------

const STRING_SIM_SCORERS: [&str; 6] = [
    "jaro_winkler",
    "levenshtein",
    "token_sort",
    "ensemble",
    "dice",
    "jaccard",
];
const MAX_FUZZY_FIELDS: usize = 5;

/// A fact the host has not answered yet.
enum Missing {
    Pack(&'static str),
    Demote,
    Veto,
}

/// `refine_matchkey_field`. `Err` names a pack the host has to answer first.
fn refine(
    input: &FieldsInput,
    name: &str,
    scorer: &str,
    transforms: &[&str],
    col_type: &str,
) -> Result<(String, Vec<String>), &'static str> {
    let pack =
        |p: &'static str| -> Result<bool, &'static str> { input.packs.get(p).copied().ok_or(p) };
    let mut out_scorer = scorer.to_string();
    let mut out: Vec<String> = transforms.iter().map(|s| s.to_string()).collect();

    if STRING_SIM_SCORERS.contains(&scorer) && (col_type == "name" || col_type == "multi_name") {
        if hit(&LAST_NAME_RE, name) && pack("surnames")? {
            out_scorer = "name_freq_weighted_jw".into();
        } else if hit(&FIRST_NAME_RE, name) && pack("given_names")? {
            out_scorer = "given_name_aliased_jw".into();
        }
    }
    let prepend = |out: &mut Vec<String>, t: &str| {
        if !out.iter().any(|x| x == t) {
            out.insert(0, t.to_string());
        }
    };
    if matches!(col_type, "name" | "multi_name" | "description" | "string")
        && hit(&COMPANY_NAME_RE, name)
        && pack("business")?
    {
        prepend(&mut out, "legal_form_strip");
    }
    if matches!(col_type, "address" | "string") && hit(&ADDRESS_RE, name) && pack("addresses")? {
        prepend(&mut out, "address_normalize");
    }
    if matches!(
        col_type,
        "identifier" | "numeric" | "string" | "description"
    ) && hit(&INDUSTRY_RE, name)
        && pack("industries")?
    {
        prepend(&mut out, "naics_normalize");
    }
    Ok((out_scorer, out))
}

enum Verdict {
    Exact(ExactField),
    Weighted(WeightedField),
    Description(WeightedField),
    Skip(Option<SkippedExact>),
    DemotedWeighted(DemotedWeighted),
}

/// One column through the `build_matchkeys` loop body.
fn decide_column(input: &FieldsInput, c: &FieldColumn) -> Result<Verdict, Missing> {
    let ct = c.col_type.as_str();
    if matches!(ct, "numeric" | "date" | "year") {
        return Ok(Verdict::Skip(None));
    }
    let lc_strip = || vec!["lowercase".to_string(), "strip".to_string()];
    if ct == "description" {
        return Ok(Verdict::Description(WeightedField {
            field: Some(c.name.clone()),
            columns: None,
            scorer: "token_sort".into(),
            weight: 1.5,
            transforms: lc_strip(),
            tf: false,
        }));
    }
    if ct == "multi_name" {
        return Ok(Verdict::Weighted(WeightedField {
            field: Some(c.name.clone()),
            columns: None,
            scorer: "token_sort".into(),
            weight: 1.0,
            transforms: lc_strip(),
            tf: false,
        }));
    }
    let Some((base_scorer, weight, base_transforms)) = scorer_map(ct) else {
        return Ok(Verdict::Skip(None));
    };
    let (mut scorer, transforms) =
        refine(input, &c.name, base_scorer, base_transforms, ct).map_err(Missing::Pack)?;

    if (scorer == "token_sort" || scorer == "ensemble") && is_short_code(c) {
        scorer = "qgram".into();
    }
    if input.knobs.noise_aware_scorers
        && (ct == "address" || ct == "string")
        && scorer == "token_sort"
    {
        scorer = input.knobs.noise_aware_target.clone();
    }
    let exact = scorer == "exact";
    let skip = |kind: &str, reason: String| {
        Ok(Verdict::Skip(Some(SkippedExact {
            column: c.name.clone(),
            kind: kind.to_string(),
            reason,
        })))
    };

    if exact {
        match input.demote.get(&c.name) {
            None => return Err(Missing::Demote),
            Some(true) => {
                return skip(
                    "group_attribute",
                    "group-attribute: the different people sharing its value do not \
                     co-agree on the person name -- a shared group/list/facility \
                     value, not an identity claim"
                        .into(),
                )
            }
            Some(false) => {}
        }
    }
    if input.multi_source && exact && ct == "phone" {
        return skip(
            "multi_source_phone",
            "multi-source: phone is a blocking signal, not an identity claim".into(),
        );
    }
    if exact && (ct == "zip" || ct == "geo") {
        return skip(
            "blocking_signal",
            format!("col_type={ct} is a blocking signal, not an identity claim"),
        );
    }
    let floor = exact_matchkey_floor(ct);
    if exact && c.cardinality_ratio > 0.0 && c.cardinality_ratio < floor {
        return skip(
            "cardinality_floor",
            format!(
                "cardinality_ratio={} < {} (col_type={ct}) -- lacks identifier-level uniqueness",
                fixed(c.cardinality_ratio, 4),
                fixed(floor, 2),
            ),
        );
    }
    if exact && is_perfect_surrogate(c) {
        let measured = match c.full_cardinality_ratio {
            Some(r) => format!("full-frame cardinality_ratio={}", fixed(r, 4)),
            None => format!(
                "sampled cardinality_ratio={}",
                fixed(c.cardinality_ratio, 4)
            ),
        };
        return skip(
            "surrogate",
            format!(
                "{measured} >= 1.0 -- perfectly-unique surrogate key, no shared identity to match"
            ),
        );
    }
    if exact {
        match input.veto.get(&c.name) {
            None => return Err(Missing::Veto),
            Some(true) => {
                return skip(
                    "veto",
                    "discriminative-power veto: shared-value records do not co-agree on \
                     identity fields"
                        .into(),
                )
            }
            Some(false) => {}
        }
    }
    if input.multi_source
        && !exact
        && ct == "name"
        && c.cardinality_ratio > 0.0
        && c.cardinality_ratio < 0.5
        && !is_person_name_column(&c.name)
    {
        return Ok(Verdict::DemotedWeighted(DemotedWeighted {
            column: c.name.clone(),
            cardinality_ratio: c.cardinality_ratio,
        }));
    }
    if exact {
        return Ok(Verdict::Exact(ExactField {
            field: c.name.clone(),
            transforms,
        }));
    }
    let tf = scorer == "name_freq_weighted_jw" && input.knobs.tf_name_weighting;
    Ok(Verdict::Weighted(WeightedField {
        field: Some(c.name.clone()),
        columns: None,
        scorer,
        weight,
        transforms,
        tf,
    }))
}

fn person_name_basket(input: &FieldsInput) -> Vec<String> {
    input
        .columns
        .iter()
        .filter(|c| {
            (c.col_type == "name" || c.col_type == "multi_name") && is_person_name_column(&c.name)
        })
        .map(|c| c.name.clone())
        .collect()
}

/// The field decisions of `build_matchkeys`.
pub fn decide_fields(input: &FieldsInput) -> FieldsOutput {
    let mut need_packs: Vec<String> = Vec::new();
    let mut need_demote: Vec<DemoteNeed> = Vec::new();
    let mut need_veto: Vec<String> = Vec::new();

    let mut exact = Vec::new();
    let mut weighted: Vec<WeightedField> = Vec::new();
    let mut description: Vec<String> = Vec::new();
    let mut skipped = Vec::new();
    let mut demoted = Vec::new();

    for c in &input.columns {
        match decide_column(input, c) {
            Err(Missing::Pack(p)) => {
                if !need_packs.iter().any(|x| x == p) {
                    need_packs.push(p.to_string());
                }
            }
            Err(Missing::Demote) => {
                if !need_demote.iter().any(|d| d.column == c.name) {
                    need_demote.push(DemoteNeed {
                        column: c.name.clone(),
                        col_type: c.col_type.clone(),
                        is_person_name: is_person_name_column(&c.name),
                    });
                }
            }
            Err(Missing::Veto) => {
                if !need_veto.contains(&c.name) {
                    need_veto.push(c.name.clone());
                }
            }
            Ok(Verdict::Exact(f)) => exact.push(f),
            Ok(Verdict::Weighted(f)) => weighted.push(f),
            Ok(Verdict::Description(f)) => {
                weighted.push(f);
                description.push(c.name.clone());
            }
            Ok(Verdict::Skip(Some(s))) => skipped.push(s),
            Ok(Verdict::Skip(None)) => {}
            Ok(Verdict::DemotedWeighted(d)) => demoted.push(d),
        }
    }
    let basket = person_name_basket(input);
    if !(need_packs.is_empty() && need_demote.is_empty() && need_veto.is_empty()) {
        return FieldsOutput::Need {
            packs: need_packs,
            demote: need_demote,
            veto: need_veto,
            person_name_basket: basket,
        };
    }

    let exact_eligible: Vec<String> = input
        .columns
        .iter()
        .filter(|c| !matches!(c.col_type.as_str(), "numeric" | "date" | "description"))
        .filter(|c| scorer_map(&c.col_type).is_some_and(|(s, _, _)| s == "exact"))
        .map(|c| c.name.clone())
        .collect();

    if !description.is_empty() {
        weighted.push(WeightedField {
            field: None,
            columns: Some(description),
            scorer: "record_embedding".into(),
            weight: 1.0,
            transforms: Vec::new(),
            tf: false,
        });
    }

    // Profile lookup by name; a repeated name resolves to the last profile, as
    // Python's `{p.name: p for p in profiles}` does.
    let mut lookup: BTreeMap<&str, &FieldColumn> = BTreeMap::new();
    for c in &input.columns {
        lookup.insert(c.name.as_str(), c);
    }

    let mut truncation = None;
    if weighted.len() > MAX_FUZZY_FIELDS {
        let utility = |f: &WeightedField| -> f64 {
            match f.field.as_deref().and_then(|n| lookup.get(n)) {
                Some(p) => p.cardinality_ratio * (1.0 - p.null_rate) * (p.avg_len / 20.0).min(1.0),
                None => f.weight,
            }
        };
        let before = weighted.len();
        // Stable descending sort: ties keep their order (Python's
        // `sort(reverse=True)` is stable too).
        let mut keyed: Vec<(f64, WeightedField)> =
            weighted.into_iter().map(|f| (utility(&f), f)).collect();
        keyed.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
        weighted = keyed.into_iter().map(|(_, f)| f).collect();
        let dropped: Vec<String> = weighted[MAX_FUZZY_FIELDS..]
            .iter()
            .filter_map(|f| f.field.clone())
            .collect();
        weighted.truncate(MAX_FUZZY_FIELDS);
        truncation = Some(Truncation {
            before,
            kept: MAX_FUZZY_FIELDS,
            dropped,
        });
    }

    // Confidence-gated weight cap, AFTER truncation (the order matters: the
    // cap must not skew the utility ranking).
    for f in &mut weighted {
        let Some(name) = f.field.as_deref() else {
            continue;
        };
        if let Some(p) = lookup.get(name) {
            if p.confidence < 0.5 && f.weight > 0.3 {
                f.weight = 0.3;
            }
        }
    }

    FieldsOutput::Decided {
        exact,
        weighted,
        skipped_exact: skipped,
        demoted_weighted: demoted,
        exact_eligible,
        truncation,
        person_name_basket: basket,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn col(name: &str, ct: &str, card: f64) -> FieldColumn {
        FieldColumn {
            name: name.into(),
            col_type: ct.into(),
            confidence: 0.9,
            cardinality_ratio: card,
            avg_len: 8.0,
            ..Default::default()
        }
    }

    #[test]
    fn asks_for_what_it_reaches_then_decides() {
        let mut input = FieldsInput {
            columns: vec![
                col("last_name", "name", 0.4),
                col("email", "email", 0.9),
                col("zip", "zip", 0.1),
            ],
            ..Default::default()
        };
        let FieldsOutput::Need {
            packs,
            demote,
            veto,
            ..
        } = decide_fields(&input)
        else {
            panic!("expected a need");
        };
        assert_eq!(packs, vec!["surnames"]);
        assert_eq!(
            demote.iter().map(|d| d.column.as_str()).collect::<Vec<_>>(),
            ["email", "zip"]
        );
        assert!(veto.is_empty());
        input.packs.insert("surnames".into(), true);
        input.demote.insert("email".into(), false);
        input.demote.insert("zip".into(), false);
        let FieldsOutput::Need { veto, .. } = decide_fields(&input) else {
            panic!("expected the veto need");
        };
        assert_eq!(veto, vec!["email"]);
        input.veto.insert("email".into(), false);
        let FieldsOutput::Decided {
            exact,
            weighted,
            skipped_exact,
            ..
        } = decide_fields(&input)
        else {
            panic!("expected a decision");
        };
        assert_eq!(exact.len(), 1);
        assert_eq!(weighted[0].scorer, "name_freq_weighted_jw");
        assert!(weighted[0].tf);
        assert_eq!(skipped_exact[0].kind, "blocking_signal");
    }

    #[test]
    fn short_codes_and_digits() {
        let mut c = col("sku", "string", 0.9);
        c.sample_values = vec!["AB12".into(), "XY9".into(), "".into(), "zz".into()];
        assert!(is_short_code(&c));
        c.sample_values = vec!["A²".into()];
        assert!(is_short_code(&c));
        c.sample_values = vec!["abc".into()];
        assert!(!is_short_code(&c));
    }

    #[test]
    fn person_name_columns() {
        assert!(is_person_name_column("first_name"));
        assert!(!is_person_name_column("company_name"));
        assert!(!is_person_name_column("job_title"));
        assert!(!is_person_name_column("zip"));
    }
}
