//! `legal_form_strip` and `address_normalize`: the reference-data matchkey
//! transforms, byte-identical to `goldenmatch.refdata.business.strip_legal_form`
//! and `goldenmatch.refdata.addresses.normalize_address`.
//!
//! This is their one semantic owner (decision AC-4,
//! `docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md`).
//! Python reaches it through the native wheel (`refdata_transform[_batch]`), TS
//! through score-wasm; the pure-Python and pure-TS copies are fallbacks held to
//! `tests/fixtures/refdata_transforms_golden.json`, which the PURE PYTHON code
//! generates (`packages/python/goldenmatch/scripts/emit_refdata_transforms.py`).
//!
//! The data is embedded (`refdata_data.rs`, generated from the JSON files that
//! ship in the goldenmatch wheel), so the transforms are always available here.
//!
//! No `regex`: the Python patterns are small and anchored, and hand-rolling them
//! is what makes the Python semantics explicit instead of inherited from an
//! engine that differs on `\s`, `\w`, `\d` and case folding. Where the
//! Python reading is subtle it is spelled out below:
//!
//! - `\s` is [`is_py_space`] (Python counts `U+001C..U+001F`).
//! - `\w` is general category L or N, plus `_` (Python's `str.isalnum()`), and
//!   `\d` is category Nd: both from generated tables, since Rust's
//!   `is_alphanumeric` also admits Other_Alphabetic marks and `is_numeric`
//!   admits Nl/No.
//! - `re.IGNORECASE` against an ASCII letter matches its two cases, plus the
//!   four non-ASCII code points Python folds onto ASCII: `İ` and `ı` onto `i`,
//!   `ſ` onto `s`, the Kelvin sign onto `k`.

use crate::refdata_data::{
    ADDRESS_CANONICAL, LEGAL_FORM_VARIANTS, PY_DECIMAL_RANGES, PY_WORD_RANGES,
};
use crate::{is_py_space, normalize_whitespace, py_strip};

