"""Domain-aware feature extraction for entity resolution.

Shifts LLM usage from O(N^2) pair comparison to O(N) preprocessing.
Detects the data domain (product, person, bibliographic, company),
extracts structured features using heuristics, and routes low-confidence
extractions to an LLM for validation.

Pipeline insertion point: between standardize and matchkeys.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from goldenmatch.core.complexity_profile import DomainProfile as PublicDomainProfile
from goldenmatch.core.profile_emitter import _emitter_stack, current_emitter

logger = logging.getLogger(__name__)


# A6 dual-rep: every frame that reaches this module is a seam frame, a polars
# DataFrame (classic lane) or a pa.Table (arrow lane). Route ALL frame access
# through `_tf_dom` -- `pa.Table.columns` is a list of ChunkedArrays, not names,
# so a bare `df.columns` either raises (`.startswith` on a ChunkedArray) or,
# worse, silently answers False for every `col in df.columns` membership test.
_Frameish = Any


def _tf_dom(df: _Frameish):
    from goldenmatch.core.frame import to_frame

    return to_frame(df)


# Columns that extract_features may add to a DataFrame, by domain:
#   bibliographic → __title_key__
#   electronics   → __brand__, __model__, __model_norm__, __color__, __specs__, __extract_confidence__
#   software      → __sw_name__, __sw_version__, __sw_edition__, __sw_platform__, __sw_part_num__, __extract_confidence__
# If new extractors are added, append here.
_DOMAIN_EXTRACTED_COLS: frozenset[str] = frozenset({
    "__title_key__",
    "__brand__", "__model__", "__model_norm__", "__color__", "__specs__",
    "__sw_name__", "__sw_version__", "__sw_edition__", "__sw_platform__", "__sw_part_num__",
    "__extract_confidence__",
})


# ── The Rust owner ───────────────────────────────────────────────────────
#
# The per-row extraction below (and the data-driven product subdomain) is owned
# by score-core's `domain` module (`packages/rust/extensions/score-core/src/domain.rs`),
# reached through the native `domain_extract_columns` /
# `domain_detect_product_subdomain` symbols whenever the loaded wheel carries
# them. The Python functions in this file are the classified fallback
# (`GOLDENMATCH_NATIVE=0`, an older wheel) and the reference the golden vectors
# come from (`scripts/emit_domain_extract_vectors.py`); TS reaches the same core
# through score-wasm. Detection (`detect_domain`) stays here until migration M10.

_EXTRACT_SYMBOL = "domain_extract_columns"
_SUBDOMAIN_SYMBOL = "domain_detect_product_subdomain"


def _domain_kernel(symbol: str) -> Any | None:
    from goldenmatch.core._native_loader import native_enabled, native_module

    if not native_enabled("domain_extract", symbol):
        return None
    return getattr(native_module(), symbol, None)


def _text_array(frame: Any, text_col: str) -> Any:
    """The text column as one Arrow string array, Python's ``str(v or "")`` per row.

    A string column crosses as it is (the kernel reads null as ``""``); any other
    dtype is stringified here exactly as the pure path does.
    """
    import pyarrow as pa

    arr = frame.column(text_col).to_arrow()
    if isinstance(arr, pa.ChunkedArray):
        arr = arr.combine_chunks()
    t = arr.type
    if pa.types.is_string(t) or pa.types.is_large_string(t) or pa.types.is_string_view(t) or pa.types.is_null(t):
        return arr
    return pa.array([str(v or "") for v in arr.to_pylist()], type=pa.large_string())


def _kernel_columns_df(
    df: _Frameish,
    kind: str,
    text_col: str,
    confidence_threshold: float,
    kernel: Any,
) -> tuple[_Frameish, list[int]]:
    """Attach the kernel's derived columns; low-confidence ``__row_id__`` values."""
    import pyarrow as pa
    import pyarrow.compute as pc

    from goldenmatch.core.frame import ArrowColumn, PolarsFrame, to_frame

    frame = to_frame(df)
    names, arrays = kernel(kind, _text_array(frame, text_col))
    polars_backend = isinstance(frame, PolarsFrame)
    for name, arr in zip(names, arrays):
        if polars_backend:
            import polars as pl

            from goldenmatch.core.frame import PolarsColumn

            col = PolarsColumn(pl.Series(name, arr))
        else:
            col = ArrowColumn(arr)
        frame = frame.with_column(name, col)
    low: list[int] = []
    if "__extract_confidence__" in names:
        conf = arrays[names.index("__extract_confidence__")]
        rid = frame.column("__row_id__").to_arrow()
        if isinstance(rid, pa.ChunkedArray):
            rid = rid.combine_chunks()
        low = pc.filter(rid, pc.less(conf, confidence_threshold)).to_pylist()
    return frame.native, low


