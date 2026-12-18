/**
 * adapter.ts — adapt the goldenflow-wasm wasm-bindgen exports to a
 * FlowWasmBackend. Shared by the async opt-in loader (./loader.ts, the
 * separately built artifact) and the embedded batteries backend (./embedded.ts,
 * the base64-inlined module), so both expose the SAME marshaling. Edge-safe: no
 * node:*, no import.meta.url, no glue import here.
 */
import type { FlowWasmBackend } from "./backend.js";

/** The wasm-bindgen exports the adapter reads (both glue builds provide them). */
export type FlowGlue = {
  cc_validate: (s: string) => boolean;
  cc_format: (s: string) => string | undefined;
  cc_mask: (s: string) => string | undefined;
  iban_validate: (s: string) => boolean;
  iban_format: (s: string) => string | undefined;
  isbn_validate: (s: string) => boolean;
  isbn_normalize: (s: string) => string | undefined;
  ean_validate: (s: string) => boolean;
  vat_validate: (s: string) => boolean;
  vat_format: (s: string) => string | undefined;
  swift_validate: (s: string) => boolean;
  swift_format: (s: string) => string | undefined;
  aba_validate: (s: string) => boolean;
  imei_validate: (s: string) => boolean;
  isin_validate: (s: string) => boolean;
  cusip_validate: (s: string) => boolean;
  npi_validate: (s: string) => boolean;
  luhn_validate: (s: string) => boolean;
  cc_brand: (s: string) => string | undefined;
  name_transliterate: (s: string) => string;
  name_script: (s: string) => string;
  name_initials: (s: string) => string;
  strip_middle: (s: string) => string;
  strip_titles: (s: string) => string;
  strip_suffixes: (s: string) => string;
  name_proper: (s: string) => string;
  nickname_standardize: (s: string) => string;
  has_initial: (s: string) => boolean;
  split_name: (s: string) => string[];
  split_name_reverse: (s: string) => string[];
  merge_name: (first: string | undefined, last: string | undefined) => string | undefined;
  ssn_format: (s: string) => string;
  ssn_mask: (s: string) => string;
  ein_format: (s: string) => string;
  phone_digits: (s: string) => string;
  // The joined column crosses as UTF-8 bytes (see the column-crossing note below).
  // Outputs come back concatenated; `ends` receives each value's end offset.
  phone_digits_joined: (joined: Uint8Array, ends: Uint32Array) => string | undefined;
  parse_date_joined: (joined: Uint8Array) => Int32Array;
  strip_titles_joined: (joined: Uint8Array) => string;
  null_standardize_joined: (joined: Uint8Array) => Uint8Array;
  apply_chain_joined: (
    joined: Uint8Array,
    names: string[],
  ) => { text: string; changed: Uint32Array; free(): void };
  company_normalize: (s: string) => string | undefined;
  company_strip_legal: (s: string) => string | undefined;
  company_extract_legal: (s: string) => string | undefined;
  email_lowercase: (s: string) => string;
  email_normalize: (s: string) => string;
  email_canonical: (s: string) => string;
  email_mask: (s: string) => string | undefined;
  email_extract_domain: (s: string) => string | undefined;
  email_validate: (s: string) => boolean | undefined;
  soundex: (s: string) => string;
  double_metaphone_primary: (s: string) => string;
  double_metaphone_alt: (s: string) => string;
  url_normalize: (s: string) => string | undefined;
  url_extract_domain: (s: string) => string | undefined;
  url_strip_tracking: (s: string) => string | undefined;
  url_strip_www: (s: string) => string | undefined;
  url_canonical: (s: string) => string | undefined;
  currency_strip: (s: string) => number | undefined;
  percentage_normalize: (s: string) => number | undefined;
  // Rust `Option<i64>` crosses wasm-bindgen as a BigInt (not a number).
  to_integer: (s: string) => bigint | undefined;
  comma_decimal: (s: string) => number | undefined;
  scientific_to_decimal: (s: string) => number | undefined;
  fraction_to_decimal: (s: string) => number | undefined;
  roman_to_int: (s: string) => number | undefined;
  ordinal_to_int: (s: string) => number | undefined;
  round_value: (x: number, n: number) => number;
  clamp_value: (x: number, minVal: number, maxVal: number) => number;
  abs_value: (x: number) => number;
  fill_zero: (x: number | undefined) => number;
  boolean_normalize: (s: string) => boolean | undefined;
  gender_standardize: (s: string) => string;
  null_standardize: (s: string) => string | undefined;
  category_normalize_key: (s: string) => string;
  address_standardize: (s: string) => string;
  address_expand: (s: string) => string;
  state_abbreviate: (s: string) => string;
  state_expand: (s: string) => string;
  zip_normalize: (s: string) => string;
  country_standardize: (s: string) => string;
  unit_normalize: (s: string) => string;
  split_address: (s: string) => (string | null)[];
  strip: (s: string) => string;
  collapse_whitespace: (s: string) => string;
  normalize_quotes: (s: string) => string;
  normalize_line_endings: (s: string) => string;
  remove_html_tags: (s: string) => string;
  remove_urls: (s: string) => string;
  remove_digits: (s: string) => string;
  remove_punctuation: (s: string) => string;
  remove_emojis: (s: string) => string;
  extract_numbers: (s: string) => string;
  truncate: (s: string, n: number) => string;
  pad_left: (s: string, width: number, pad: string) => string;
  pad_right: (s: string, width: number, pad: string) => string;
  lowercase: (s: string) => string;
  uppercase: (s: string) => string;
  title_case: (s: string) => string;
  normalize_unicode: (s: string) => string;
  fix_mojibake: (s: string) => string;
  fuzz_ratio: (a: string, b: string) => number;
  // wasm-bindgen `Vec<i32>` maps to `Int32Array`; `Vec<String>` in/out map to
  // `string[]`.
  build_canonical_map: (
    values: string[],
    counts: Int32Array,
    freqThreshold: number,
    matchThreshold: number,
  ) => string[];
  // Fused chain: `Vec<String>` in, a `ChainOut` class out (wasm-bindgen getters
  // `values` -> `string[]`, `changed` -> `Uint32Array`).
  apply_chain: (
    values: string[],
    names: string[],
  ) => { values: string[]; changed: Uint32Array };
  fusable_kernel_names: () => string[];
  // Auto-detect type inference: `(string | null)[]` sample + hint -> bare type.
  // wasm-bindgen `Vec<JsValue>` maps to a JS array; the TS caller passes
  // trimmed non-null strings.
  infer_type: (values: (string | null)[], hint: string) => string;
};