fn in_ranges(c: char, ranges: &[(u32, u32)]) -> bool {
    let cp = c as u32;
    ranges
        .binary_search_by(|&(lo, hi)| {
            if hi < cp {
                std::cmp::Ordering::Less
            } else if lo > cp {
                std::cmp::Ordering::Greater
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_ok()
}

/// Python's `\w` on `str`.
fn is_py_word(c: char) -> bool {
    c == '_'
        || (c.is_ascii() && c.is_ascii_alphanumeric())
        || (!c.is_ascii() && in_ranges(c, PY_WORD_RANGES))
}

/// Python's `\d` on `str` (category Nd).
fn is_py_decimal(c: char) -> bool {
    c.is_ascii_digit() || (!c.is_ascii() && in_ranges(c, PY_DECIMAL_RANGES))
}

/// Does input char `c` match pattern char `p` under Python's `re.IGNORECASE`?
/// `p` is ASCII (every pattern char here is).
fn ic_eq(c: char, p: char) -> bool {
    if c == p {
        return true;
    }
    if !p.is_ascii_alphabetic() {
        return false;
    }
    let p = p.to_ascii_lowercase();
    if c.is_ascii() {
        return c.to_ascii_lowercase() == p;
    }
    matches!(
        (p, c),
        ('i', '\u{130}') | ('i', '\u{131}') | ('s', '\u{17F}') | ('k', '\u{212A}')
    )
}

/// `[A-Za-z0-9]` under `re.IGNORECASE`.
fn is_ic_ascii_alnum(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '\u{130}' | '\u{131}' | '\u{17F}' | '\u{212A}')
}

// ---------------------------------------------------------------------------
// legal_form_strip
// ---------------------------------------------------------------------------

/// Leading separator class `[\s,\-.]`.
fn is_lead_sep(c: char) -> bool {
    is_py_space(c) || matches!(c, ',' | '-' | '.')
}

/// Trailing separator class `[\s.,]` (no hyphen).
fn is_trail_sep(c: char) -> bool {
    is_py_space(c) || matches!(c, '.' | ',')
}

/// Byte offset where ONE `pattern.sub("", s)` of `[\s,\-.]+(?:v..)[\s.,]*$`
/// (IGNORECASE) starts removing, or `None` when the pattern does not match.
///
/// The match runs to the end of the string, so only its start matters. Every
/// variant starts with an ASCII letter (asserted by the generator), so the
/// separator run cannot give a character back to the variant: a run starting
/// at `i` can only be followed by a variant at the run's end `j`. A match
/// starting inside a run also matches from the run's first char, so the
/// leftmost match starts at a run start. Which variant matched is irrelevant.
fn strip_match_start(s: &str) -> Option<usize> {
    let chars: Vec<(usize, char)> = s.char_indices().collect();
    let n = chars.len();
    // trail[k]: every char from k to the end is a trailing separator.
    let mut trail = vec![false; n + 1];
    trail[n] = true;
    for k in (0..n).rev() {
        trail[k] = trail[k + 1] && is_trail_sep(chars[k].1);
    }
    let mut i = 0;
    while i < n {
        if !is_lead_sep(chars[i].1) {
            i += 1;
            continue;
        }
        let mut j = i;
        while j < n && is_lead_sep(chars[j].1) {
            j += 1;
        }
        for v in LEGAL_FORM_VARIANTS {
            let vlen = v.len(); // ASCII: bytes == chars
            if j + vlen > n {
                continue;
            }
            if v.chars()
                .zip(&chars[j..j + vlen])
                .all(|(p, &(_, c))| ic_eq(c, p))
                && trail[j + vlen]
            {
                return Some(chars[i].0);
            }
        }
        i = j;
    }
    None
}

/// `refdata.business.strip_legal_form`: collapse whitespace, then remove a
/// trailing legal-form suffix up to four times ("Acme Holdings Inc." peels
/// "Inc." then "Holdings"); a strip that would empty the value is not taken.
pub fn legal_form_strip(value: &str) -> String {
    let mut cleaned = normalize_whitespace(value);
    if cleaned.is_empty() {
        return cleaned;
    }
    for _ in 0..4 {
        let new = match strip_match_start(&cleaned) {
            Some(at) => py_strip(&cleaned[..at]).to_string(),
            None => cleaned.clone(),
        };
        if new == cleaned || new.is_empty() {
            if !new.is_empty() {
                cleaned = new;
            }
            break;
        }
        cleaned = new;
    }
    cleaned
}

// ---------------------------------------------------------------------------
// address_normalize
// ---------------------------------------------------------------------------

/// `re.sub(r"(?<![A-Za-z0-9])#\s*(\d+)", r"apt \1", s, flags=re.I)`.
fn rewrite_unit_pound(s: &str) -> String {
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len();
    let mut out = String::with_capacity(s.len() + 8);
    let mut i = 0;
    while i < n {
        // The lookbehind reads the ORIGINAL string, as re.sub does.
        if chars[i] == '#' && (i == 0 || !is_ic_ascii_alnum(chars[i - 1])) {
            let mut j = i + 1;
            while j < n && is_py_space(chars[j]) {
                j += 1;
            }
            let mut k = j;
            while k < n && is_py_decimal(chars[k]) {
                k += 1;
            }
            if k > j {
                out.push_str("apt ");
                out.extend(&chars[j..k]);
                i = k;
                continue;
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

/// Match `word` (ASCII, IGNORECASE) at `chars[k..]`; the index after it.
fn ic_word_at(chars: &[char], k: usize, word: &str) -> Option<usize> {
    let w: Vec<char> = word.chars().collect();
    if k + w.len() > chars.len() {
        return None;
    }
    w.iter()
        .zip(&chars[k..k + w.len()])
        .all(|(&p, &c)| ic_eq(c, p))
        .then_some(k + w.len())
}

/// `\bP\.?\s*O\.?\s*Box\b` (IGNORECASE) starting at `i`; the end index.
/// Deterministic: `\.?` and `\s*` can never give back a char the next atom
/// would accept.
fn po_box_at(chars: &[char], i: usize) -> Option<usize> {
    let n = chars.len();
    let opt_dot_spaces = |mut k: usize| {
        if k < n && chars[k] == '.' {
            k += 1;
        }
        while k < n && is_py_space(chars[k]) {
            k += 1;
        }
        k
    };
    let k = ic_word_at(chars, i, "p")?;
    let k = opt_dot_spaces(k);
    let k = ic_word_at(chars, k, "o")?;
    let k = opt_dot_spaces(k);
    ic_word_at(chars, k, "box")
}

/// One `re.sub` pass of a `\b...\b`-bounded pattern whose first and last chars
/// are word chars: a match needs a non-word char (or an edge) on both sides.
fn sub_bounded(s: &str, rep: &str, at: impl Fn(&[char], usize) -> Option<usize>) -> String {
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len();
    let mut out = String::with_capacity(s.len());
    let mut i = 0;
    while i < n {
        if i == 0 || !is_py_word(chars[i - 1]) {
            if let Some(end) = at(&chars, i) {
                if end == n || !is_py_word(chars[end]) {
                    out.push_str(rep);
                    i = end;
                    continue;
                }
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

/// `_normalize_token`: strip leading `[.,;:#\-]+`, trailing `[.,;:]+`, lowercase.
fn normalize_token(t: &str) -> String {
    let t = t.trim_start_matches(['.', ',', ';', ':', '#', '-']);
    let t = t.trim_end_matches(['.', ',', ';', ':']);
    t.to_lowercase()
}

fn canonical(token: &str) -> Option<&'static str> {
    ADDRESS_CANONICAL
        .binary_search_by(|(k, _)| k.cmp(&token))
        .ok()
        .map(|i| ADDRESS_CANONICAL[i].1)
}

/// `refdata.addresses.normalize_address`: rewrite `#N` to `apt N` and the PO-box
/// spellings to `PO Box`, split on whitespace and commas, strip token
/// punctuation, lowercase, and map each USPS suffix / directional / unit
/// variant to its canonical short form.
pub fn address_normalize(value: &str) -> String {
    let cleaned = py_strip(value);
    if cleaned.is_empty() {
        return String::new();
    }
    let s = rewrite_unit_pound(cleaned);
    let s = sub_bounded(&s, "PO Box", po_box_at);
    let s = sub_bounded(&s, "PO Box", |c, i| ic_word_at(c, i, "pobox"));
    let mut out: Vec<String> = Vec::new();
    for raw in s.split(|c: char| is_py_space(c) || c == ',') {
        if raw.is_empty() {
            continue;
        }
        let norm = normalize_token(raw);
        if norm.is_empty() {
            continue;
        }
        match canonical(&norm) {
            Some(c) => out.push(c.to_string()),
            None => out.push(norm),
        }
    }
    out.join(" ")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tables_hold_the_matchers_premises() {
        for v in LEGAL_FORM_VARIANTS {
            assert!(
                v.is_ascii() && v.starts_with(|c: char| c.is_ascii_alphabetic()),
                "{v}"
            );
        }
        assert!(ADDRESS_CANONICAL.windows(2).all(|w| w[0].0 < w[1].0));
    }

    #[test]
    fn readme_examples() {
        assert_eq!(legal_form_strip("Acme Holdings Inc."), "Acme");
        assert_eq!(legal_form_strip("Acme Limited Liability Company"), "Acme");
        assert_eq!(legal_form_strip("Inc"), "Inc");
        assert_eq!(address_normalize("123 Main Street North"), "123 main st n");
        assert_eq!(address_normalize("100 Maple Dr #5"), "100 maple dr apt 5");
        assert_eq!(address_normalize("P. O. Box 1234"), "po box 1234");
        assert_eq!(address_normalize("   "), "");
    }
}
