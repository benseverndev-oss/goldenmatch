/**
 * domainExtract.ts — domain feature extraction, at parity with Python.
 * Edge-safe: no `node:` imports.
 *
 * The `__`-prefixed columns Python's `goldenmatch/core/domain.py` derives from a
 * product or bibliographic text column (`__brand__`, `__model__`,
 * `__model_norm__`, `__color__`, `__specs__`, `__sw_name__`, `__sw_version__`,
 * `__sw_edition__`, `__sw_platform__`, `__sw_part_num__`, `__title_key__`,
 * `__extract_confidence__`) are owned by score-core's `domain` module. This file
 * reaches it through score-wasm (registered by `enableScoreWasm()`, on by default
 * in the batteries entry) and keeps an exact pure-TS port as the fallback; both
 * are pinned to the Python-emitted vectors in
 * `tests/parity/fixtures/domain-extract/domain_extract.json`.
 *
 * Python `re` semantics are kept on any string (see score-core `domain.rs`):
 * `\w` is `[\p{L}\p{N}_]` and `\b` a lookaround over it (JS `\b` is ASCII),
 * `\s` / `split()` / `strip()` are Python's whitespace (JS `\s` adds U+FEFF and
 * lacks `\x1c`-`\x1f`), `\d` is `\p{Nd}`, IGNORECASE folds `i` with `ı` / `İ`,
 * lengths count code points.
 *
 * Detection (which domain, which text column) is the host's; migration M10
 * moves it and the matchkey decision into autoconfig-core.
 */

import type { Row } from "./types.js";
import { getDomainExtractBackend } from "./domainExtractBackend.js";

export type DomainExtractKind = "electronics" | "software" | "bibliographic";

/** The string columns each kind attaches, in Python's order. */
export const DOMAIN_KIND_COLUMNS: Readonly<Record<DomainExtractKind, readonly string[]>> = {
  electronics: ["__brand__", "__model__", "__model_norm__", "__color__", "__specs__"],
  software: ["__sw_name__", "__sw_version__", "__sw_edition__", "__sw_platform__", "__sw_part_num__"],
  bibliographic: ["__title_key__"],
};

export const EXTRACT_CONFIDENCE_COL = "__extract_confidence__";

// ---------------------------------------------------------------------------
// Python string semantics
// ---------------------------------------------------------------------------

const PY_SPACE_CLASS =
  "\\t\\n\\v\\f\\r \\x1c-\\x1f\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
const W = "[\\p{L}\\p{N}_]";
const PY_SPACE_RE = new RegExp(`[${PY_SPACE_CLASS}]`, "u");

/** Python `str.isspace()` for one code point. */
export function pyIsSpace(ch: string): boolean {
  return PY_SPACE_RE.test(ch);
}

/** Python `str.strip()`. */
export function pyStrip(s: string): string {
  const cps = [...s];
  let a = 0;
  let b = cps.length;
  while (a < b && pyIsSpace(cps[a]!)) a++;
  while (b > a && pyIsSpace(cps[b - 1]!)) b--;
  return cps.slice(a, b).join("");
}

const PY_SPLIT_RE = new RegExp(`[${PY_SPACE_CLASS}]+`, "u");

/** Python `str.split()`. */
export function pySplit(s: string): string[] {
  return s.split(PY_SPLIT_RE).filter((w) => w.length > 0);
}

/** Python `len()` (code points). */
function pyLen(s: string): number {
  let n = 0;
  for (const _ of s) n++;
  return n;
}

/** Python `str(v or "")` for a row value. */
export function pyText(v: unknown): string {
  if (v === null || v === undefined || v === "" || v === 0 || v === false) return "";
  if (v === true) return "True";
  return typeof v === "string" ? v : String(v);
}

/** Expand a Python pattern template (same tokens as score-core `py_pattern`). */
function pyRegex(template: string, ignoreCase: boolean, global = false): RegExp {
  let body = template;
  if (ignoreCase) body = body.replace(/i/g, "[i\\u0131\\u0130]");
  body = body
    .split("<b>").join(`(?:(?<=${W})(?!${W})|(?<!${W})(?=${W}))`)
    .split("<b").join(`(?<!${W})`)
    .split("b>").join(`(?!${W})`)
    .split("\\s").join(`[${PY_SPACE_CLASS}]`)
    .split("\\S").join(`[^${PY_SPACE_CLASS}]`)
    .split("\\w").join(W)
    .split("\\d").join("\\p{Nd}");
  return new RegExp(body, `u${ignoreCase ? "i" : ""}${global ? "g" : ""}`);
}

