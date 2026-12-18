//! Domain feature extraction: the `__`-prefixed columns auto-config and the
//! pipeline's domain step derive from a product or bibliographic text column.
//!
//! The one owner of the per-row extraction Python's `goldenmatch/core/domain.py`
//! runs (`extract_product_features` + `normalize_model`, `extract_software_features`,
//! `extract_biblio_features`, `_detect_product_subdomain`). Python reaches it through
//! the native `domain_extract_columns` / `domain_detect_product_subdomain` symbols,
//! TS through score-wasm (default-on in the batteries entry). Both keep a pure port
//! as the fallback, pinned to the same Python-emitted golden vectors
//! (`tests/golden/domain_extract.json`).
//!
//! Detection (which domain, which text column, the column-name subdomain) and the
//! matchkey decision stay with the host until migration M10 moves them into
//! autoconfig-core; this module only turns text into columns.
//!
//! ## Python `re` semantics, exactly
//!
//! The patterns are Python's, rewritten so the Rust engine matches what CPython's
//! `re` matches on any `str`, not just ASCII:
//!
//! * `\w` is Python's (`str.isalnum()` or `_`), `[\p{L}\p{N}_]`. The `regex`
//!   crate's `\w` also admits combining marks and connector punctuation and
//!   leaves out `No` digits such as `²`, so `\b` is spelled as a lookaround over
//!   that class (hence `fancy-regex`).
//! * `\s` and `str.split()` / `str.strip()` use Python's whitespace (`str.isspace()`),
//!   which adds `\x1c`-`\x1f` to Unicode White_Space.
//! * `\d` is Unicode `Nd` in both engines.
//! * `re.IGNORECASE` folds `i` with dotless `ı` and dotted `İ` (CPython's simple
//!   lowercase plus its `_equivalences` table); simple case folding does not, so
//!   each `i` in a case-insensitive pattern is the class `[iı\u{130}]`. The other
//!   CPython equivalence that touches ASCII (`s` / `ſ`) and the Kelvin sign are
//!   in simple case folding already.
//! * `str.lower()` / `str.upper()` are full case mappings, as are Rust's
//!   `to_lowercase` / `to_uppercase`; lengths count code points.
//!
//! Unicode tables can differ by version between CPython and the `regex` crate on
//! characters assigned after Unicode 15; nothing else is known to differ.

use regex_automata::meta::Regex as MetaRegex;
use std::sync::OnceLock;

/// Python's `\w`.
const W: &str = r"[\p{L}\p{N}_]";
/// Python's `\s` (`str.isspace()`).
const PS: &str = r"[\s\x1c-\x1f]";
/// Python's `\S`.
const PNS: &str = r"[^\s\x1c-\x1f]";

