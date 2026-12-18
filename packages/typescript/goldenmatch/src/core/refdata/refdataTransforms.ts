/**
 * refdataTransforms.ts — `legal_form_strip` and `address_normalize`, the
 * reference-data matchkey transforms Python's auto-config emits for company
 * and address columns. Edge-safe: no `node:` imports.
 *
 * Their one owner is the Rust `transforms-core` crate (`src/refdata.rs`,
 * decision AC-4 of `docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md`).
 * When the score-wasm backend is registered (the batteries default) every call
 * goes there; this file's pure port is the lean-core fallback (D5), held to the
 * same golden vectors the pure Python fallback writes
 * (`transforms-core/tests/fixtures/refdata_transforms_golden.json`,
 * `tests/parity/refdata-transforms.parity.test.ts`).
 *
 * The data (`refdataTransformsData.ts`) is generated from the JSON files that
 * ship in the goldenmatch wheel (curated legal-form suffixes, USPS Publication
 * 28 abbreviations; no license restriction), so it is always present.
 *
 * Python `re` semantics, spelled out (the Rust module does the same):
 * `\s` is Python's whitespace set (it counts U+001C..U+001F and not U+FEFF, unlike
 * JS `\s`), `\w` is general category L or N plus `_`, `\d` is category Nd, and
 * IGNORECASE against an ASCII letter also accepts the four code points Python
 * folds onto ASCII (`İ`/`ı` -> i, `ſ` -> s, Kelvin sign -> k). JS `\p{..}` tables
 * follow the engine's Unicode version, which can differ from Python's on
 * code points assigned since; the goldens use none of those.
 */
import { getScorerBackend } from "../wasm/backend.js";
import { ADDRESS_CANONICAL, LEGAL_FORM_STRIP_VARIANTS } from "./refdataTransformsData.js";

export const REFDATA_TRANSFORMS: ReadonlySet<string> = new Set([
  "legal_form_strip",
  "address_normalize",
]);

/** The data is embedded, so these transforms can always run on the TS host. */
export function refdataTransformsAvailable(): boolean {
  return LEGAL_FORM_STRIP_VARIANTS.length > 0 && ADDRESS_CANONICAL.size > 0;
}

// ---------------------------------------------------------------------------
// Python character classes
// ---------------------------------------------------------------------------

function isPySpace(c: string): boolean {
  const cp = c.codePointAt(0)!;
  return (
    (cp >= 0x09 && cp <= 0x0d) ||
    (cp >= 0x1c && cp <= 0x20) ||
    cp === 0x85 ||
    cp === 0xa0 ||
    cp === 0x1680 ||
    (cp >= 0x2000 && cp <= 0x200a) ||
    cp === 0x2028 ||
    cp === 0x2029 ||
    cp === 0x202f ||
    cp === 0x205f ||
    cp === 0x3000
  );
}

const WORD_RE = /^[\p{L}\p{N}_]$/u;
const DECIMAL_RE = /^\p{Nd}$/u;
const isPyWord = (c: string): boolean => WORD_RE.test(c);
const isPyDecimal = (c: string): boolean => DECIMAL_RE.test(c);

const IC_EXTRA: Readonly<Record<string, string>> = {
  "\u0130": "i",
  "\u0131": "i",
  "\u017f": "s",
  "\u212a": "k",
};

/** Input char `c` vs ASCII pattern char `p` under Python's `re.IGNORECASE`. */
function icEq(c: string, p: string): boolean {
  if (c === p) return true;
  if (!/^[A-Za-z]$/.test(p)) return false;
  const lp = p.toLowerCase();
  if (c.length === 1 && c.charCodeAt(0) < 0x80) return c.toLowerCase() === lp;
  return IC_EXTRA[c] === lp;
}

/** `[A-Za-z0-9]` under IGNORECASE. */
function isIcAsciiAlnum(c: string): boolean {
  return /^[A-Za-z0-9]$/.test(c) || c in IC_EXTRA;
}

function pyStrip(chars: readonly string[]): string[] {
  let a = 0;
  let b = chars.length;
  while (a < b && isPySpace(chars[a]!)) a++;
  while (b > a && isPySpace(chars[b - 1]!)) b--;
  return chars.slice(a, b);
}

/** `re.sub(r"\s+", " ", v).strip()`. */
function normalizeWhitespace(chars: readonly string[]): string[] {
  const out: string[] = [];
  let inSpace = false;
  for (const c of chars) {
    if (isPySpace(c)) {
      inSpace = true;
    } else {
      if (inSpace && out.length > 0) out.push(" ");
      inSpace = false;
      out.push(c);
    }
  }
  return out;
}

// ---------------------------------------------------------------------------
// legal_form_strip (pure fallback)
// ---------------------------------------------------------------------------

const isLeadSep = (c: string): boolean => isPySpace(c) || c === "," || c === "-" || c === ".";
const isTrailSep = (c: string): boolean => isPySpace(c) || c === "." || c === ",";

/** Code-point index where one `pattern.sub` of the strip regex starts, or -1
 *  (see `strip_match_start` in transforms-core for why this is exact). */
function stripMatchStart(chars: readonly string[]): number {
  const n = chars.length;
  const trail = new Array<boolean>(n + 1).fill(false);
  trail[n] = true;
  for (let k = n - 1; k >= 0; k--) trail[k] = trail[k + 1]! && isTrailSep(chars[k]!);
  let i = 0;
  while (i < n) {
    if (!isLeadSep(chars[i]!)) {
      i++;
      continue;
    }
    let j = i;
    while (j < n && isLeadSep(chars[j]!)) j++;
    for (const v of LEGAL_FORM_STRIP_VARIANTS) {
      const len = v.length; // ASCII
      if (j + len > n || !trail[j + len]) continue;
      let ok = true;
      for (let k = 0; k < len; k++) {
        if (!icEq(chars[j + k]!, v[k]!)) {
          ok = false;
          break;
        }
      }
      if (ok) return i;
    }
    i = j;
  }
  return -1;
}

