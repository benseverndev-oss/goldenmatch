"""Loader + gate for the optional ``goldenflow._native`` acceleration module.

Mirrors ``goldenmatch.core._native_loader``. The native extension (Rust/PyO3,
built from ``packages/rust/extensions/native-flow``) is an *optional
accelerator*: when it isn't importable — or a component hasn't cleared the
parity gate — the pure-Python transform paths run unchanged.

``GOLDENFLOW_NATIVE`` env:
- ``"0"``    -> force the Python path (never use native).
- ``"1"``    -> require native; raise if it isn't importable (CI parity lane).
- ``"auto"`` / unset -> use native wherever a WIRED symbol exists for the
  component (``_has_symbol``), EXCEPT the known-divergent components in
  ``_FALLBACK_ONLY``. Default. All wired phone transforms (``phone_e164``,
  ``phone_country_code``, ``phone_national``) are canonical-NANP-gated and
  byte-identical to ``phonenumbers`` over the corpus, so both ``auto`` and ``=1``
  are output-faithful. (``phone_validate`` stays pure-Python -- its only native
  symbol, ``phone_valid_arrow``, implements ``is_valid``, NOT the product-chosen
  ``is_possible`` spec, so it is deliberately unwired and listed in
  ``_FALLBACK_ONLY``; see the goldenflow reference-mode spec. ``phone_digits``
  is pure Polars.)

The kernel is reachable two ways, tried in order, exactly like goldenmatch:
  1. ``goldenflow._native``        — in-tree build (scripts/build_native.py).
  2. ``goldenflow_native._native`` — the separately-distributed
     ``goldenflow-native`` abi3 wheel (``pip install goldenflow[native]``).
"""
from __future__ import annotations

import os
from typing import Any

try:
    import goldenflow._native as _native  # type: ignore[import-not-found]
except Exception:  # noqa: BLE001 - any import/load failure falls back below
    try:
        from goldenflow_native import _native  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - neither path available -> pure Python
        _native = None


# Components whose native path has cleared parity and may run under
# ``GOLDENFLOW_NATIVE=auto``. Add a name here ONLY after a parity sign-off.
#
# Signed off 2026-06-07 (NANP-only gating):
#   - phone: the phone kernel runs in ``nanp_only`` mode (the Python bridge
#     passes it), so it emits a result ONLY for NANP numbers (country calling
#     code 1) and null for everything else. Characterization across 20 country
#     metadata sets showed the Rust ``phonenumber`` port is byte-identical to
#     the Python ``phonenumbers`` library EXCEPT when a ``+CC`` international
#     number is parsed with a mismatched default region ("US") and its national
#     number starts with "1" (e.g. ``+33142685300`` -> native ``+3342685300``):
#     the port mis-applies US national-prefix stripping. Those diverging
#     outputs are never country-code-1, so restricting native to NANP results
#     sidesteps the bug entirely; international rows fall back to the Python
#     reference. Parity asserted over a NANP residual corpus (alpha, extensions,
#     ambiguous leading-1, odd formats) AND a mixed intl corpus in
#     tests/transforms/test_native_parity.py.
_GATED_ON: frozenset[str] = frozenset({"phone"})

# Reference-mode (2026-07: Rust is the reference). Under ``auto`` the native
# kernel runs wherever a WIRED symbol exists for the component, EXCEPT the
# known-divergent components in ``_FALLBACK_ONLY``. ``_GATED_ON`` is retained
# only as documentation of the byte-exact surface; it no longer governs ``auto``.

