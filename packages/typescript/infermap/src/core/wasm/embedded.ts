/**
 * embedded.ts: the synchronous, edge-safe infermap-core backend. The batteries
 * `infermap` entry registers it at import; `enableInfermapWasm()`
 * (`infermap/core/wasm`) and the MCP server register the same one.
 *
 * Same pattern as goldenpipe's embedded.ts: the wasm is base64-inlined
 * (src/core/_wasm/infermapWasmBytes.ts, built by scripts/build_embedded_wasm.mjs)
 * and compiled with `initSync` on the FIRST kernel call, never at import. No
 * `node:*`, no fetch, no import.meta.url, so no call ever runs before an async
 * load resolves.
 *
 * In dist the base64 is NOT inlined into each bundle: tsup.config.ts marks the
 * bytes module external and scripts/trim_dist.mjs points every bundle at the one
 * dist/core/wasm/infermap_wasm_bytes.cjs, so the npm package ships the wasm once.
 * `infermap/core` never imports this module and stays wasm-free.
 */
import { decodeWasmBase64 } from "goldenmatch-wasm-runtime";
import type { DetectionResult } from "goldencheck-types";
import * as glue from "../_wasm/infermapWasmBindings.js";
import { INFERMAP_WASM_BASE64 } from "../_wasm/infermapWasmBytes.js";
import { setInfermapBackend, type InfermapBackend, type RawLayerDetection } from "./backend.js";

let initialized = false;

/**
 * Compile the module now. With no argument, from the embedded bytes; with
 * `bytes`, from a caller-supplied build of infermap-wasm (enableInfermapWasm's
 * wasmBytes / wasmUrl / wasmBase64 options). Throws if the runtime refuses to
 * compile wasm (Cloudflare Workers).
 */
export function initEmbeddedWasm(bytes?: Uint8Array): void {
  glue.initSync({ module: bytes ?? decodeWasmBase64(INFERMAP_WASM_BASE64) });
  initialized = true;
}

function ensureInit(): void {
  if (!initialized) initEmbeddedWasm();
}

/** The embedded backend object (exported for the parity / routing tests). */
export const embeddedInfermapBackend: InfermapBackend = {
  detectDomain(columns, domains, minScore) {
    ensureInit();
    // One JSON crossing per call (perf-audit lesson).
    const input = JSON.stringify({ columns, domains, min_score: minScore });
    return JSON.parse(glue.detect_domain_json(input)) as DetectionResult;
  },
  detectIdentityLayers(columns, roles, typeHints, minScore) {
    ensureInit();
    const input = JSON.stringify({ columns, roles, type_hints: typeHints, min_score: minScore });
    return JSON.parse(glue.detect_identity_layers_json(input)) as RawLayerDetection;
  },
  exactScore(a, b) {
    ensureInit();
    return glue.exact_score(a, b);
  },
  fuzzyNameScore(a, b) {
    ensureInit();
    return glue.fuzzy_name_score(a, b);
  },
  initialismScore(a, b) {
    ensureInit();
    return glue.initialism_score(a, b) ?? null;
  },
  profileScore(sd, td, sn, tn, su, tu, sv, tv, sl, tl) {
    ensureInit();
    return glue.profile_score(sd, td, sn, tn, su, tu, sv, tv, sl, tl);
  },
  patternMatchTypes(samples) {
    ensureInit();
    return Array.from(glue.pattern_match_types(samples));
  },
  linearSumAssignment(cost, rows, cols) {
    ensureInit();
    return glue.linear_sum_assignment_flat(cost, rows, cols);
  },
};

/** True once the module has been compiled (a kernel was called). */
export function isEmbeddedWasmInstantiated(): boolean {
  return initialized;
}

/**
 * Route detect, identity layers, the scorers and the Hungarian solver through
 * the embedded infermap-core kernel. Synchronous and idempotent; the wasm
 * compiles on the first kernel call, not here. The batteries `infermap` entry
 * calls this at import.
 */
export function enableEmbeddedWasm(): void {
  setInfermapBackend(embeddedInfermapBackend);
}
