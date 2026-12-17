/**
 * Public WASM API for the goldenflow-core transform kernels. The batteries
 * `goldenflow` entry registers the embedded kernel at import (see
 * ./embedded.ts), so it is on by default there. From the lean `goldenflow/core`
 * entry, enableWasm() is the async opt-in (browsers ban sync instantiation
 * >4KB): after it resolves, the kernel-backed transforms consult the registered
 * backend instead of pure-TS. disableWasm() returns either entry to pure-TS, the
 * conformance-tested fallback.
 *
 * Plumbing (byte loader + enable skeleton + backend registry) lives in the
 * shared `goldenmatch-wasm-runtime` package; this module owns the artifact URL
 * (resolved here so `import.meta.url` points at this package's own dist).
 */
import { enableWasmBackend, type EnableOptions } from "goldenmatch-wasm-runtime";
import { setFlowWasmBackend, getFlowWasmBackend } from "./backend.js";

export type { FlowWasmBackend } from "./backend.js";

export type EnableWasmOptions = EnableOptions;

let _enabled = false;

/**
 * Load + instantiate the WASM identifier backend and register it. Returns
 * true on success. On failure returns false (pure-TS stays active) unless
 * require:true. Idempotent while a backend is active — a second call returns
 * true and IGNORES any new opts (no reinstantiation / backend swap under an
 * in-flight dedupe); call disableWasm() first to load different bytes.
 */
export async function enableWasm(opts: EnableWasmOptions = {}): Promise<boolean> {
  // Already routed (e.g. the batteries `goldenflow` entry registered the
  // embedded kernel at import): keep that backend instead of reloading.
  if (_enabled || getFlowWasmBackend() !== null) return true;
  try {
    // Lazy: default (pure-TS) users never load the glue. loader.js's
    // instantiateBackend does the wasm-bindgen glue import inside itself;
    // byte resolution + the try/fallback live in enableWasmBackend.
    const { instantiateBackend } = await import("./loader.js");

    const ok = await enableWasmBackend(
      opts,
      instantiateBackend,
      setFlowWasmBackend,
      new URL("./artifacts/goldenflow_wasm_bg.wasm", import.meta.url),
    );
    if (ok) _enabled = true;
    return ok;
  } catch (err) {
    // Reached only if the loader module import itself fails (rare), or
    // require:true re-threw out of enableWasmBackend.
    if (opts.require) throw err;
    return false;
  }
}

/**
 * Whether a WASM identifier backend is currently registered. Transforms
 * consult this (via `getFlowWasmBackend`) to decide wasm-vs-pure-TS; before
 * `enableWasm()` succeeds this is always false and callers must use the
 * pure-TS path.
 */
export function isWasmEnabled(): boolean {
  return getFlowWasmBackend() !== null;
}

/** Reset to pure-TS (test isolation; mirrors goldenmatch's disableWasm). */
export function disableWasm(): void {
  setFlowWasmBackend(null);
  _enabled = false;
}