# ── Domain Profiles ───────────────────────────────────────────────────────

@dataclass
class DomainProfile:
    """Detected data domain with extraction rules."""

    name: str  # product, person, bibliographic, company, unknown
    confidence: float
    text_columns: list[str] = field(default_factory=list)  # columns to extract from
    id_columns: list[str] = field(default_factory=list)  # existing ID columns
    subdomain: str | None = None  # "electronics", "software", etc.


# Domain detection heuristics
_PRODUCT_SIGNALS = re.compile(
    # `name` is intentionally NOT a product signal: it is domain-ambiguous (person,
    # place, org and product all have a `name`), so a name-only schema scored
    # product@1.0 and ran product feature extraction it shouldn't (#1037). Product
    # detection relies on the product-specific tokens below; real product data still
    # matches via title/description/brand/manufacturer/price/etc.
    r"(product|title|description|brand|manufacturer|mfr|sku|model|price|upc|ean|asin)",
    re.IGNORECASE,
)
_PERSON_SIGNALS = re.compile(
    r"(first.?name|last.?name|fname|lname|surname|given.?name|dob|birth|ssn|email)",
    re.IGNORECASE,
)
_BIBLIO_SIGNALS = re.compile(
    r"(title|authors?|year|venue|journal|doi|isbn|abstract|citation)",
    re.IGNORECASE,
)
_COMPANY_SIGNALS = re.compile(
    r"(company|org|corporation|inc|llc|ltd|industry|sector|ticker|ein)",
    re.IGNORECASE,
)


def detect_domain(columns: list[str]) -> DomainProfile:
    """Detect the data domain from column names.

    Returns a DomainProfile with confidence and relevant columns.
    """
    cols_lower = [c.lower() for c in columns]
    col_str = " ".join(cols_lower)

    scores = {
        "product": len(_PRODUCT_SIGNALS.findall(col_str)),
        "person": len(_PERSON_SIGNALS.findall(col_str)),
        "bibliographic": len(_BIBLIO_SIGNALS.findall(col_str)),
        "company": len(_COMPANY_SIGNALS.findall(col_str)),
    }

    best = max(scores, key=scores.get)
    total_signals = sum(scores.values())

    if total_signals == 0:
        return DomainProfile(name="unknown", confidence=0.0)

    confidence = scores[best] / total_signals

    # Identify text columns for extraction
    text_cols = []
    id_cols = []
    for c in columns:
        if c.startswith("__"):
            continue
        cl = c.lower()
        if any(p in cl for p in ("title", "name", "description", "product")):
            text_cols.append(c)
        elif any(p in cl for p in ("id", "sku", "model", "upc", "ean", "asin", "isbn", "doi")):
            id_cols.append(c)

    # Sub-domain detection for products: electronics vs software
    subdomain = None
    if best == "product":
        sw_signals = sum(1 for c in cols_lower if any(
            p in c for p in ("software", "version", "license", "publisher")
        ))
        hw_signals = sum(1 for c in cols_lower if any(
            p in c for p in ("brand", "model", "sku", "upc", "ean", "weight", "dimensions")
        ))
        if sw_signals > hw_signals:
            subdomain = "software"
        elif hw_signals > 0:
            subdomain = "electronics"
        # If can't tell from columns, will auto-detect from data content

    return DomainProfile(
        name=best,
        confidence=confidence,
        text_columns=text_cols,
        id_columns=id_cols,
        subdomain=subdomain,
    )