// ---------------------------------------------------------------------------
// Patterns (Python domain.py, verbatim but for the template tokens)
// ---------------------------------------------------------------------------

const MODEL_NUMBER = pyRegex("<b([A-Z]{1,5}[-]?\\d{2,}[A-Z0-9]*(?:[-/]\\w+)?)b>", false);
const SKU = pyRegex("<b(\\d{6,}|[A-Z]{2,}\\d{4,})b>", false);
const BRAND_PREFIX = pyRegex(
  "^(Sony|Samsung|LG|Apple|HP|Dell|Canon|Nikon|Panasonic|Philips|Bose|JBL|Logitech|Microsoft|Intel|AMD|Asus|Acer|Lenovo|Toshiba|Epson|Brother|Xerox|Bosch|Makita|DeWalt|Nike|Adidas|Puma|Reebok|Under Armour)b>",
  true,
);
const SPECS: ReadonlyArray<readonly [string, RegExp]> = [
  ["megapixels", pyRegex("(\\d+\\.?\\d*)\\s*(?:mega\\s*pixel|mp)b>", true)],
  ["storage_gb", pyRegex("(\\d+)\\s*(?:gb|gigabyte)b>", true)],
  ["storage_tb", pyRegex("(\\d+\\.?\\d*)\\s*(?:tb|terabyte)b>", true)],
  ["screen_inch", pyRegex('(\\d+\\.?\\d*)\\s*(?:inch|in\\.|")<b>', true)],
  ["ram_gb", pyRegex("(\\d+)\\s*gb\\s*(?:ram|ddr|memory)b>", true)],
  ["watts", pyRegex("(\\d+)\\s*(?:watt|w)b>", true)],
  ["speed_ghz", pyRegex("(\\d+\\.?\\d*)\\s*ghzb>", true)],
];
const COLOR = pyRegex(
  "<b(black|white|silver|gold|red|blue|green|pink|gray|grey|purple|orange|yellow|brown|navy|titanium|graphite|midnight|space\\s*gray|rose\\s*gold)b>",
  true,
);
const SW_VERSION_T = "<b(?:v\\.?\\s*)?(\\d+(?:\\.\\d+)+)b>|<b((?:cs|cc)\\s*\\d+)b>|<b(20[0-2]\\d)b>";
const SW_EDITION_T =
  "<b(professional|pro|standard|enterprise|premium|basic|ultimate|home|personal|academic|student|unlimited|plus|lite|express|starter|essentials?)b>";
const SW_PLATFORM_T =
  "<b(windows?|win|mac(?:intosh)?|linux|unix|osx?|ios|android)b>|<b(win(?:/mac|\\\\mac))b>|<bfor\\s+(pc|mac)b>";
const SW_PART_T = "<b(\\d{5,})b>";
const SW_UPGRADE_T = "<b(upgrade|upg|update)b>";
const SW_VERSION = pyRegex(SW_VERSION_T, true);
const SW_EDITION = pyRegex(SW_EDITION_T, true);
const SW_PLATFORM = pyRegex(SW_PLATFORM_T, true);
const SW_PART = pyRegex(SW_PART_T, false);
const SW_UPGRADE = pyRegex(SW_UPGRADE_T, true);
const SW_SUBS: readonly RegExp[] = [
  pyRegex(SW_VERSION_T, true, true),
  pyRegex(SW_EDITION_T, true, true),
  pyRegex(SW_PLATFORM_T, true, true),
  pyRegex(SW_PART_T, false, true),
  pyRegex(SW_UPGRADE_T, true, true),
  pyRegex("\\([^)]*\\)", false, true),
  // `[^\w\s]`, spelled flat (JS classes do not nest).
  new RegExp(`[^\\p{L}\\p{N}_${PY_SPACE_CLASS}]`, "gu"),
];
const YEAR = pyRegex("<b(19|20)\\d{2}b>", false);
const DOI = pyRegex("10\\.\\d{4,}/\\S+", false);

const SW_STOP_WORDS = new Set([
  "the", "a", "an", "for", "and", "or", "with", "by", "from", "to",
  "in", "of", "-", "inc", "inc.", "llc", "corp", "software", "edition",
  "version", "ver", "cd", "dvd", "rom", "cd-rom", "dvd-rom",
  "jewel", "case", "package", "complete", "license", "media",
]);
const BIBLIO_SKIP = new Set(["the", "a", "an", "on", "in", "of", "for", "and", "to", "with"]);

/** `(m[1] or m[2] or m[3] or "")` of the first match, null when no match. */
function firstGroup(m: RegExpExecArray | null): string | null {
  if (m === null) return null;
  for (let g = 1; g < m.length; g++) if (m[g]) return m[g]!;
  return "";
}

