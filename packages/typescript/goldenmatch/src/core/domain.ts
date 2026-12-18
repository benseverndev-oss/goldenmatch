/**
 * domain.ts — Domain detection & lightweight feature extraction.
 * Edge-safe: no `node:` imports.
 *
 * Ports goldenmatch/core/domain.py. Detects the subject area (product,
 * person, bibliographic, company, generic) from column names and extracts
 * per-row features (brand, model, version, etc.) as extra columns.
 */

import type { Row } from "./types.js";
import {
  extractBiblioFeaturesPure,
  extractDomainFeatures,
  extractSoftwareFeaturesPure,
} from "./domainExtract.js";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface DomainProfile {
  readonly name: string;
  readonly confidence: number;
  readonly textColumns: readonly string[];
  readonly featureColumns: readonly string[];
  /** Product subdomain ("electronics" / "software") when known; otherwise
   *  `extractFeatures` decides from the data, as Python does. */
  readonly subdomain?: string | null;
}

/** Columns that extractFeatures may add to a Row (Python's
 *  `_DOMAIN_EXTRACTED_COLS`). Used by preflight Check 1 to identify "missing but
 *  producible" column references and auto-repair config.domain. */
export const DOMAIN_EXTRACTED_COLS: ReadonlySet<string> = new Set([
  "__title_key__",
  "__brand__",
  "__model__",
  "__model_norm__",
  "__color__",
  "__specs__",
  "__sw_name__",
  "__sw_version__",
  "__sw_edition__",
  "__sw_platform__",
  "__sw_part_num__",
  "__extract_confidence__",
]);

// ---------------------------------------------------------------------------
// Domain signature tables
// ---------------------------------------------------------------------------

type Signature = { readonly pattern: RegExp; readonly weight: number };

const PRODUCT_SIGNATURES: readonly Signature[] = [
  { pattern: /brand|manufacturer|mfr/i, weight: 2 },
  { pattern: /model/i, weight: 2 },
  { pattern: /sku|upc|ean|asin|mpn/i, weight: 3 },
  { pattern: /price|msrp|cost/i, weight: 1 },
  { pattern: /category|dept|department/i, weight: 1 },
  { pattern: /product|item/i, weight: 1 },
];

const PERSON_SIGNATURES: readonly Signature[] = [
  // Anchor must apply to every branch in the alternation. Without the
  // outer group, `/^first|first_name|fname/i` only anchors `first`;
  // `first_name` and `fname` would match anywhere in the column name.
  { pattern: /^(first|first_name|fname)/i, weight: 2 },
  { pattern: /^(last|last_name|lname|surname)/i, weight: 2 },
  { pattern: /full_name|person_name/i, weight: 2 },
  { pattern: /email/i, weight: 2 },
  { pattern: /phone|mobile|cell/i, weight: 1 },
  { pattern: /dob|birth|birthday/i, weight: 2 },
  { pattern: /ssn|nin/i, weight: 3 },
];

const BIBLIOGRAPHIC_SIGNATURES: readonly Signature[] = [
  { pattern: /^title$|article_title/i, weight: 2 },
  { pattern: /authors?|by_line/i, weight: 3 },
  { pattern: /year|pub_year|published/i, weight: 1 },
  { pattern: /venue|journal|conference/i, weight: 2 },
  { pattern: /doi|issn|isbn/i, weight: 3 },
  { pattern: /abstract/i, weight: 1 },
];

const COMPANY_SIGNATURES: readonly Signature[] = [
  { pattern: /company|employer|org(?!anization_id)/i, weight: 2 },
  { pattern: /industry|sector/i, weight: 2 },
  { pattern: /website|domain|url/i, weight: 1 },
  { pattern: /ein|duns|cik|lei/i, weight: 3 },
  { pattern: /hq|headquarters/i, weight: 1 },
];

// ---------------------------------------------------------------------------
// Detection
// ---------------------------------------------------------------------------

function scoreDomain(
  columns: readonly string[],
  signatures: readonly Signature[],
): number {
  let score = 0;
  for (const col of columns) {
    for (const sig of signatures) {
      if (sig.pattern.test(col)) {
        score += sig.weight;
        break;
      }
    }
  }
  return score;
}

function findMatchingColumns(
  columns: readonly string[],
  signatures: readonly Signature[],
): string[] {
  const hits: string[] = [];
  for (const col of columns) {
    if (signatures.some((s) => s.pattern.test(col))) {
      hits.push(col);
    }
  }
  return hits;
}

const TEXT_NAME_RE = /name|title|description|notes|text|body/i;

/**
 * Detect the domain of a dataset based on its column names.
 */