# ── Product Feature Extraction ────────────────────────────────────────────

# Regex patterns for common product identifiers
_MODEL_NUMBER = re.compile(
    r"\b([A-Z]{1,5}[-]?\d{2,}[A-Z0-9]*(?:[-/]\w+)?)\b"
)
_SKU_PATTERN = re.compile(
    r"\b(\d{6,}|[A-Z]{2,}\d{4,})\b"
)
_BRAND_PREFIXES = re.compile(
    r"^(Sony|Samsung|LG|Apple|HP|Dell|Canon|Nikon|Panasonic|Philips|"
    r"Bose|JBL|Logitech|Microsoft|Intel|AMD|Asus|Acer|Lenovo|"
    r"Toshiba|Epson|Brother|Xerox|Bosch|Makita|DeWalt|"
    r"Nike|Adidas|Puma|Reebok|Under Armour)\b",
    re.IGNORECASE,
)
_SPEC_PATTERNS = {
    "megapixels": re.compile(r"(\d+\.?\d*)\s*(?:mega\s*pixel|mp)\b", re.IGNORECASE),
    "storage_gb": re.compile(r"(\d+)\s*(?:gb|gigabyte)\b", re.IGNORECASE),
    "storage_tb": re.compile(r"(\d+\.?\d*)\s*(?:tb|terabyte)\b", re.IGNORECASE),
    "screen_inch": re.compile(r"(\d+\.?\d*)\s*(?:inch|in\.|\")\b", re.IGNORECASE),
    "ram_gb": re.compile(r"(\d+)\s*gb\s*(?:ram|ddr|memory)\b", re.IGNORECASE),
    "watts": re.compile(r"(\d+)\s*(?:watt|w)\b", re.IGNORECASE),
    "speed_ghz": re.compile(r"(\d+\.?\d*)\s*ghz\b", re.IGNORECASE),
}
_PARENTHETICAL = re.compile(r"\(([^)]+)\)")
_COLOR_PATTERN = re.compile(
    r"\b(black|white|silver|gold|red|blue|green|pink|gray|grey|"
    r"purple|orange|yellow|brown|navy|titanium|graphite|midnight|"
    r"space\s*gray|rose\s*gold)\b",
    re.IGNORECASE,
)


@dataclass
class ExtractionResult:
    """Result of feature extraction for a single record."""

    brand: str | None = None
    model: str | None = None
    sku: str | None = None
    color: str | None = None
    specs: dict[str, str] = field(default_factory=dict)
    parenthetical: str | None = None
    confidence: float = 0.0  # 0-1, how confident we are in the extraction


def extract_product_features(text: str) -> ExtractionResult:
    """Extract structured features from a product title/description.

    Uses regex heuristics to pull out brand, model number, SKU,
    color, and key specifications.
    """
    if not text or not text.strip():
        return ExtractionResult(confidence=0.0)

    result = ExtractionResult()
    signals = 0
    total_possible = 4  # brand, model, color, any spec

    # Brand
    brand_match = _BRAND_PREFIXES.search(text)
    if brand_match:
        result.brand = brand_match.group(1).strip()
        signals += 1

    # Model number (alphanumeric identifiers like DSC-T77, XPS-15, etc.)
    model_match = _MODEL_NUMBER.search(text)
    if model_match:
        result.model = model_match.group(1).strip()
        signals += 1

    # SKU (long numeric strings or alphanumeric codes)
    if not result.model:
        sku_match = _SKU_PATTERN.search(text)
        if sku_match:
            result.sku = sku_match.group(1).strip()
            signals += 0.5

    # Color
    color_match = _COLOR_PATTERN.search(text)
    if color_match:
        result.color = color_match.group(1).strip().lower()
        signals += 0.5

    # Specs
    for spec_name, pattern in _SPEC_PATTERNS.items():
        spec_match = pattern.search(text)
        if spec_match:
            result.specs[spec_name] = spec_match.group(1)
            signals += 0.5

    # Parenthetical content (often contains model info)
    paren_match = _PARENTHETICAL.search(text)
    if paren_match:
        result.parenthetical = paren_match.group(1).strip()

    # Confidence based on how many features we extracted
    result.confidence = min(1.0, signals / total_possible)

    return result