// ---------------------------------------------------------------------------
// Row extractors (pure)
// ---------------------------------------------------------------------------

export interface ProductFeatures {
  readonly brand: string | null;
  readonly model: string | null;
  readonly sku: string | null;
  readonly color: string | null;
  /** `[name, value]` in Python's `_SPEC_PATTERNS` order. */
  readonly specs: ReadonlyArray<readonly [string, string]>;
  readonly confidence: number;
}

/** Python `extract_product_features` (minus `parenthetical`, which no column reads). */
export function extractProductFeatures(text: string): ProductFeatures {
  if (!text || pyStrip(text).length === 0) {
    return { brand: null, model: null, sku: null, color: null, specs: [], confidence: 0 };
  }
  let signals = 0;
  const b = BRAND_PREFIX.exec(text);
  const brand = b ? pyStrip(b[1]!) : null;
  if (brand !== null) signals += 1;
  const m = MODEL_NUMBER.exec(text);
  const model = m ? pyStrip(m[1]!) : null;
  if (model !== null) signals += 1;
  let sku: string | null = null;
  if (model === null) {
    const s = SKU.exec(text);
    if (s) {
      sku = pyStrip(s[1]!);
      signals += 0.5;
    }
  }
  const c = COLOR.exec(text);
  const color = c ? pyStrip(c[1]!).toLowerCase() : null;
  if (color !== null) signals += 0.5;
  const specs: Array<readonly [string, string]> = [];
  for (const [name, re] of SPECS) {
    const sm = re.exec(text);
    if (sm) {
      specs.push([name, sm[1]!]);
      signals += 0.5;
    }
  }
  return { brand, model, sku, color, specs, confidence: Math.min(1, signals / 4) };
}

const REGION_SUFFIXES = ["NA", "US", "EU", "UK", "CA", "AU", "JP"];
const COLOR_SUFFIXES = ["BK", "WH", "BF", "WF", "SL", "GR", "BL", "RD", "GD", "SV"];

/** Python `normalize_model`. */
export function normalizeModel(model: string | null | undefined): string | null {
  if (!model) return null;
  let n = model.toUpperCase().replace(/[- /]/g, "");
  const region = REGION_SUFFIXES.find((s) => n.endsWith(s));
  if (region) n = n.slice(0, n.length - region.length);
  const col = COLOR_SUFFIXES.find((s) => n.endsWith(s));
  if (col) {
    const stripped = n.slice(0, n.length - col.length);
    if (pyLen(stripped) >= 4) n = stripped;
  }
  return n;
}

export interface SoftwareFeatures {
  readonly nameNormalized: string | null;
  readonly version: string | null;
  readonly edition: string | null;
  readonly platform: string | null;
  readonly partNumber: string | null;
  readonly isUpgrade: boolean;
  readonly confidence: number;
}

/** Python `extract_software_features`; the confidence sums in Python's order. */
export function extractSoftwareFeaturesPure(text: string): SoftwareFeatures {
  if (!text || pyStrip(text).length === 0) {
    return {
      nameNormalized: null, version: null, edition: null, platform: null,
      partNumber: null, isUpgrade: false, confidence: 0,
    };
  }
  let signals = 0;
  const textLower = pyStrip(text.toLowerCase());
  const v = firstGroup(SW_VERSION.exec(text));
  const version = v === null ? null : pyStrip(v).toLowerCase();
  if (version !== null) signals += 1;
  const e = SW_EDITION.exec(text);
  let edition: string | null = null;
  if (e) {
    edition = pyStrip(e[1]!).toLowerCase();
    if (edition === "professional") edition = "pro";
    signals += 0.5;
  }
  const p = firstGroup(SW_PLATFORM.exec(text));
  let platform: string | null = null;
  if (p !== null) {
    platform = pyStrip(p).toLowerCase();
    if (platform.startsWith("win")) platform = "win";
    signals += 0.3;
  }
  const pn = SW_PART.exec(text);
  const partNumber = pn ? pn[1]! : null;
  if (partNumber !== null) signals += 0.5;
  const isUpgrade = SW_UPGRADE.test(text);
  if (isUpgrade) signals += 0.2;
  let name = textLower;
  for (const re of SW_SUBS) name = name.replace(re, " ");
  const words = pySplit(name).filter((w) => !SW_STOP_WORDS.has(w) && pyLen(w) > 1);
  const nameNormalized = words.length > 0 ? pyStrip(words.join(" ")) : null;
  if (nameNormalized && pyLen(nameNormalized) >= 3) signals += 1;
  return {
    nameNormalized, version, edition, platform, partNumber, isUpgrade,
    confidence: Math.min(1, signals / 3),
  };
}

