/**
 * `infermap/core/wasm`: explicit control of the infermap-core kernels for users
 * of the lean `infermap/core` entry. (The batteries `infermap` entry already
 * registers them at import; nothing to call there.)
 *
 * enableInfermapWasm() registers the same embedded infermap-core build the
 * batteries entry uses (src/core/wasm/embedded.ts), compiling it now so a
 * runtime that refuses wasm compilation (Cloudflare Workers) resolves `false`
 * and leaves pure TS active. `wasmBytes` / `wasmUrl` / `wasmBase64` load a
 * caller-supplied build of infermap-wasm instead. Plumbing lives in
 * goldenmatch-wasm-runtime.
 */
import { enableWasmBackend, type EnableOptions } from "goldenmatch-wasm-runtime";
import { setInfermapBackend } from "./backend.js";
import { embeddedInfermapBackend, enableEmbeddedWasm, initEmbeddedWasm } from "./embedded.js";

export type { InfermapBackend } from "./backend.js";
export type EnableInfermapWasmOptions = EnableOptions;

let _enabled = false;

export async function enableInfermapWasm(
  opts: EnableInfermapWasmOptions = {},
): Promise<boolean> {
  const custom = opts.wasmBytes !== undefined || opts.wasmUrl !== undefined || opts.wasmBase64 !== undefined;
  if (_enabled && !custom) return true;
  try {
    if (custom) {
      // resolveWasmBytes only falls back to this URL when no wasmUrl is given,
      // and `custom` guarantees one of the three sources is.
      const ok = await enableWasmBackend(
        opts,
        async (bytes) => {
          initEmbeddedWasm(bytes);
          return embeddedInfermapBackend;
        },
        setInfermapBackend,
        new URL("data:application/wasm,"),
      );
      if (ok) _enabled = true;
      return ok;
    }
    initEmbeddedWasm();
    enableEmbeddedWasm();
    _enabled = true;
    return true;
  } catch (err) {
    if (opts.require) throw err;
    return false;
  }
}

export function disableInfermapWasm(): void {
  setInfermapBackend(null);
  _enabled = false;
}