export function detectDomain(columns: readonly string[]): DomainProfile {
  const candidates: ReadonlyArray<{
    name: string;
    score: number;
    features: string[];
  }> = [
    {
      name: "product",
      score: scoreDomain(columns, PRODUCT_SIGNATURES),
      features: findMatchingColumns(columns, PRODUCT_SIGNATURES),
    },
    {
      name: "person",
      score: scoreDomain(columns, PERSON_SIGNATURES),
      features: findMatchingColumns(columns, PERSON_SIGNATURES),
    },
    {
      name: "bibliographic",
      score: scoreDomain(columns, BIBLIOGRAPHIC_SIGNATURES),
      features: findMatchingColumns(columns, BIBLIOGRAPHIC_SIGNATURES),
    },
    {
      name: "company",
      score: scoreDomain(columns, COMPANY_SIGNATURES),
      features: findMatchingColumns(columns, COMPANY_SIGNATURES),
    },
  ];

  let winner = candidates[0]!;
  for (const c of candidates) if (c.score > winner.score) winner = c;

  const MAX_SCORE = 10;
  const confidence =
    winner.score <= 0 ? 0 : Math.min(1, winner.score / MAX_SCORE);

  const textColumns = columns.filter((c) => TEXT_NAME_RE.test(c));

  if (winner.score === 0) {
    return {
      name: "generic",
      confidence: 0,
      textColumns,
      featureColumns: [],
    };
  }

  return {
    name: winner.name,
    confidence,
    textColumns,
    featureColumns: winner.features,
  };
}

// ---------------------------------------------------------------------------
// Feature extraction
// ---------------------------------------------------------------------------

/**
 * Annotate rows with domain-specific extracted columns: Python
 * `extract_features`. Product data gets `__brand__` / `__model__` /
 * `__model_norm__` / `__color__` / `__specs__` (or the `__sw_*__` columns for
 * software) plus `__extract_confidence__`; bibliographic data gets
 * `__title_key__`. The text column is `profile.textColumns[0]`. Runs on
 * score-core's kernel when score-wasm is registered (`domainExtract.ts`).
 * Returns enriched rows plus the low-confidence row ids (`__row_id__`, else
 * the row index).
 */
export function extractFeatures(
  rows: readonly Row[],
  profile: DomainProfile,
  confidenceThreshold: number = 0.3,
): { rows: Row[]; lowConfidenceIds: readonly number[] } {
  if (profile.name === "generic" || profile.confidence === 0) {
    return { rows: rows.map((r) => ({ ...r })), lowConfidenceIds: [] };
  }
  const r = extractDomainFeatures(
    rows,
    { name: profile.name, textColumns: profile.textColumns, subdomain: profile.subdomain ?? null },
    confidenceThreshold,
  );
  return { rows: r.rows, lowConfidenceIds: r.lowConfidenceIds };
}

// ---------------------------------------------------------------------------
// Software product feature extraction (gap 3 — ports
// goldenmatch/core/domain.py extract_software_features)
// ---------------------------------------------------------------------------

export interface SoftwareExtractionResult {
  readonly nameNormalized: string | null;
  readonly version: string | null;
  readonly edition: string | null;
  readonly platform: string | null;
  readonly partNumber: string | null;
  readonly isUpgrade: boolean;
  readonly confidence: number;
}

/**
 * Extract structured features from a software product title. Exact port of
 * Python ``extract_software_features`` (`domainExtract.ts`, pinned to the
 * Python-emitted vectors).
 */
export function extractSoftwareFeatures(text: string): SoftwareExtractionResult {
  return extractSoftwareFeaturesPure(text);
}

// ---------------------------------------------------------------------------
// Bibliographic feature extraction (gap 3 — ports extract_biblio_features)
// ---------------------------------------------------------------------------

export interface BiblioFeatures {
  readonly year: string | null;
  readonly doi: string | null;
  readonly titleKey: string | null;
}

/**
 * Extract features (year, DOI, first significant title word) from
 * bibliographic text. Exact port of Python ``extract_biblio_features``.
 */
export function extractBiblioFeatures(text: string): BiblioFeatures {
  return extractBiblioFeaturesPure(text);
}

// ---------------------------------------------------------------------------
// Product subdomain detection (gap 3 — ports detect_domain's subdomain branch)
// ---------------------------------------------------------------------------

/**
 * Detect the product subdomain ("software" vs "electronics") from column
 * names. Returns null when the columns give no signal. Mirrors the subdomain
 * branch of Python ``detect_domain``.
 */
export function detectProductSubdomain(columns: readonly string[]): string | null {
  const colsLower = columns.map((c) => c.toLowerCase());
  const swSignals = colsLower.filter((c) =>
    ["software", "version", "license", "publisher"].some((p) => c.includes(p)),
  ).length;
  const hwSignals = colsLower.filter((c) =>
    ["brand", "model", "sku", "upc", "ean", "weight", "dimensions"].some((p) =>
      c.includes(p),
    ),
  ).length;
  if (swSignals > hwSignals) return "software";
  if (hwSignals > 0) return "electronics";
  return null;
}