# ── Model Number Normalization ─────────────────────────────────────────────

_REGION_SUFFIXES = re.compile(r"(NA|US|EU|UK|CA|AU|JP)$")
_COLOR_SUFFIXES = re.compile(r"(BK|WH|BF|WF|SL|GR|BL|RD|GD|SV)$")


def normalize_model(model: str | None) -> str | None:
    """Normalize a model number for matching.

    Applies: uppercase, strip hyphens/spaces/slashes, strip region/color suffixes.
    "CL-51" -> "CL51", "GS105NA" -> "GS105", "KX-TG6700B" -> "KXTG6700B"
    """
    if not model:
        return None
    n = model.upper().replace("-", "").replace(" ", "").replace("/", "")
    # Strip region suffixes (NA, US, EU, etc.)
    n = _REGION_SUFFIXES.sub("", n)
    # Strip color suffixes (BK, WH, BF, WF, etc.) only if result is still 4+ chars
    stripped = _COLOR_SUFFIXES.sub("", n)
    if len(stripped) >= 4:
        n = stripped
    return n


def model_contains(model_a: str | None, model_b: str | None) -> bool:
    """Check if one normalized model is contained in the other.

    Handles cases like "KX-TG6700B" vs "TG6700B" where one includes
    a manufacturer prefix the other doesn't.
    """
    if not model_a or not model_b:
        return False
    na = normalize_model(model_a)
    nb = normalize_model(model_b)
    if not na or not nb:
        return False
    return na in nb or nb in na


# ── Software Product Feature Extraction ────────────────────────────────────

_SW_VERSION = re.compile(
    r"\b(?:v\.?\s*)?(\d+(?:\.\d+)+)\b"  # "6.5", "3.0", "v. 9.4", "v5.0"
    r"|\b((?:cs|cc)\s*\d+)\b"  # "cs3", "cc 2024"
    r"|\b(20[0-2]\d)\b",  # year as version "2007", "2006"
    re.IGNORECASE,
)
_SW_EDITION = re.compile(
    r"\b(professional|pro|standard|enterprise|premium|basic|"
    r"ultimate|home|personal|academic|student|unlimited|"
    r"plus|lite|express|starter|essentials?)\b",
    re.IGNORECASE,
)
_SW_PLATFORM = re.compile(
    r"\b(windows?|win|mac(?:intosh)?|linux|unix|osx?|ios|android)\b"
    r"|\b(win(?:/mac|\\mac))\b"
    r"|\bfor\s+(pc|mac)\b",
    re.IGNORECASE,
)
_SW_PART_NUMBER = re.compile(r"\b(\d{5,})\b")
_SW_UPGRADE = re.compile(r"\b(upgrade|upg|update)\b", re.IGNORECASE)

# Stop words to strip from software product names for normalization
_SW_STOP_WORDS = frozenset({
    "the", "a", "an", "for", "and", "or", "with", "by", "from", "to",
    "in", "of", "-", "inc", "inc.", "llc", "corp", "software", "edition",
    "version", "ver", "cd", "dvd", "rom", "cd-rom", "dvd-rom",
    "jewel", "case", "package", "complete", "license", "media",
})


@dataclass
class SoftwareExtractionResult:
    """Extracted features from a software product title."""

    name_normalized: str | None = None  # core product name, stripped of noise
    version: str | None = None
    edition: str | None = None
    platform: str | None = None
    part_number: str | None = None
    is_upgrade: bool = False
    confidence: float = 0.0