/// Python `str.isspace()`.
#[inline]
pub fn py_isspace(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Python `str.strip()` with no argument.
#[inline]
pub fn py_strip(s: &str) -> &str {
    s.trim_matches(py_isspace)
}

/// Python `str.split()` with no argument.
pub fn py_split(s: &str) -> impl Iterator<Item = &str> {
    s.split(py_isspace).filter(|w| !w.is_empty())
}

/// Expand a pattern template into a `fancy-regex` pattern with Python semantics.
///
/// Template tokens: `<b` a `\b` before a word character (so `(?<!W)`), `b>` a
/// `\b` after one (`(?!W)`), `<b>` a general `\b`, `\s` / `\S` / `\w` Python's
/// classes. With `ignore_case`, every literal `i` becomes `[iı\u{130}]` (the
/// templates hold no `i` inside an escape) and `(?i)` is prepended.
fn py_pattern(template: &str, ignore_case: bool) -> String {
    let mut body = template.to_string();
    if ignore_case {
        body = body.replace('i', "[i\u{131}\u{130}]");
    }
    let general_b = format!("(?:(?<={W})(?!{W})|(?<!{W})(?={W}))");
    body = body
        .replace("<b>", &general_b)
        .replace("<b", &format!("(?<!{W})"))
        .replace("b>", &format!("(?!{W})"))
        .replace(r"\s", PS)
        .replace(r"\S", PNS)
        .replace(r"\w", W);
    if ignore_case {
        format!("(?i){body}")
    } else {
        body
    }
}

/// A Python pattern: the exact `fancy-regex` form, plus a prefilter.
///
/// fancy-regex runs a pattern holding a lookaround in its backtracking VM from
/// every start position, which on wasm was several times slower than V8 running
/// the same pattern in the pure-TS port. Deleting the boundary lookarounds gives
/// a pattern whose language is a SUPERSET: an exact match starting at `p` implies
/// a relaxed match starting at `p`. The relaxed form runs on the `regex-automata`
/// meta engine (lazy DFA, already linked by fancy-regex), so a relaxed miss
/// proves an exact miss, and the leftmost relaxed match at or after `pos` bounds
/// where the leftmost exact one can start. The exact search starts there (it
/// still sees the text before that point for its lookbehind), so the output is
/// identical by construction; the golden vectors pin it.
struct Regex {
    exact: fancy_regex::Regex,
    pre: Option<MetaRegex>,
}

impl Regex {
    /// The leftmost exact match starting at or after `pos`.
    fn captures_at<'t>(&self, text: &'t str, pos: usize) -> Option<fancy_regex::Captures<'t, str>> {
        let from = match &self.pre {
            Some(pre) => pre
                .find(regex_automata::Input::new(text).range(pos..))?
                .start(),
            None => pos,
        };
        self.exact.captures_from_pos(text, from).ok().flatten()
    }

    fn captures<'t>(&self, text: &'t str) -> Option<fancy_regex::Captures<'t, str>> {
        self.captures_at(text, 0)
    }

    fn find<'t>(&self, text: &'t str) -> Option<fancy_regex::Match<'t>> {
        self.captures_at(text, 0).and_then(|c| c.get(0))
    }

    fn is_match(&self, text: &str) -> bool {
        self.find(text).is_some()
    }

    /// `re.sub(pattern, rep, text)` for a pattern that never matches empty; each
    /// search after a replacement starts at the next relaxed candidate.
    fn replace_all(&self, text: &str, rep: &str) -> String {
        if self.pre.is_none() {
            return self.exact.replace_all(text, rep).into_owned();
        }
        let mut out = String::new();
        let mut last = 0;
        while last <= text.len() {
            let Some(m) = self.captures_at(text, last).and_then(|c| c.get(0)) else {
                break;
            };
            out.push_str(&text[last..m.start()]);
            out.push_str(rep);
            last = m.end();
        }
        if out.is_empty() {
            return text.to_string();
        }
        out.push_str(&text[last..]);
        out
    }
}

fn compile(template: &str, ignore_case: bool) -> Regex {
    let pat = py_pattern(template, ignore_case);
    let exact = fancy_regex::Regex::new(&pat)
        .unwrap_or_else(|e| panic!("domain pattern {template:?}: {e}"));
    // Only lookaround patterns run in the VM; the rest fancy-regex already
    // hands to regex-automata whole.
    let pre = (template.contains("<b") || template.contains("b>")).then(|| {
        let relaxed = template
            .replace("<b>", "")
            .replace("<b", "")
            .replace("b>", "");
        let rp = py_pattern(&relaxed, ignore_case);
        MetaRegex::new(&rp).unwrap_or_else(|e| panic!("domain prefilter {template:?}: {e}"))
    });
    Regex { exact, pre }
}