# Floor symbols per component (wheel-skew safe: probe the actual module).
_COMPONENT_SYMBOLS: dict[str, tuple[str, ...]] = {
    "phone": ("phone_e164_arrow", "phone_national_arrow", "phone_country_code_arrow"),
    # NOTE: no "phone_validate" entry. Its only native symbol, phone_valid_arrow,
    # implements `is_valid`, NOT the product-chosen `is_possible` spec, so it is
    # deliberately unwired AND listed in _FALLBACK_ONLY below.
    # phone_digits: ASCII digit-strip -- always-safe, region-free (floor symbol).
    "phone_digits": ("phone_digits_arrow",),
    # us_id: US SSN/EIN digit-format kernels (ssn_format/ssn_mask/ein_format).
    "us_id": ("ssn_format_arrow", "ssn_mask_arrow", "ein_format_arrow"),
    # cc: payment-card (Luhn) identifiers -- floor symbol only, region-free.
    "cc": ("cc_validate_arrow",),
    # iban: IBAN (ISO 7064 mod-97) identifiers -- floor symbol only, region-free.
    "iban": ("iban_validate_arrow",),
    # isbn: ISBN-10/13 checksum identifiers -- floor symbol only, region-free.
    "isbn": ("isbn_validate_arrow",),
    # ean: EAN/UPC (GTIN mod-10) identifiers -- floor symbol only, region-free.
    "ean": ("ean_validate_arrow",),
    # swift: SWIFT/BIC (ISO 9362, structural only -- no checksum) --
    # floor symbol only, region-free.
    "swift": ("swift_validate_arrow",),
    # vat: EU VAT identifiers (structural, all prefixes; checksum for DE/IT
    # only -- see the CHECKSUM COVERAGE note in transforms/identifiers.py) --
    # floor symbol only, region-free.
    "vat": ("vat_validate_arrow",),
    # aba: US ABA routing number (weighted checksum) -- floor symbol only,
    # region-free.
    "aba": ("aba_validate_arrow",),
    # imei: IMEI (Luhn checksum, reuses the same luhn_ok as cc) -- floor
    # symbol only, region-free.
    "imei": ("imei_validate_arrow",),
    # isin: ISIN (ISO 6166, Luhn over letter-expanded) -- floor symbol only.
    "isin": ("isin_validate_arrow",),
    # cusip: CUSIP (weighted mod-10) -- floor symbol only.
    "cusip": ("cusip_validate_arrow",),
    # npi: US NPI (Luhn over 80840 prefix) -- floor symbol only.
    "npi": ("npi_validate_arrow",),
    # luhn: generic Luhn check-digit (not cc-length-bound) -- floor symbol only.
    "luhn": ("luhn_validate_arrow",),
    # name_transliterate: explicit ASCII-fold map for common Latin-script
    # diacritics -- floor symbol only, locale-free.
    "name_transliterate": ("name_transliterate_arrow",),
    # name_script: Unicode-range script detection -- floor symbol only,
    # locale-free.
    "name_script": ("name_script_arrow",),
    # email: lowercase/normalize/extract_domain/validate -- floor symbol only
    # (email_validate_arrow), locale-free, region-free.
    "email": ("email_validate_arrow",),
    # url: normalize/extract_domain -- floor symbol only (url_normalize_arrow),
    # locale-free, region-free.
    "url": ("url_normalize_arrow",),
    # company: normalize/strip_legal/extract_legal -- floor symbol only
    # (company_normalize_arrow), locale-free (curated legal-suffix table).
    "company": ("company_normalize_arrow",),
    # numeric: string->number parsers (currency/percentage/to_integer/
    # comma_decimal/scientific_to_decimal) + numeric-array ops (round/clamp/
    # abs_value/fill_zero) -- floor symbol only (currency_strip_arrow),
    # locale-free, region-free.
    "numeric": ("currency_strip_arrow",),
    # categorical: boolean_normalize/gender_standardize/null_standardize +
    # the shared category_normalize_key (used by category_standardize/
    # category_from_file's runtime-data mapping lookup) -- floor symbol only
    # (boolean_normalize_arrow), locale-free, region-free.
    "categorical": ("boolean_normalize_arrow",),
    # names_ext: the names-remainder family -- strip_titles/strip_suffixes/
    # name_proper/nickname_standardize/has_initial (scalar) + split_name/
    # split_name_reverse (pair) + merge_name (two-input) -- floor symbol only
    # (strip_titles_arrow), locale-free.
    "names_ext": ("strip_titles_arrow",),
    # address: the US-address family -- address_standardize/address_expand/
    # state_abbreviate/state_expand/zip_normalize/country_standardize/
    # unit_normalize (scalar) + split_address (1->4 quad) -- floor symbol only
    # (address_standardize_arrow), US-scoped/locale-free.
    "address": ("address_standardize_arrow",),
    # autocorrect: the data-dependent fuzzy category-autocorrect algorithm
    # (fuzz_ratio + build_canonical_map) -- floor symbol build_canonical_map_arrow.
    "autocorrect": ("build_canonical_map_arrow",),
    # text: the mechanical text family (strip/collapse_whitespace/
    # normalize_quotes/normalize_line_endings/truncate/pad_left/pad_right/
    # remove_html_tags/remove_urls/remove_digits/remove_punctuation/
    # remove_emojis/extract_numbers) -- floor symbol only (strip_arrow),
    # locale-free (ASCII-bounded char classes; explicit emoji ranges).
    "text": ("strip_arrow",),
    # phonetic: blocking/match-key encoders (soundex) -- floor symbol only.
    "phonetic": ("soundex_arrow",),
    # profile: the zero-config auto-detect type-inference decision
    # (infer_type). Floor symbol infer_type_list_arrow; Column.profile() is the
    # columnar path. Locale-free, region-free.
    "profile": ("infer_type_list_arrow",),
    # dates: the owned deterministic date parser (goldenflow-core::dates). Floor
    # symbol parse_date_arrow (packed y*10000+m*100+d); the string-output date
    # transforms run through the fused chain, the rest derive from the packed
    # parse. Gating on the floor symbol also pins a wheel whose core carries the
    # year-0 / Python-whitespace fixes. Locale-free, region-free.
    "dates": ("parse_date_arrow",),
}

# Components whose only native path is intentionally non-authoritative (the
# native symbol exists but implements the wrong spec). Mirrors goldenmatch's
# _FALLBACK_ONLY={"sail_scoring"}.
_FALLBACK_ONLY: frozenset[str] = frozenset({"phone_validate"})