/*
 * Column crossings: one column goes over as ONE NUL-joined string (one UTF-8
 * encode instead of one marshal per element) and comes back the same way, except
 * `phone_digits`, whose outputs come back concatenated with one end offset per
 * value (see `sliceAt`). No
 * pre-scan for a NUL inside a value: the kernel splits on NUL, so such a value
 * comes back as extra pieces and the length check below declines (`null`; for
 * `phone_digits` the kernel counts the pieces and returns `undefined`), and
 * the caller falls back to the per-value path. That check replaces an
 * `includes("\0")` pass over every value (about 8 ms per 1M values).
 *
 * The joined string goes in as `TextEncoder.encode` bytes: wasm-bindgen copies a
 * byte array with one memcpy, but encodes a string argument with a per-char JS
 * loop, which cost more than the kernel itself (~10 ms vs ~1 ms per 1M phone
 * numbers).
 */
const encoder = new TextEncoder();
const joinBytes = (values: readonly string[]): Uint8Array => encoder.encode(values.join("\0"));

/** Cut a concatenated kernel output into one string per value at the end
 * offsets the kernel wrote (UTF-16 units). One `slice` per value is about 40%
 * cheaper than `split("\0")` over a NUL-joined decode (~19 vs ~33 ms per 1M). */
function sliceAt(text: string, ends: Uint32Array): string[] {
  const out = new Array<string>(ends.length);
  let start = 0;
  for (let i = 0; i < ends.length; i++) {
    const end = ends[i]!;
    out[i] = text.slice(start, end);
    start = end;
  }
  return out;
}