struct Patterns {
    model_number: Regex,
    sku: Regex,
    brand_prefix: Regex,
    specs: Vec<(&'static str, Regex)>,
    color: Regex,
    sw_version: Regex,
    sw_edition: Regex,
    sw_platform: Regex,
    sw_part_number: Regex,
    sw_upgrade: Regex,
    paren: Regex,
    non_word_space: Regex,
    year: Regex,
    doi: Regex,
}

fn patterns() -> &'static Patterns {
    static P: OnceLock<Patterns> = OnceLock::new();
    P.get_or_init(|| Patterns {
        // _MODEL_NUMBER = r"\b([A-Z]{1,5}[-]?\d{2,}[A-Z0-9]*(?:[-/]\w+)?)\b"
        model_number: compile(r"<b([A-Z]{1,5}[-]?\d{2,}[A-Z0-9]*(?:[-/]\w+)?)b>", false),
        // _SKU_PATTERN = r"\b(\d{6,}|[A-Z]{2,}\d{4,})\b"
        sku: compile(r"<b(\d{6,}|[A-Z]{2,}\d{4,})b>", false),
        // _BRAND_PREFIXES (IGNORECASE), anchored at the start of the string.
        brand_prefix: compile(
            r"^(Sony|Samsung|LG|Apple|HP|Dell|Canon|Nikon|Panasonic|Philips|Bose|JBL|Logitech|Microsoft|Intel|AMD|Asus|Acer|Lenovo|Toshiba|Epson|Brother|Xerox|Bosch|Makita|DeWalt|Nike|Adidas|Puma|Reebok|Under Armour)b>",
            true,
        ),
        // _SPEC_PATTERNS, in the dict's insertion order (the confidence sum
        // order; the column itself is sorted by key).
        specs: vec![
            ("megapixels", compile(r"(\d+\.?\d*)\s*(?:mega\s*pixel|mp)b>", true)),
            ("storage_gb", compile(r"(\d+)\s*(?:gb|gigabyte)b>", true)),
            ("storage_tb", compile(r"(\d+\.?\d*)\s*(?:tb|terabyte)b>", true)),
            // `(?:inch|in\.|\")\b`: after `in.` or `"` the boundary needs a word
            // character next, after `inch` a non-word one; the general form.
            ("screen_inch", compile(r#"(\d+\.?\d*)\s*(?:inch|in\.|")<b>"#, true)),
            ("ram_gb", compile(r"(\d+)\s*gb\s*(?:ram|ddr|memory)b>", true)),
            ("watts", compile(r"(\d+)\s*(?:watt|w)b>", true)),
            ("speed_ghz", compile(r"(\d+\.?\d*)\s*ghzb>", true)),
        ],
        color: compile(
            r"<b(black|white|silver|gold|red|blue|green|pink|gray|grey|purple|orange|yellow|brown|navy|titanium|graphite|midnight|space\s*gray|rose\s*gold)b>",
            true,
        ),
        sw_version: compile(
            r"<b(?:v\.?\s*)?(\d+(?:\.\d+)+)b>|<b((?:cs|cc)\s*\d+)b>|<b(20[0-2]\d)b>",
            true,
        ),
        sw_edition: compile(
            r"<b(professional|pro|standard|enterprise|premium|basic|ultimate|home|personal|academic|student|unlimited|plus|lite|express|starter|essentials?)b>",
            true,
        ),
        sw_platform: compile(
            r"<b(windows?|win|mac(?:intosh)?|linux|unix|osx?|ios|android)b>|<b(win(?:/mac|\\mac))b>|<bfor\s+(pc|mac)b>",
            true,
        ),
        sw_part_number: compile(r"<b(\d{5,})b>", false),
        sw_upgrade: compile(r"<b(upgrade|upg|update)b>", true),
        paren: compile(r"\([^)]*\)", false),
        non_word_space: compile(r"[^\w\s]", false),
        // _YEAR_PATTERN = r"\b(19|20)\d{2}\b"
        year: compile(r"<b(19|20)\d{2}b>", false),
        // _DOI_PATTERN = r"10\.\d{4,}/\S+"
        doi: compile(r"10\.\d{4,}/\S+", false),
    })
}

/// First match's capture `group` (`re.search(...).group(n)`); `None` when the
/// pattern does not match or the group did not participate.
fn search_group<'t>(re: &Regex, text: &'t str, group: usize) -> Option<&'t str> {
    // The patterns are linear (no backreferences, single-char lookarounds), so
    // the backtracking limit is never reached; a failure reads as no match.
    re.captures(text)
        .and_then(|c| c.get(group).map(|m| m.as_str()))
}

/// `(m.group(1) or m.group(2) or m.group(3) or "")` of the first match.
fn search_first_group<'t>(re: &Regex, text: &'t str, groups: usize) -> Option<&'t str> {
    re.captures(text).map(|c| {
        (1..=groups)
            .find_map(|g| c.get(g).map(|m| m.as_str()).filter(|s| !s.is_empty()))
            .unwrap_or("")
    })
}

fn is_match(re: &Regex, text: &str) -> bool {
    re.is_match(text)
}

/// `re.sub(pattern, " ", text)`. None of the patterns matches the empty string.
fn sub_space(re: &Regex, text: &str) -> String {
    re.replace_all(text, " ")
}

// ── Product (electronics) ─────────────────────────────────────────────────

