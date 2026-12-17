/**
 * Public WASM API for the goldenpipe planner + repair kernel. The batteries
 * `goldenpipe` entry registers the embedded kernel at import (see
 * ./embedded.ts), so it is on by default there. From the lean `goldenpipe/core`
 * entry, enableWasm() is the async opt-in: after it resolves, the planner seams
 * and repair consult the registered backend instead of pure-TS. disableWasm()
 * returns either entry to pure-TS, the conformance-tested fallback.
 */
import { enableWasmBackend, type EnableOptions } from "goldenmatch-wasm-runtime";
import { setPipeWasmBackend, getPipeWasmBackend } from "./backend.js";

export type { PipeWasmBackend } from "./backend.js";
export type EnableWasmOptions = EnableOptions;

let _enabled = false;

export async function enableWasm(opts: EnableWasmOptions = {}): Promise<boolean> {
  // Already routed (e.g. the batteries `goldenpipe` entry registered the
  // embedded kernel at import): keep that backend instead of reloading.
  if (_enabled || getPipeWasmBackend() !== null) return true;
  try {
    const { instantiateBackend } = await import("./loader.js");
    const ok = await enableWasmBackend(
      opts,
      instantiateBackend,
      setPipeWasmBackend,
      new URL("./artifacts/goldenpipe_wasm_bg.wasm", import.meta.url),
    );
    if (ok) _enabled = true;
    return ok;
  } catch (err) {
    if (opts.require) throw err;
    return false;
  }
}

export function isWasmEnabled(): boolean {
  return getPipeWasmBackend() !== null;
}

export function disableWasm(): void {
  setPipeWasmBackend(null);
  _enabled = false;
}