/** Wrap the glue exports as a FlowWasmBackend. Building the object touches no
 * wasm export; each method calls into the module only when invoked. */
export function adaptGlue(glue: FlowGlue): FlowWasmBackend {
  return {
    ccValidate: (s) => glue.cc_validate(s),
    ccFormat: (s) => glue.cc_format(s),
    ccMask: (s) => glue.cc_mask(s),
    ibanValidate: (s) => glue.iban_validate(s),
    ibanFormat: (s) => glue.iban_format(s),
    isbnValidate: (s) => glue.isbn_validate(s),
    isbnNormalize: (s) => glue.isbn_normalize(s),
    eanValidate: (s) => glue.ean_validate(s),
    vatValidate: (s) => glue.vat_validate(s),
    vatFormat: (s) => glue.vat_format(s),
    swiftValidate: (s) => glue.swift_validate(s),
    swiftFormat: (s) => glue.swift_format(s),
    abaValidate: (s) => glue.aba_validate(s),
    imeiValidate: (s) => glue.imei_validate(s),
    isinValidate: (s) => glue.isin_validate(s),
    cusipValidate: (s) => glue.cusip_validate(s),
    npiValidate: (s) => glue.npi_validate(s),
    luhnValidate: (s) => glue.luhn_validate(s),
    ccBrand: (s) => glue.cc_brand(s),
    nameTransliterate: (s) => glue.name_transliterate(s),
    nameScript: (s) => glue.name_script(s),
    nameInitials: (s) => glue.name_initials(s),
    stripMiddle: (s) => glue.strip_middle(s),
    stripTitles: (s) => glue.strip_titles(s),
    stripSuffixes: (s) => glue.strip_suffixes(s),
    nameProper: (s) => glue.name_proper(s),
    nicknameStandardize: (s) => glue.nickname_standardize(s),
    hasInitial: (s) => glue.has_initial(s),
    splitName: (s) => glue.split_name(s),
    splitNameReverse: (s) => glue.split_name_reverse(s),
    mergeName: (first, last) => glue.merge_name(first ?? undefined, last ?? undefined),
    ssnFormat: (s) => glue.ssn_format(s),
    ssnMask: (s) => glue.ssn_mask(s),
    einFormat: (s) => glue.ein_format(s),
    phoneDigits: (s) => glue.phone_digits(s),
    phoneDigitsColumn: (values) => {
      if (values.length === 0) return [];
      const ends = new Uint32Array(values.length);
      const text = glue.phone_digits_joined(joinBytes(values), ends);
      return text === undefined ? null : sliceAt(text, ends);
    },
    parseDateColumn: (values) => {
      if (values.length === 0) return new Int32Array(0);
      const out = glue.parse_date_joined(joinBytes(values));
      return out.length === values.length ? out : null;
    },
    stripTitlesColumn: (values) => {
      if (values.length === 0) return [];
      const out = glue.strip_titles_joined(joinBytes(values)).split("\0");
      return out.length === values.length ? out : null;
    },
    nullStandardizeColumn: (values) => {
      if (values.length === 0) return new Uint8Array(0);
      const out = glue.null_standardize_joined(joinBytes(values));
      return out.length === values.length ? out : null;
    },
    applyChainJoined: (values, names) => {
      if (values.length === 0) return { values: [], changed: names.map(() => 0) };
      const out = glue.apply_chain_joined(joinBytes(values), names);
      try {
        const vals = out.text.split("\0");
        return vals.length === values.length
          ? { values: vals, changed: Array.from(out.changed) }
          : null;
      } finally {
        out.free();
      }
    },
    companyNormalize: (s) => glue.company_normalize(s),
    companyStripLegal: (s) => glue.company_strip_legal(s),
    companyExtractLegal: (s) => glue.company_extract_legal(s),
    emailLowercase: (s) => glue.email_lowercase(s),
    emailNormalize: (s) => glue.email_normalize(s),
    emailCanonical: (s) => glue.email_canonical(s),
    emailMask: (s) => glue.email_mask(s),
    emailExtractDomain: (s) => glue.email_extract_domain(s),
    emailValidate: (s) => glue.email_validate(s) ?? false,
    soundex: (s) => glue.soundex(s),
    doubleMetaphonePrimary: (s) => glue.double_metaphone_primary(s),
    doubleMetaphoneAlt: (s) => glue.double_metaphone_alt(s),
    urlNormalize: (s) => glue.url_normalize(s),
    urlExtractDomain: (s) => glue.url_extract_domain(s),
    urlStripTracking: (s) => glue.url_strip_tracking(s),
    urlStripWww: (s) => glue.url_strip_www(s),
    urlCanonical: (s) => glue.url_canonical(s),
    currencyStrip: (s) => glue.currency_strip(s),
    percentageNormalize: (s) => glue.percentage_normalize(s),
    // i64 -> BigInt over wasm-bindgen; the column holds JS numbers (the pure-TS
    // `toIntegerTs` contract), so narrow here. Before this the wasm leg returned
    // `42n` where pure-TS returned `42`, unseen because the wasm parity legs were
    // always skipped (see tests/_wasm_built.ts).
    toInteger: (s) => {
      const r = glue.to_integer(s);
      return r === undefined ? undefined : Number(r);
    },
    fractionToDecimal: (s) => glue.fraction_to_decimal(s),
    romanToInt: (s) => glue.roman_to_int(s),
    ordinalToInt: (s) => glue.ordinal_to_int(s),
    commaDecimal: (s) => glue.comma_decimal(s),
    scientificToDecimal: (s) => glue.scientific_to_decimal(s),
    roundValue: (x, n) => glue.round_value(x, n),
    clampValue: (x, minVal, maxVal) => glue.clamp_value(x, minVal, maxVal),
    absValue: (x) => glue.abs_value(x),
    fillZero: (x) => glue.fill_zero(x),
    booleanNormalize: (s) => glue.boolean_normalize(s),
    genderStandardize: (s) => glue.gender_standardize(s),
    nullStandardize: (s) => glue.null_standardize(s),
    categoryNormalizeKey: (s) => glue.category_normalize_key(s),
    addressStandardize: (s) => glue.address_standardize(s),
    addressExpand: (s) => glue.address_expand(s),
    stateAbbreviate: (s) => glue.state_abbreviate(s),
    stateExpand: (s) => glue.state_expand(s),
    zipNormalize: (s) => glue.zip_normalize(s),
    countryStandardize: (s) => glue.country_standardize(s),
    unitNormalize: (s) => glue.unit_normalize(s),
    splitAddress: (s) => glue.split_address(s),
    strip: (s) => glue.strip(s),
    collapseWhitespace: (s) => glue.collapse_whitespace(s),
    normalizeQuotes: (s) => glue.normalize_quotes(s),
    normalizeLineEndings: (s) => glue.normalize_line_endings(s),
    removeHtmlTags: (s) => glue.remove_html_tags(s),
    removeUrls: (s) => glue.remove_urls(s),
    removeDigits: (s) => glue.remove_digits(s),
    removePunctuation: (s) => glue.remove_punctuation(s),
    removeEmojis: (s) => glue.remove_emojis(s),
    extractNumbers: (s) => glue.extract_numbers(s),
    truncate: (s, n) => glue.truncate(s, n),
    padLeft: (s, width, pad) => glue.pad_left(s, width, pad),
    padRight: (s, width, pad) => glue.pad_right(s, width, pad),
    lowercase: (s) => glue.lowercase(s),
    uppercase: (s) => glue.uppercase(s),
    titleCase: (s) => glue.title_case(s),
    normalizeUnicode: (s) => glue.normalize_unicode(s),
    fixMojibake: (s) => glue.fix_mojibake(s),
    fuzzRatio: (a, b) => glue.fuzz_ratio(a, b),
    buildCanonicalMap: (values, counts, freqThreshold, matchThreshold) =>
      glue.build_canonical_map(values, Int32Array.from(counts), freqThreshold, matchThreshold),
    applyChain: (values, names) => {
      const out = glue.apply_chain(values, names);
      return { values: out.values, changed: Array.from(out.changed) };
    },
    fusableKernelNames: () => glue.fusable_kernel_names(),
    inferType: (values, hint) => glue.infer_type(values, hint),
  };

}