export interface BiblioFeaturesExact {
  readonly year: string | null;
  readonly doi: string | null;
  readonly titleKey: string | null;
}

/** The first word of `text.lower().split()` not an article and longer than 2. */
export function biblioTitleKey(text: string): string | null {
  for (const w of pySplit(text.toLowerCase())) {
    if (!BIBLIO_SKIP.has(w) && pyLen(w) > 2) return w;
  }
  return null;
}

/** Python `extract_biblio_features`. */
export function extractBiblioFeaturesPure(text: string): BiblioFeaturesExact {
  const y = YEAR.exec(text);
  const d = DOI.exec(text);
  return { year: y ? y[0] : null, doi: d ? d[0] : null, titleKey: biblioTitleKey(text) };
}

const SW_WORDS = ["software", "license", "edition", "upgrade", "upg", "cd-rom", "dvd-rom", "download", "subscription"];
const HW_WORDS = ["megapixel", "mp", "ghz", "mhz", "watt", "inch", "battery", "wireless", "bluetooth"];

/** Python `_detect_product_subdomain` over the sample (pure). */
export function detectProductSubdomainFromSamplePure(sample: readonly string[]): "software" | "electronics" {
  let sw = 0;
  let hw = 0;
  for (const raw of sample) {
    const text = raw.toLowerCase();
    if (SW_WORDS.some((w) => text.includes(w))) sw += 1;
    if (SW_VERSION.test(text)) sw += 0.5;
    if (MODEL_NUMBER.test(text.toUpperCase())) hw += 1;
    if (HW_WORDS.some((w) => text.includes(w))) hw += 1;
  }
  return sw > hw ? "software" : "electronics";
}

// ---------------------------------------------------------------------------
// Column extraction: kernel first, pure port as the fallback
// ---------------------------------------------------------------------------

export interface DomainColumns {
  readonly kind: DomainExtractKind;
  /** column name -> one value per row (null for none). */
  readonly columns: Readonly<Record<string, ReadonlyArray<string | null>>>;
  /** `__extract_confidence__`, null for bibliographic. */
  readonly confidence: readonly number[] | null;
}

function extractRowPure(kind: DomainExtractKind, text: string): [Array<string | null>, number] {
  if (kind === "electronics") {
    const r = extractProductFeatures(text);
    const model = r.model ?? r.sku;
    let specs: string | null = null;
    if (r.specs.length > 0) specs = r.specs.map(([k, v]) => `${k}:${v}`).sort().join("|");
    return [
      [r.brand === null ? null : pyStrip(r.brand.toUpperCase()), model, normalizeModel(model), r.color, specs],
      r.confidence,
    ];
  }
  if (kind === "software") {
    const r = extractSoftwareFeaturesPure(text);
    return [[r.nameNormalized, r.version, r.edition, r.platform, r.partNumber], r.confidence];
  }
  return [[biblioTitleKey(text)], 0];
}

/** Pure-TS column extraction (the lean-core fallback and parity reference). */
export function extractDomainColumnsPure(kind: DomainExtractKind, texts: readonly string[]): DomainColumns {
  const names = DOMAIN_KIND_COLUMNS[kind];
  const cols: Array<Array<string | null>> = names.map(() => []);
  const confidence: number[] | null = kind === "bibliographic" ? null : [];
  for (const t of texts) {
    const [vals, c] = extractRowPure(kind, t);
    vals.forEach((v, i) => cols[i]!.push(v));
    confidence?.push(c);
  }
  return { kind, columns: Object.fromEntries(names.map((n, i) => [n, cols[i]!])), confidence };
}

/** Derived columns for one text column, through the shared kernel when registered. */
export function extractDomainColumns(kind: DomainExtractKind, texts: readonly string[]): DomainColumns {
  const backend = getDomainExtractBackend();
  // A NUL cannot cross the kernel's joined-string boundary; such a column takes
  // the pure port (same output).
  if (backend !== null && !texts.some((t) => t.includes("\u0000"))) {
    const out = backend.extract(kind, texts);
    const names = DOMAIN_KIND_COLUMNS[kind];
    return {
      kind,
      columns: Object.fromEntries(names.map((n, i) => [n, out.columns[i]!])),
      confidence: out.confidence,
    };
  }
  return extractDomainColumnsPure(kind, texts);
}