/** Pure port of `refdata.business.strip_legal_form`. */
export function legalFormStripPure(value: string): string {
  let cleaned = normalizeWhitespace(Array.from(value));
  if (cleaned.length === 0) return "";
  for (let pass = 0; pass < 4; pass++) {
    const at = stripMatchStart(cleaned);
    const next = at >= 0 ? pyStrip(cleaned.slice(0, at)) : cleaned;
    const same = next.length === cleaned.length;
    if (same || next.length === 0) {
      if (next.length > 0) cleaned = next;
      break;
    }
    cleaned = next;
  }
  return cleaned.join("");
}

// ---------------------------------------------------------------------------
// address_normalize (pure fallback)
// ---------------------------------------------------------------------------

/** `(?<![A-Za-z0-9])#\s*(\d+)` -> `apt \1` (IGNORECASE). */
function rewriteUnitPound(chars: readonly string[]): string[] {
  const n = chars.length;
  const out: string[] = [];
  let i = 0;
  while (i < n) {
    if (chars[i] === "#" && (i === 0 || !isIcAsciiAlnum(chars[i - 1]!))) {
      let j = i + 1;
      while (j < n && isPySpace(chars[j]!)) j++;
      let k = j;
      while (k < n && isPyDecimal(chars[k]!)) k++;
      if (k > j) {
        out.push(..."apt ", ...chars.slice(j, k));
        i = k;
        continue;
      }
    }
    out.push(chars[i]!);
    i++;
  }
  return out;
}

function icWordAt(chars: readonly string[], k: number, word: string): number {
  if (k + word.length > chars.length) return -1;
  for (let t = 0; t < word.length; t++) if (!icEq(chars[k + t]!, word[t]!)) return -1;
  return k + word.length;
}

/** `\bP\.?\s*O\.?\s*Box\b` (IGNORECASE) at `i`, without the `\b`s: end or -1. */
function poBoxAt(chars: readonly string[], i: number): number {
  const n = chars.length;
  const dotSpaces = (k: number): number => {
    if (k < n && chars[k] === ".") k++;
    while (k < n && isPySpace(chars[k]!)) k++;
    return k;
  };
  let k = icWordAt(chars, i, "p");
  if (k < 0) return -1;
  k = icWordAt(chars, dotSpaces(k), "o");
  if (k < 0) return -1;
  return icWordAt(chars, dotSpaces(k), "box");
}

function subBounded(
  chars: readonly string[],
  rep: string,
  at: (c: readonly string[], i: number) => number,
): string[] {
  const n = chars.length;
  const out: string[] = [];
  let i = 0;
  while (i < n) {
    if (i === 0 || !isPyWord(chars[i - 1]!)) {
      const end = at(chars, i);
      if (end >= 0 && (end === n || !isPyWord(chars[end]!))) {
        out.push(...rep);
        i = end;
        continue;
      }
    }
    out.push(chars[i]!);
    i++;
  }
  return out;
}

function normalizeToken(t: string): string {
  return t.replace(/^[.,;:#-]+/, "").replace(/[.,;:]+$/, "").toLowerCase();
}

/** Pure port of `refdata.addresses.normalize_address`. */
export function addressNormalizePure(value: string): string {
  const cleaned = pyStrip(Array.from(value));
  if (cleaned.length === 0) return "";
  let chars = rewriteUnitPound(cleaned);
  chars = subBounded(chars, "PO Box", poBoxAt);
  chars = subBounded(chars, "PO Box", (c, i) => icWordAt(c, i, "pobox"));
  const out: string[] = [];
  let tok: string[] = [];
  const flush = (): void => {
    if (tok.length > 0) {
      const norm = normalizeToken(tok.join(""));
      if (norm !== "") out.push(ADDRESS_CANONICAL.get(norm) ?? norm);
      tok = [];
    }
  };
  for (const c of chars) {
    if (isPySpace(c) || c === ",") flush();
    else tok.push(c);
  }
  flush();
  return out.join(" ");
}

// ---------------------------------------------------------------------------
// Routing: the kernel when registered, else the pure port
// ---------------------------------------------------------------------------

let _kernelCalls = 0;

/** How many times the transforms-core kernel was called (tests count routing). */
export function refdataKernelCalls(): number {
  return _kernelCalls;
}

export function resetRefdataKernelCalls(): void {
  _kernelCalls = 0;
}

function pure(name: string): (v: string) => string {
  if (name === "legal_form_strip") return legalFormStripPure;
  if (name === "address_normalize") return addressNormalizePure;
  throw new Error(`not a refdata transform: ${name}`);
}

/** One refdata transform over a column; nulls stay null. One kernel call. */
export function refdataTransformColumn(
  values: readonly (string | null)[],
  name: string,
): (string | null)[] {
  const fn = pure(name);
  const kernel = getScorerBackend()?.refdataTransformBatch;
  if (kernel === undefined) return values.map((v) => (v === null ? null : fn(v)));
  const present: string[] = [];
  for (const v of values) if (v !== null) present.push(v);
  _kernelCalls++;
  const done = kernel(present, name);
  let k = 0;
  return values.map((v) => (v === null ? null : done[k++]!));
}

/** One refdata transform on one value (the per-row transform path). */
export function refdataTransform(value: string, name: string): string {
  return refdataTransformColumn([value], name)[0]!;
}
