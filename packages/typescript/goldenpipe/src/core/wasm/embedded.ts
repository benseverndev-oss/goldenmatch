/**
 * embedded.ts — the synchronous, edge-safe goldenpipe-core backend the batteries
 * `goldenpipe` entry registers by default.
 *
 * Same pattern as goldenmatch's survivorshipWasm.ts: the wasm is base64-inlined
 * (src/core/_wasm/pipeWasmBytes.ts, built by scripts/build_embedded_wasm.mjs) and
 * compiled with `initSync` on the FIRST kernel call, never at import. No
 * `node:*`, no fetch, no import.meta.url, so there is no window in which a call
 * runs before an async load resolves: the first call compiles (~ms) and every
 * call reaches the kernel.
 *
 * Only `src/index.ts` (batteries) imports this module. `goldenpipe/core` stays
 * wasm-free; its users opt in with the async `enableWasm()` or call
 * `enableEmbeddedWasm` through the batteries entry.
 */
import * as glue from "../_wasm/pipeWasmBindings.js";
import { PIPE_WASM_BASE64 } from "../_wasm/pipeWasmBytes.js";
import { setPipeWasmBackend, type PipeWasmBackend } from "./backend.js";

let initialized = false;

function base64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64); // browsers, Workers, Node >= 18: edge-safe
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function ensureInit(): void {
  if (!initialized) {
    glue.initSync({ module: base64ToBytes(PIPE_WASM_BASE64) });
    initialized = true;
  }
}

/** Wrap a glue fn so the module compiles on first use. */
function lazy(fn: (s: string) => string): (s: string) => string {
  return (s) => {
    ensureInit();
    return fn(s);
  };
}

/** The embedded backend object (exported for the parity / routing tests). */
export const embeddedPipeBackend: PipeWasmBackend = {
  resolveJson: lazy(glue.resolve_json),
  applyDecisionJson: lazy(glue.apply_decision_json),
  evaluateBuiltinJson: lazy(glue.evaluate_builtin_json),
  autoConfigJson: lazy(glue.auto_config_json),
  skipIfFalsyJson: lazy(glue.skip_if_falsy_json),
  planPipelineJson: lazy(glue.plan_pipeline_json),
  applyScaleHintsJson: lazy(glue.apply_scale_hints_json),
  bandOfJson: lazy(glue.band_of_json),
  buildRepairPlanJson: lazy(glue.build_repair_plan_json),
};

/** True once the embedded module has been compiled (a kernel was called). */
export function isEmbeddedWasmInstantiated(): boolean {
  return initialized;
}

/**
 * Route the planner seams and repair through the embedded goldenpipe-core
 * kernel. Synchronous and idempotent; the wasm compiles on the first kernel
 * call, not here. The batteries `goldenpipe` entry calls this at import.
 */
export function enableEmbeddedWasm(): void {
  setPipeWasmBackend(embeddedPipeBackend);
}