/// Python `ExtractionResult` (minus `parenthetical`, which no column reads).
#[derive(Debug, Clone, PartialEq, Default)]
pub struct ProductFeatures {
    pub brand: Option<String>,
    pub model: Option<String>,
    pub sku: Option<String>,
    pub color: Option<String>,
    /// `(name, value)` in `_SPEC_PATTERNS` order.
    pub specs: Vec<(&'static str, String)>,
    pub confidence: f64,
}

/// Python `extract_product_features`.
pub fn extract_product_features(text: &str) -> ProductFeatures {
    let mut r = ProductFeatures::default();
    if text.is_empty() || py_strip(text).is_empty() {
        return r;
    }
    let p = patterns();
    let mut signals = 0.0_f64;
    let total_possible = 4.0_f64;

    if let Some(b) = search_group(&p.brand_prefix, text, 1) {
        r.brand = Some(py_strip(b).to_string());
        signals += 1.0;
    }
    if let Some(m) = search_group(&p.model_number, text, 1) {
        r.model = Some(py_strip(m).to_string());
        signals += 1.0;
    }
    if r.model.is_none() {
        if let Some(s) = search_group(&p.sku, text, 1) {
            r.sku = Some(py_strip(s).to_string());
            signals += 0.5;
        }
    }
    if let Some(c) = search_group(&p.color, text, 1) {
        r.color = Some(py_strip(c).to_lowercase());
        signals += 0.5;
    }
    for (name, re) in &p.specs {
        if let Some(v) = search_group(re, text, 1) {
            r.specs.push((name, v.to_string()));
            signals += 0.5;
        }
    }
    r.confidence = (signals / total_possible).min(1.0);
    r
}

/// Python `normalize_model`: uppercase, drop `-` / space / `/`, strip one region
/// suffix, then one color suffix when at least 4 characters remain.
pub fn normalize_model(model: &str) -> Option<String> {
    if model.is_empty() {
        return None;
    }
    let mut n: String = model
        .to_uppercase()
        .chars()
        .filter(|&c| c != '-' && c != ' ' && c != '/')
        .collect();
    // `re.sub(r"(NA|US|EU|UK|CA|AU|JP)$", "", n)`: the value never holds a
    // newline, so `$` is the end of the string and at most one suffix goes.
    const REGION: [&str; 7] = ["NA", "US", "EU", "UK", "CA", "AU", "JP"];
    if let Some(sfx) = REGION.iter().find(|s| n.ends_with(*s)) {
        n.truncate(n.len() - sfx.len());
    }
    const COLOR: [&str; 10] = ["BK", "WH", "BF", "WF", "SL", "GR", "BL", "RD", "GD", "SV"];
    if let Some(sfx) = COLOR.iter().find(|s| n.ends_with(*s)) {
        let stripped = &n[..n.len() - sfx.len()];
        if stripped.chars().count() >= 4 {
            n = stripped.to_string();
        }
    }
    Some(n)
}

// ── Software ──────────────────────────────────────────────────────────────

/// Python `SoftwareExtractionResult`.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct SoftwareFeatures {
    pub name_normalized: Option<String>,
    pub version: Option<String>,
    pub edition: Option<String>,
    pub platform: Option<String>,
    pub part_number: Option<String>,
    pub is_upgrade: bool,
    pub confidence: f64,
}

const SW_STOP_WORDS: [&str; 30] = [
    "the", "a", "an", "for", "and", "or", "with", "by", "from", "to", "in", "of", "-", "inc",
    "inc.", "llc", "corp", "software", "edition", "version", "ver", "cd", "dvd", "rom", "cd-rom",
    "dvd-rom", "jewel", "case", "package", "complete",
];
const SW_STOP_WORDS_TAIL: [&str; 2] = ["license", "media"];

fn is_sw_stop_word(w: &str) -> bool {
    SW_STOP_WORDS.contains(&w) || SW_STOP_WORDS_TAIL.contains(&w)
}

/// Python `extract_software_features`. The confidence sums in Python's order
/// (1, 0.5, 0.3, 0.5, 0.2, 1), so the float result is the same bits.
pub fn extract_software_features(text: &str) -> SoftwareFeatures {
    let mut r = SoftwareFeatures::default();
    if text.is_empty() || py_strip(text).is_empty() {
        return r;
    }
    let p = patterns();
    let text_lower = py_strip(&text.to_lowercase()).to_string();
    let mut signals = 0.0_f64;
    let total_possible = 3.0_f64;

    if let Some(v) = search_first_group(&p.sw_version, text, 3) {
        r.version = Some(py_strip(v).to_lowercase());
        signals += 1.0;
    }
    if let Some(e) = search_group(&p.sw_edition, text, 1) {
        let e = py_strip(e).to_lowercase();
        r.edition = Some(if e == "professional" {
            "pro".to_string()
        } else {
            e
        });
        signals += 0.5;
    }
    if let Some(pl) = search_first_group(&p.sw_platform, text, 3) {
        let pl = py_strip(pl).to_lowercase();
        r.platform = Some(if pl.starts_with("win") {
            "win".to_string()
        } else {
            pl
        });
        signals += 0.3;
    }
    if let Some(pn) = search_group(&p.sw_part_number, text, 1) {
        r.part_number = Some(pn.to_string());
        signals += 0.5;
    }
    if is_match(&p.sw_upgrade, text) {
        r.is_upgrade = true;
        signals += 0.2;
    }

    let mut name = text_lower;
    for re in [
        &p.sw_version,
        &p.sw_edition,
        &p.sw_platform,
        &p.sw_part_number,
        &p.sw_upgrade,
    ] {
        name = sub_space(re, &name);
    }
    name = sub_space(&p.paren, &name);
    name = sub_space(&p.non_word_space, &name);
    let words: Vec<&str> = py_split(&name)
        .filter(|w| !is_sw_stop_word(w) && w.chars().count() > 1)
        .collect();
    if !words.is_empty() {
        let joined = words.join(" ");
        r.name_normalized = Some(py_strip(&joined).to_string());
    }
    if let Some(n) = &r.name_normalized {
        if n.chars().count() >= 3 {
            signals += 1.0;
        }
    }
    r.confidence = (signals / total_possible).min(1.0);
    r
}

