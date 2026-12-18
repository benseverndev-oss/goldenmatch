/**
 * scoreWasm.ts — synchronous, edge-safe loader for the score-wasm
 * string-similarity kernel (score-core + fs-core compiled to wasm).
 *
 * This is the SAME kernel the Python native path runs. `enableScoreWasm()`
 * registers it as the scorer backend, which reroutes `scoreMatrix` (the
 * per-block NxN field scorer) off the pure-TS scorers for every scorer in
 * `WASM_COVERED_SCORERS`; the pure-TS scorers stay the faithful fallback for the
 * rest and whenever the backend is cleared.
 *
 * The batteries entry (`goldenmatch`) registers it at import. Measured
 * 2026-12-11 on zero-config dedupe (5 fresh-process runs per cell): identical
 * clusters and pair scores to the pure-TS path at 2k/10k/50k rows and 4 extra
 * seeds; wall 1.4-1.9x faster at 10k-50k. The opt-in async `enableWasm()` in
 * `./wasm/` is the same kernel loaded from a separate artifact instead of
 * inlined bytes; both share `./wasm/scoreGlue.ts`.
 *
 * Edge-safe: no `node:*`. The wasm is inlined as base64 and instantiated
 * synchronously via `initSync`, on the FIRST score call, so registering it costs
 * nothing until scoring runs.
 */
import {
  initSync,
  score_matrix,
  score_pairs,
  domain_extract,
  domain_detect_product_subdomain,
  set_surname_idf,
  set_name_aliases,
  set_legal_forms,
  set_business_aliases,
  set_given_name_canonicals,
  refdata_transform_batch,
} from "./_wasm/scoreWasmBindings.js";
import { SCORE_WASM_BASE64 } from "./_wasm/scoreWasmBytes.js";
import { setScorerBackend } from "./wasm/backend.js";
import { injectScoreReferenceData, scorerBackendFrom } from "./wasm/scoreGlue.js";
import { setDomainExtractBackend, type DomainExtractBackend } from "./domainExtractBackend.js";

let initialized = false;

function base64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64); // browsers, Workers, Node >= 18: edge-safe
  const len = bin.length;
  const bytes = new Uint8Array(len);
  for (let i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function ensureInit(): void {
  if (initialized) return;
  initSync({ module: base64ToBytes(SCORE_WASM_BASE64) });
  // One module instance per bundle, so the first-wins reference tables are
  // injected exactly once, before the first score.
  injectScoreReferenceData({
    score_matrix,
    set_surname_idf,
    set_name_aliases,
    set_legal_forms,
    set_business_aliases,
    set_given_name_canonicals,
  });
  initialized = true;
}

/** Score every pair of `values` with one scorer via the shared kernel (row-major
 * NxN, the `scoreMatrix` contract). Throws for a scorer outside SCORER_ID. */
export const scoreWasmBackend = scorerBackendFrom(
  (values, sep, id) => {
    ensureInit();
    return score_matrix(values, sep, id);
  },
  (left, right, sep, id) => {
    ensureInit();
    return score_pairs(left, right, sep, id);
  },
  (values, transform) => {
    ensureInit();
    return refdata_transform_batch(values, transform);
  },
);

// Domain extraction crossing: the column goes in as one NUL-joined string; each
// derived column comes back NUL-joined with null as "" (extracted values are
// never empty), then the confidences as round-trip decimals. A text holding NUL
// cannot cross that way and takes the pure port (`domainExtract.ts`).
const SEP = "\u0000";

function splitColumn(joined: string, n: number): string[] {
  return n === 0 ? [] : joined.split(SEP);
}

export const domainExtractWasmBackend: DomainExtractBackend = {
  extract(kind, texts) {
    if (texts.some((t) => t.includes(SEP))) {
      throw new Error("domain_extract: a text holds NUL");
    }
    ensureInit();
    const n = texts.length;
    const out = domain_extract(kind, texts.join(SEP), SEP, n);
    const nStr = kind === "bibliographic" ? out.length : out.length - 1;
    const columns = out
      .slice(0, nStr)
      .map((c) => splitColumn(c, n).map((v) => (v === "" ? null : v)));
    const confidence =
      kind === "bibliographic" ? null : splitColumn(out[out.length - 1]!, n).map(Number);
    return { columns, confidence };
  },
  detectProductSubdomain(sample) {
    if (sample.some((t) => t.includes(SEP))) {
      throw new Error("domain_detect_product_subdomain: a text holds NUL");
    }
    ensureInit();
    return domain_detect_product_subdomain(sample.join(SEP), SEP, sample.length);
  },
};

/**
 * Route `scoreMatrix` onto the shared string-similarity kernel. Idempotent.
 * Registers only: the wasm compiles on the first score. Call
 * `disableScoreWasm()` to revert to the pure-TS scorers.
 */
export function enableScoreWasm(): void {
  setScorerBackend(scoreWasmBackend);
  // score-wasm also carries score-core's domain extraction (`domainExtract.ts`).
  setDomainExtractBackend(domainExtractWasmBackend);
}

/** Clear the scorer backend: back to the pure-TS scorers. */
export function disableScoreWasm(): void {
  setScorerBackend(null);
  setDomainExtractBackend(null);
}