/** `_detect_product_subdomain` over the host's sample, kernel first. */
export function detectProductSubdomainFromSample(sample: readonly string[]): "software" | "electronics" {
  const backend = getDomainExtractBackend();
  if (backend !== null && !sample.some((t) => t.includes("\u0000"))) {
    return backend.detectProductSubdomain(sample) === "software" ? "software" : "electronics";
  }
  return detectProductSubdomainFromSamplePure(sample);
}

// ---------------------------------------------------------------------------
// Frame-level: Python `extract_features`
// ---------------------------------------------------------------------------

/** What Python's `DomainProfile` tells `extract_features`. */
export interface DomainExtractionPlan {
  readonly name: string;
  readonly textColumns: readonly string[];
  /** Column-name subdomain from detection; null/undefined lets the data decide. */
  readonly subdomain?: string | null;
}

export interface DomainExtractionResult {
  readonly rows: Row[];
  /** `__row_id__` of each row below the confidence threshold (else its index). */
  readonly lowConfidenceIds: number[];
  /** The resolved product subdomain, null for other domains. */
  readonly subdomain: string | null;
  /** The `__` columns attached, in Python's order. */
  readonly extractedColumns: readonly string[];
}

/**
 * Python `extract_features(df, domain, confidence_threshold)` over rows: product
 * data gets the electronics or software columns (subdomain from the plan, else
 * from the first 200 values of the text column), bibliographic data gets
 * `__title_key__`, anything else is returned unchanged.
 */
export function extractDomainFeatures(
  rows: readonly Row[],
  plan: DomainExtractionPlan,
  confidenceThreshold = 0.3,
): DomainExtractionResult {
  const copy = (): Row[] => rows.map((r) => ({ ...r }));
  const textCol = plan.textColumns[0];
  if (textCol === undefined) return { rows: copy(), lowConfidenceIds: [], subdomain: null, extractedColumns: [] };
  let kind: DomainExtractKind;
  let subdomain: string | null = null;
  if (plan.name === "product") {
    subdomain = plan.subdomain ?? null;
    if (subdomain === null) {
      const present = rows.length > 0 && Object.prototype.hasOwnProperty.call(rows[0], textCol);
      subdomain = present
        ? detectProductSubdomainFromSample(rows.slice(0, 200).map((r) => pyText(r[textCol])))
        : "electronics";
    }
    kind = subdomain === "software" ? "software" : "electronics";
  } else if (plan.name === "bibliographic") {
    if (rows.length > 0 && !Object.prototype.hasOwnProperty.call(rows[0], textCol)) {
      return { rows: copy(), lowConfidenceIds: [], subdomain: null, extractedColumns: [] };
    }
    kind = "bibliographic";
  } else {
    return { rows: copy(), lowConfidenceIds: [], subdomain: null, extractedColumns: [] };
  }
  const cols = extractDomainColumns(kind, rows.map((r) => pyText(r[textCol])));
  const names = [...DOMAIN_KIND_COLUMNS[kind], ...(cols.confidence ? [EXTRACT_CONFIDENCE_COL] : [])];
  const low: number[] = [];
  const out = rows.map((r, i) => {
    const o: Record<string, unknown> = { ...r };
    for (const n of DOMAIN_KIND_COLUMNS[kind]) o[n] = cols.columns[n]![i] ?? null;
    if (cols.confidence) {
      const c = cols.confidence[i]!;
      o[EXTRACT_CONFIDENCE_COL] = c;
      if (c < confidenceThreshold) {
        const rid = r["__row_id__"];
        low.push(typeof rid === "number" ? rid : i);
      }
    }
    return o as Row;
  });
  return { rows: out, lowConfidenceIds: low, subdomain, extractedColumns: names };
}

/** The profile auto-config reads for an extracted column. */
export interface ExtractedColumnProfile {
  readonly name: string;
  readonly nullCount: number;
  /** Distinct values, null counted as one (polars `n_unique`). */
  readonly nUnique: number;
  readonly nullRate: number;
  readonly cardinalityRatio: number;
}

/** Python auto-config's `null_rate` / `cardinality_ratio` for each column. */
export function profileExtractedColumns(
  rows: readonly Row[],
  columns: readonly string[],
): ExtractedColumnProfile[] {
  const h = rows.length;
  return columns.map((name) => {
    let nullCount = 0;
    const seen = new Set<unknown>();
    for (const r of rows) {
      const v = r[name];
      if (v === null || v === undefined) nullCount++;
      seen.add(v === undefined ? null : v);
    }
    return {
      name,
      nullCount,
      nUnique: seen.size,
      nullRate: h > 0 ? nullCount / h : 0,
      cardinalityRatio: h > 0 ? seen.size / h : 0,
    };
  });
}