// ── Bibliographic ─────────────────────────────────────────────────────────

/// Python `extract_biblio_features`.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct BiblioFeatures {
    pub year: Option<String>,
    pub doi: Option<String>,
    pub title_key: Option<String>,
}

const BIBLIO_SKIP: [&str; 10] = [
    "the", "a", "an", "on", "in", "of", "for", "and", "to", "with",
];

/// The first word of `text.lower().split()` that is not an article and is
/// longer than two characters.
pub fn biblio_title_key(text: &str) -> Option<String> {
    let lower = text.to_lowercase();
    let key = py_split(&lower)
        .find(|w| !BIBLIO_SKIP.contains(w) && w.chars().count() > 2)
        .map(str::to_string);
    key
}

pub fn extract_biblio_features(text: &str) -> BiblioFeatures {
    let p = patterns();
    let year = p.year.find(text).map(|m| m.as_str().to_string());
    let doi = p.doi.find(text).map(|m| m.as_str().to_string());
    BiblioFeatures {
        year,
        doi,
        title_key: biblio_title_key(text),
    }
}

// ── Product subdomain from the data ───────────────────────────────────────

const SW_WORDS: [&str; 9] = [
    "software",
    "license",
    "edition",
    "upgrade",
    "upg",
    "cd-rom",
    "dvd-rom",
    "download",
    "subscription",
];
const HW_WORDS: [&str; 9] = [
    "megapixel",
    "mp",
    "ghz",
    "mhz",
    "watt",
    "inch",
    "battery",
    "wireless",
    "bluetooth",
];

/// Python `_detect_product_subdomain` over the sample it reads (the first
/// `min(200, height)` values of the text column, each `str(v or "")`):
/// `"software"` when the software signals outweigh the electronics ones.
pub fn detect_product_subdomain<S: AsRef<str>>(sample: &[S]) -> &'static str {
    let p = patterns();
    let mut sw = 0.0_f64;
    let mut hw = 0.0_f64;
    for t in sample {
        let text = t.as_ref().to_lowercase();
        if SW_WORDS.iter().any(|w| text.contains(w)) {
            sw += 1.0;
        }
        if is_match(&p.sw_version, &text) {
            sw += 0.5;
        }
        if is_match(&p.model_number, &text.to_uppercase()) {
            hw += 1.0;
        }
        if HW_WORDS.iter().any(|w| text.contains(w)) {
            hw += 1.0;
        }
    }
    if sw > hw {
        "software"
    } else {
        "electronics"
    }
}

// ── Column-level extraction ───────────────────────────────────────────────

/// Which extractor `extract_features` runs (the host resolves domain + subdomain).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DomainKind {
    Electronics,
    Software,
    Bibliographic,
}

impl DomainKind {
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "electronics" => Some(Self::Electronics),
            "software" => Some(Self::Software),
            "bibliographic" => Some(Self::Bibliographic),
            _ => None,
        }
    }

    /// The string columns, in the order Python attaches them.
    pub fn text_columns(self) -> &'static [&'static str] {
        match self {
            Self::Electronics => &[
                "__brand__",
                "__model__",
                "__model_norm__",
                "__color__",
                "__specs__",
            ],
            Self::Software => &[
                "__sw_name__",
                "__sw_version__",
                "__sw_edition__",
                "__sw_platform__",
                "__sw_part_num__",
            ],
            Self::Bibliographic => &["__title_key__"],
        }
    }

    /// Whether `__extract_confidence__` (float64) follows the string columns.
    pub fn has_confidence(self) -> bool {
        !matches!(self, Self::Bibliographic)
    }
}

