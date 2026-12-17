//! Python-compatible text formatting for decision rationales.
//!
//! Rationales are user-visible (they land in the controller's audit trail) and
//! the policy's oscillation guard compares them, so the core must render them
//! byte-for-byte the way the Python f-strings in `autoconfig_rules.py` do.
//! Rust's `{:.N}` is correctly rounded with ties-to-even on the exact binary
//! value, which is what CPython's `'%.Nf'` does, so fixed-precision floats map
//! directly. `repr(float)`, `repr(str)`, `repr(list)` and the `,` / `%` format
//! specs need the helpers below.

/// `f"{x:.{prec}f}"`.
pub fn fixed(x: f64, prec: usize) -> String {
    if x.is_nan() {
        return "nan".to_string();
    }
    if x.is_infinite() {
        return if x > 0.0 { "inf".into() } else { "-inf".into() };
    }
    format!("{x:.prec$}")
}

/// `f"{x:.0%}"`: CPython multiplies by 100 as a double, then formats `.0f`.
pub fn percent0(x: f64) -> String {
    format!("{}%", fixed(x * 100.0, 0))
}

/// `f"{n:,}"` for an integer.
pub fn thousands(n: i64) -> String {
    let neg = n < 0;
    let digits = n.unsigned_abs().to_string();
    let mut out = String::with_capacity(digits.len() + digits.len() / 3 + 1);
    for (i, ch) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(ch);
    }
    if neg {
        format!("-{out}")
    } else {
        out
    }
}

/// `repr(x)` for a Python float: shortest round-trip digits, fixed notation
/// for decimal exponents in [-4, 16), scientific (`1e-05`, `1.5e+16`) outside.
pub fn float_repr(x: f64) -> String {
    if x.is_nan() {
        return "nan".into();
    }
    if x.is_infinite() {
        return if x > 0.0 { "inf".into() } else { "-inf".into() };
    }
    if x == 0.0 {
        return if x.is_sign_negative() {
            "-0.0".into()
        } else {
            "0.0".into()
        };
    }
    // `{:e}` yields the shortest round-trip mantissa: "d.ddde<exp>".
    let sci = format!("{x:e}");
    let (mant, exp) = sci.split_once('e').expect("{:e} always has an exponent");
    let exp: i32 = exp.parse().expect("integer exponent");
    let neg = mant.starts_with('-');
    let digits: String = mant.chars().filter(|c| c.is_ascii_digit()).collect();
    let sign = if neg { "-" } else { "" };
    if (-4..16).contains(&exp) {
        let body = if exp >= 0 {
            let int_len = exp as usize + 1;
            if digits.len() <= int_len {
                format!("{}{}.0", digits, "0".repeat(int_len - digits.len()))
            } else {
                format!("{}.{}", &digits[..int_len], &digits[int_len..])
            }
        } else {
            format!("0.{}{}", "0".repeat((-exp - 1) as usize), digits)
        };
        format!("{sign}{body}")
    } else {
        let mantissa = if digits.len() == 1 {
            digits.clone()
        } else {
            format!("{}.{}", &digits[..1], &digits[1..])
        };
        let esign = if exp < 0 { '-' } else { '+' };
        format!("{sign}{mantissa}e{esign}{:02}", exp.abs())
    }
}

/// `repr(s)` for a Python str (the subset auto-config column names use:
/// printable text; backslash and the common control escapes handled).
pub fn str_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(quote);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || c as u32 == 0x7f => {
                out.push_str(&format!("\\x{:02x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

/// `repr(list_of_str)`.
pub fn str_list_repr<S: AsRef<str>>(items: &[S]) -> String {
    let parts: Vec<String> = items.iter().map(|s| str_repr(s.as_ref())).collect();
    format!("[{}]", parts.join(", "))
}

/// `round(x, 2)`: correctly rounded, ties-to-even on the exact value, read
/// back as the nearest double -- the same two steps CPython takes.
pub fn round2(x: f64) -> f64 {
    fixed(x, 2).parse().unwrap_or(x)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn float_repr_matches_python() {
        assert_eq!(float_repr(0.8), "0.8");
        assert_eq!(float_repr(1.0), "1.0");
        assert_eq!(float_repr(0.1 + 0.2), "0.30000000000000004");
        assert_eq!(float_repr(1e-5), "1e-05");
        assert_eq!(float_repr(0.0001), "0.0001");
        assert_eq!(float_repr(1e16), "1e+16");
        assert_eq!(float_repr(123456.0), "123456.0");
        assert_eq!(float_repr(-2.5), "-2.5");
        assert_eq!(float_repr(1.5e-7), "1.5e-07");
    }

    #[test]
    fn fixed_and_percent() {
        assert_eq!(fixed(0.125, 2), "0.12");
        assert_eq!(fixed(0.375, 2), "0.38");
        assert_eq!(percent0(0.1), "10%");
        assert_eq!(percent0(0.555), "56%");
        assert_eq!(thousands(1234567), "1,234,567");
        assert_eq!(thousands(999), "999");
        assert_eq!(round2(0.85 - 0.05), 0.8);
    }

    #[test]
    fn str_repr_quotes() {
        assert_eq!(str_repr("last_name"), "'last_name'");
        assert_eq!(str_repr("o'brien"), "\"o'brien\"");
        assert_eq!(str_list_repr(&["a", "b"]), "['a', 'b']");
        assert_eq!(str_list_repr::<&str>(&[]), "[]");
    }
}