def extract_software_features(text: str) -> SoftwareExtractionResult:
    """Extract structured features from a software product title."""
    if not text or not text.strip():
        return SoftwareExtractionResult(confidence=0.0)

    result = SoftwareExtractionResult()
    text_lower = text.lower().strip()
    signals = 0
    total_possible = 3  # name, version, edition

    # Version
    ver_match = _SW_VERSION.search(text)
    if ver_match:
        result.version = (ver_match.group(1) or ver_match.group(2) or ver_match.group(3) or "").strip().lower()
        signals += 1

    # Edition
    ed_match = _SW_EDITION.search(text)
    if ed_match:
        result.edition = ed_match.group(1).strip().lower()
        # Normalize "professional" -> "pro"
        if result.edition == "professional":
            result.edition = "pro"
        signals += 0.5

    # Platform
    plat_match = _SW_PLATFORM.search(text)
    if plat_match:
        result.platform = (plat_match.group(1) or plat_match.group(2) or plat_match.group(3) or "").strip().lower()
        if result.platform.startswith("win"):
            result.platform = "win"
        signals += 0.3

    # Part number
    pn_match = _SW_PART_NUMBER.search(text)
    if pn_match:
        result.part_number = pn_match.group(1)
        signals += 0.5

    # Upgrade flag
    if _SW_UPGRADE.search(text):
        result.is_upgrade = True
        signals += 0.2

    # Normalized product name: strip version, edition, platform, stop words, punctuation
    name = text_lower
    # Remove version strings
    name = _SW_VERSION.sub(" ", name)
    # Remove edition
    name = _SW_EDITION.sub(" ", name)
    # Remove platform
    name = _SW_PLATFORM.sub(" ", name)
    # Remove part numbers
    name = _SW_PART_NUMBER.sub(" ", name)
    # Remove upgrade keywords
    name = _SW_UPGRADE.sub(" ", name)
    # Remove parenthetical content
    name = re.sub(r"\([^)]*\)", " ", name)
    # Remove punctuation
    name = re.sub(r"[^\w\s]", " ", name)
    # Remove stop words and collapse whitespace
    words = [w for w in name.split() if w not in _SW_STOP_WORDS and len(w) > 1]
    result.name_normalized = " ".join(words).strip() if words else None

    if result.name_normalized and len(result.name_normalized) >= 3:
        signals += 1

    result.confidence = min(1.0, signals / total_possible)
    return result


# ── Bibliographic Feature Extraction ──────────────────────────────────────

_YEAR_PATTERN = re.compile(r"\b(19|20)\d{2}\b")
_DOI_PATTERN = re.compile(r"10\.\d{4,}/\S+")


def extract_biblio_features(text: str) -> dict[str, str | None]:
    """Extract features from bibliographic text (title, abstract)."""
    result = {}
    year_match = _YEAR_PATTERN.search(text)
    if year_match:
        result["year"] = year_match.group(0)
    doi_match = _DOI_PATTERN.search(text)
    if doi_match:
        result["doi"] = doi_match.group(0)
    # First significant word (lowered, stripped of articles)
    words = text.lower().split()
    skip = {"the", "a", "an", "on", "in", "of", "for", "and", "to", "with"}
    for w in words:
        if w not in skip and len(w) > 2:
            result["title_key"] = w
            break
    return result


# ── DataFrame-Level Extraction ────────────────────────────────────────────


def _emit_domain_profile(domain: DomainProfile, df_after: _Frameish, low_conf_ids) -> None:
    """Emit PublicDomainProfile. No-op when null emitter."""
    if not _emitter_stack.get():
        return
    derived = [c for c in _tf_dom(df_after).columns if c.startswith("__")]
    current_emitter().set_domain(PublicDomainProfile(
        detected_domain=getattr(domain, "name", None),
        confidence=float(getattr(domain, "confidence", 0.0)),
        derived_columns=derived,
        low_confidence_row_count=len(low_conf_ids) if low_conf_ids else 0,
    ))