/// The derived columns for one text column: `text[i]` is row `i`'s
/// `str(v or "")`. String values are never empty, so a host may encode null
/// as the empty string.
#[derive(Debug, Clone, PartialEq)]
pub struct DomainColumns {
    pub kind: DomainKind,
    /// One vector per `kind.text_columns()` entry.
    pub text: Vec<Vec<Option<String>>>,
    /// `__extract_confidence__`, absent for bibliographic.
    pub confidence: Option<Vec<f64>>,
}

/// Row-level extraction into `out` (one slot per string column) and the confidence.
fn extract_row(kind: DomainKind, text: &str, out: &mut [Option<String>]) -> f64 {
    match kind {
        DomainKind::Electronics => {
            let r = extract_product_features(text);
            let model = r.model.or(r.sku);
            out[0] = r.brand.map(|b| py_strip(&b.to_uppercase()).to_string());
            out[2] = model.as_deref().and_then(normalize_model);
            out[1] = model;
            out[3] = r.color;
            out[4] = if r.specs.is_empty() {
                None
            } else {
                let mut parts: Vec<String> =
                    r.specs.iter().map(|(k, v)| format!("{k}:{v}")).collect();
                parts.sort();
                Some(parts.join("|"))
            };
            r.confidence
        }
        DomainKind::Software => {
            let r = extract_software_features(text);
            out[0] = r.name_normalized;
            out[1] = r.version;
            out[2] = r.edition;
            out[3] = r.platform;
            out[4] = r.part_number;
            r.confidence
        }
        DomainKind::Bibliographic => {
            out[0] = biblio_title_key(text);
            0.0
        }
    }
}

/// Extract every derived column for `texts` (Python `_extract_*_features_df`).
pub fn extract_domain_columns<S: AsRef<str>>(kind: DomainKind, texts: &[S]) -> DomainColumns {
    let ncols = kind.text_columns().len();
    let mut text: Vec<Vec<Option<String>>> = (0..ncols)
        .map(|_| Vec::with_capacity(texts.len()))
        .collect();
    let mut confidence = kind
        .has_confidence()
        .then(|| Vec::with_capacity(texts.len()));
    let mut row = vec![None; ncols];
    for t in texts {
        let c = extract_row(kind, t.as_ref(), &mut row);
        for (col, slot) in text.iter_mut().zip(row.iter_mut()) {
            col.push(slot.take());
        }
        if let Some(conf) = confidence.as_mut() {
            conf.push(c);
        }
    }
    DomainColumns {
        kind,
        text,
        confidence,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_word_boundary_not_regex_crate() {
        // A combining mark is not \w in Python, so `Sony` ends at a boundary.
        assert_eq!(
            extract_product_features("Sony\u{301} TV").brand.as_deref(),
            Some("Sony")
        );
        // `²` (No) is \w in Python: no boundary after `16GB`.
        assert!(extract_product_features("16gb\u{b2} x").specs.is_empty());
    }

    #[test]
    fn ignorecase_folds_dotted_and_dotless_i() {
        assert_eq!(
            extract_product_features("P\u{130}NK case").color.as_deref(),
            Some("pi\u{307}nk")
        );
        assert_eq!(
            extract_product_features("p\u{131}nk case").color.as_deref(),
            Some("p\u{131}nk")
        );
    }

    #[test]
    fn python_whitespace_includes_info_separators() {
        assert_eq!(
            biblio_title_key("on\u{1f}learning"),
            Some("learning".to_string())
        );
        assert_eq!(
            biblio_title_key("on\u{feff}learning"),
            Some("on\u{feff}learning".to_string())
        );
    }

    #[test]
    fn normalize_model_matches_docstring() {
        assert_eq!(normalize_model("CL-51").as_deref(), Some("CL51"));
        assert_eq!(normalize_model("GS105NA").as_deref(), Some("GS105"));
        assert_eq!(normalize_model("KX-TG6700B").as_deref(), Some("KXTG6700B"));
        assert_eq!(normalize_model(""), None);
    }

    #[test]
    fn software_confidence_sums_in_python_order() {
        let r = extract_software_features("Photoshop 6.5 Win");
        assert_eq!(r.confidence, ((1.0_f64 + 0.3) + 1.0) / 3.0);
        assert_eq!(r.name_normalized.as_deref(), Some("photoshop"));
    }
}
