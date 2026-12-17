/**
 * embedded.ts — the synchronous, edge-safe goldenflow-core backend the batteries
 * `goldenflow` entry registers by default.
 *
 * Same pattern as goldenpipe's embedded.ts: the wasm is base64-inlined
 * (src/core/_wasm/flowWasmBytes.ts, built by scripts/build_embedded_wasm.mjs) and
 * compiled with `initSync` on the FIRST kernel call, never at import. No
 * `node:*`, no fetch, no import.meta.url, so there is no window in which a
 * transform runs before an async load resolves: the first call compiles (a few
 * ms once) and every call reaches the kernel.
 *
 * The backend object is the SAME adapter the async opt-in loader builds
 * (./adapter.ts), so the column marshaling (NUL-joined crossings for
 * phone_digits, the date parse and the fused chain) is shared.
 *
 * Only `src/index.ts` (batteries) imports this module. `goldenflow/core` stays
 * wasm-free; its users opt in with the async `enableWasm()` or call
 * `enableEmbeddedWasm` through the batteries entry.
 */
import * as glue from "../_wasm/flowWasmBindings.js";
import { FLOW_WASM_BASE64 } from "../_wasm/flowWasmBytes.js";
import { adaptGlue } from "./adapter.js";
import { setFlowWasmBackend, type FlowWasmBackend } from "./backend.js";

let initialized = false;

function base64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64); // browsers, Workers, Node >= 18: edge-safe
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function ensureInit(): void {
  if (!initialized) {
    glue.initSync({ module: base64ToBytes(FLOW_WASM_BASE64) });
    initialized = true;
  }
}

// Building the adapter calls no wasm export, so it is safe before initSync. The
// embedded glue type-checks against FlowGlue with no cast.
const adapted = adaptGlue(glue);

/** The embedded backend object (exported for the parity / routing tests): every
 * method compiles the module on first use, then delegates to the adapter. */
export const embeddedFlowBackend: FlowWasmBackend = Object.fromEntries(
  Object.entries(adapted).map(([name, fn]) => [
    name,
    (...args: unknown[]) => {
      ensureInit();
      return (fn as (...a: unknown[]) => unknown)(...args);
    },
  ]),
) as unknown as FlowWasmBackend;

/** True once the embedded module has been compiled (a kernel was called). */
export function isEmbeddedWasmInstantiated(): boolean {
  return initialized;
}

/**
 * Route goldenflow's kernel-backed transforms (dates, phone_digits, phonetic,
 * identifiers, names, email, URL, address, text, numeric, categorical, the
 * fused chain, auto-correct and type inference) through the embedded
 * goldenflow-core kernel. Synchronous and idempotent; the wasm compiles on the
 * first kernel call, not here. The batteries `goldenflow` entry calls this at
 * import.
 */
export function enableEmbeddedWasm(): void {
  setFlowWasmBackend(embeddedFlowBackend);
}