def extract_features(
    df: _Frameish,
    domain: DomainProfile,
    confidence_threshold: float = 0.3,
) -> tuple[_Frameish, list[int]]:
    """Extract structured features from text columns, adding derived columns.

    Args:
        df: Input DataFrame with __row_id__.
        domain: Detected domain profile.
        confidence_threshold: Records below this go to LLM validation.

    Returns:
        (enhanced_df, low_confidence_row_ids) — DataFrame with new columns
        and list of row IDs that need LLM validation.
    """
    if not domain.text_columns:
        _emit_domain_profile(domain, df, [])
        return df, []

    if domain.name == "product":
        # Auto-detect software vs electronics from data if not already set
        if domain.subdomain is None:
            domain.subdomain = _detect_product_subdomain(df, domain)
            logger.info("Product subdomain auto-detected: %s", domain.subdomain)

        if domain.subdomain == "software":
            result_df, low_conf = _extract_software_features_df(df, domain, confidence_threshold)
        else:
            result_df, low_conf = _extract_product_features_df(df, domain, confidence_threshold)
    elif domain.name == "bibliographic":
        result_df, low_conf = _extract_biblio_features_df(df, domain, confidence_threshold)
    else:
        # Person and company domains — minimal extraction for now
        result_df, low_conf = df, []

    _emit_domain_profile(domain, result_df, low_conf)
    return result_df, low_conf


def _detect_product_subdomain(df: _Frameish, domain: DomainProfile) -> str:
    """Auto-detect whether product data is electronics or software.

    Samples text columns and counts software-specific signals vs
    electronics-specific signals.
    """
    _f = _tf_dom(df)
    text_col = domain.text_columns[0] if domain.text_columns else None
    if not text_col or text_col not in _f.columns:
        return "electronics"

    sample = _f.head(min(200, _f.height))
    kernel = _domain_kernel(_SUBDOMAIN_SYMBOL)
    if kernel is not None:
        return kernel([str(row.get(text_col, "") or "") for row in sample.select_dicts([text_col])])
    sw_signals = 0
    hw_signals = 0

    for row in sample.select_dicts([text_col]):
        text = str(row.get(text_col, "") or "").lower()
        # Software signals
        if any(w in text for w in ("software", "license", "edition", "upgrade", "upg",
                                    "cd-rom", "dvd-rom", "download", "subscription")):
            sw_signals += 1
        if _SW_VERSION.search(text):
            sw_signals += 0.5
        # Electronics signals
        if _MODEL_NUMBER.search(text.upper()):
            hw_signals += 1
        if any(w in text for w in ("megapixel", "mp", "ghz", "mhz", "watt",
                                    "inch", "battery", "wireless", "bluetooth")):
            hw_signals += 1

    logger.debug("Product subdomain detection: sw=%.0f, hw=%.0f", sw_signals, hw_signals)
    return "software" if sw_signals > hw_signals else "electronics"


def _extract_software_features_df(
    df: _Frameish,
    domain: DomainProfile,
    confidence_threshold: float,
) -> tuple[_Frameish, list[int]]:
    """Extract software product features into derived columns."""
    text_col = domain.text_columns[0]
    kernel = _domain_kernel(_EXTRACT_SYMBOL)
    if kernel is not None:
        return _kernel_columns_df(df, "software", text_col, confidence_threshold, kernel)

    names_norm = []
    versions = []
    editions = []
    platforms = []
    part_numbers = []
    confidences = []
    low_confidence_ids = []

    for row in _tf_dom(df).select_dicts(["__row_id__", text_col]):
        text = str(row.get(text_col, "") or "")
        rid = row["__row_id__"]

        result = extract_software_features(text)
        names_norm.append(result.name_normalized)
        versions.append(result.version)
        editions.append(result.edition)
        platforms.append(result.platform)
        part_numbers.append(result.part_number)
        confidences.append(result.confidence)

        if result.confidence < confidence_threshold:
            low_confidence_ids.append(rid)

    # W5a: seam attach (backend-agnostic column constructors).
    from goldenmatch.core.frame import PolarsFrame, column_from_values, to_frame

    frame = to_frame(df)
    _bk = "polars" if isinstance(frame, PolarsFrame) else "arrow"
    for _n, _v, _d in (
        ("__sw_name__", names_norm, "utf8"),
        ("__sw_version__", versions, "utf8"),
        ("__sw_edition__", editions, "utf8"),
        ("__sw_platform__", platforms, "utf8"),
        ("__sw_part_num__", part_numbers, "utf8"),
        ("__extract_confidence__", confidences, "float64"),
    ):
        frame = frame.with_column(_n, column_from_values(_v, _d, backend=_bk))
    enhanced = frame.native

    n_names = sum(1 for n in names_norm if n)
    n_versions = sum(1 for v in versions if v)
    logger.info(
        "Software extraction: %d/%d names, %d/%d versions, %d low-confidence",
        n_names, frame.height, n_versions, frame.height, len(low_confidence_ids),
    )

    return enhanced, low_confidence_ids