def _has_symbol(component: str) -> bool:
    if _native is None:
        return False
    syms = _COMPONENT_SYMBOLS.get(component)
    if not syms:
        return False
    return any(hasattr(_native, s) for s in syms)


# --- native capability table -------------------------------------------------
#
# ONE place naming what each native code path needs from the installed wheel, as
# ``capability -> (module symbols, Column methods)``. It lives HERE, beside
# ``native_module``, rather than in engine/columnar.py, because transforms/_chain.py
# needs it too and columnar.py imports FROM _chain -- the other direction is a cycle.
#
# This used to be ~20 hand-rolled ``hasattr(nm, ...)`` checks in three different
# spellings, and their strictness did not always match what the code went on to
# call: `transform_columns_native` tested only ``columnar_split_ready`` before
# reaching ``Column.apply_split``, and was safe solely because its CALLERS had
# already run the stronger `config_is_columnar_ready` gate. Safety that lives in
# a caller contract is safety you cannot see at the call site.
#
# It matters more than tidiness because of the documented wheel-skew footgun
# (see CLAUDE.md): Python reaches new kernel symbols through these guards, so a
# published wheel missing one silently takes a slower path instead of failing.
# `test_every_declared_capability_exists_on_this_wheel` turns that into a test
# failure at the moment a capability is declared without the wheel to back it.
#
# The `*_shape` entries are DELIBERATELY weaker, not an oversight: the whole-file
# CSV route runs through ``transform_csv`` and never touches ``Column``, so it
# needs the shape probe alone. Splitting them makes that asymmetry legible.
_CAPABILITIES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # in-memory string execution
    "string_chain": (("apply_chain_str_list",), ()),
    "nullable_chain": (("chain_supports_nullable",), ()),
    # the Polars-free in-memory core
    "columns": ((), ("from_pylist",)),
    # Zero-copy Arrow C-Data ingress (the Polars-frame Column path).
    # NOT named `*_arrow`: scripts/check_native_symbols.py scans goldenflow with
    # the literal pattern `"(\w+_arrow)"`, so a capability KEY ending in _arrow
    # is read as a kernel export and reported missing. The key is ours to choose;
    # the symbol name is not.
    "arrow_ingress": ((), ("from_arrow",)),
    # in-memory shapes: probe AND the Column method that executes them
    "numeric": (("columnar_numeric_ready",), ("apply_numeric",)),
    "split": (("columnar_split_ready",), ("apply_split",)),
    # whole-file CSV route: the shape probe only (no Column involved)
    "numeric_shape": (("columnar_numeric_ready",), ()),
    "split_shape": (("columnar_split_ready",), ()),
    "csv": (("transform_csv", "apply_chain_str_list"), ()),
    "format_f64": (("format_f64",), ()),
    # transforms/_chain.py -- the fused chain kernels it dispatches between
    "arrow_chain": (("apply_chain_arrow",), ()),
    "arrow_chain_ops": (("apply_chain_ops_arrow",), ()),
    "arrow_chain_nullable": (("apply_chain_nullable_arrow",), ()),
    "arrow_chain_f64": (("apply_chain_f64_arrow",), ()),
    # engine/profiler_bridge.py
    "arrow_infer_type": (("infer_type_list_arrow",), ()),
    "column_profile": ((), ("profile",)),
}


def native_can(nm, capability: str) -> bool:
    """Whether the installed native wheel can run ``capability``.

    ``nm is None`` (no kernel at all) answers False rather than raising, so call
    sites read as one condition. An unknown capability name raises -- a typo
    silently answering False would disable a path with no signal, which is the
    failure this table exists to prevent.
    """
    if capability not in _CAPABILITIES:
        raise KeyError(
            f"unknown native capability {capability!r}; "
            f"known: {sorted(_CAPABILITIES)}"
        )
    if nm is None:
        return False
    mod_syms, col_syms = _CAPABILITIES[capability]
    if not all(hasattr(nm, s) for s in mod_syms):
        return False
    if col_syms:
        col_cls = getattr(nm, "Column", None)
        if col_cls is None or not all(hasattr(col_cls, s) for s in col_syms):
            return False
    return True


def native_module() -> Any:
    """The imported native module, or ``None`` if unavailable. Guard call sites
    with ``native_enabled(...)`` first."""
    return _native


def native_available() -> bool:
    return _native is not None


def native_enabled(component: str) -> bool:
    """Whether to use the native kernel for ``component`` on this call."""
    mode = os.environ.get("GOLDENFLOW_NATIVE", "auto").lower()
    if mode == "0":
        return False
    if mode == "1":
        if _native is None:
            raise RuntimeError(
                "GOLDENFLOW_NATIVE=1 but goldenflow._native is not built/importable"
            )
        return True
    return (
        _native is not None
        and component not in _FALLBACK_ONLY
        and _has_symbol(component)
    )