def _extract_product_features_df(
    df: _Frameish,
    domain: DomainProfile,
    confidence_threshold: float,
) -> tuple[_Frameish, list[int]]:
    """Extract product features into derived columns."""
    text_col = domain.text_columns[0]  # primary text column
    kernel = _domain_kernel(_EXTRACT_SYMBOL)
    if kernel is not None:
        return _kernel_columns_df(df, "electronics", text_col, confidence_threshold, kernel)

    brands = []
    models = []
    colors = []
    specs_strs = []
    confidences = []
    low_confidence_ids = []

    for row in _tf_dom(df).select_dicts(["__row_id__", text_col]):
        text = str(row.get(text_col, "") or "")
        rid = row["__row_id__"]

        result = extract_product_features(text)
        brands.append(result.brand)
        models.append(result.model or result.sku)
        colors.append(result.color)

        # Flatten specs to a single string for matching
        spec_parts = [f"{k}:{v}" for k, v in sorted(result.specs.items())]
        specs_strs.append("|".join(spec_parts) if spec_parts else None)
        confidences.append(result.confidence)

        if result.confidence < confidence_threshold:
            low_confidence_ids.append(rid)

    # Normalize models for matching
    models_norm = [normalize_model(m) for m in models]

    # Normalize brands
    brands_norm = [b.upper().strip() if b else None for b in brands]

    # Add derived columns
    from goldenmatch.core.frame import PolarsFrame, column_from_values, to_frame

    frame = to_frame(df)
    _bk = "polars" if isinstance(frame, PolarsFrame) else "arrow"
    for _n, _v, _d in (
        ("__brand__", brands_norm, "utf8"),
        ("__model__", models, "utf8"),
        ("__model_norm__", models_norm, "utf8"),
        ("__color__", colors, "utf8"),
        ("__specs__", specs_strs, "utf8"),
        ("__extract_confidence__", confidences, "float64"),
    ):
        frame = frame.with_column(_n, column_from_values(_v, _d, backend=_bk))
    enhanced = frame.native

    n_with_model = sum(1 for m in models if m)
    n_with_brand = sum(1 for b in brands if b)
    logger.info(
        "Product extraction: %d/%d models, %d/%d brands, %d low-confidence",
        n_with_model, frame.height, n_with_brand, frame.height, len(low_confidence_ids),
    )

    return enhanced, low_confidence_ids


def _extract_biblio_features_df(
    df: _Frameish,
    domain: DomainProfile,
    confidence_threshold: float,
) -> tuple[_Frameish, list[int]]:
    """Extract bibliographic features."""
    text_col = domain.text_columns[0] if domain.text_columns else "title"
    if text_col not in _tf_dom(df).columns:
        return df, []
    kernel = _domain_kernel(_EXTRACT_SYMBOL)
    if kernel is not None:
        return _kernel_columns_df(df, "bibliographic", text_col, confidence_threshold, kernel)

    title_keys = []
    for row in _tf_dom(df).select_dicts([text_col]):
        text = str(row.get(text_col, "") or "")
        features = extract_biblio_features(text)
        title_keys.append(features.get("title_key"))

    from goldenmatch.core.frame import PolarsFrame, column_from_values, to_frame

    _fr = to_frame(df)
    _bk = "polars" if isinstance(_fr, PolarsFrame) else "arrow"
    enhanced = (
        _fr
        .with_column(
            "__title_key__", column_from_values(title_keys, "utf8", backend=_bk)
        )
        .native
    )

    return enhanced, []
