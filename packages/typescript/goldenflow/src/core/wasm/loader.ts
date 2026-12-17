/**
 * loader.ts — universal WASM byte loader + instantiation for the goldenflow
 * identifier kernel. Edge-safe: the only node:* touch is the guarded dynamic
 * `import("node:fs/promises" as string)` idiom inside the shared runtime's
 * `resolveWasmBytes`, not here.
 *
 * Resolution order (delegated to `goldenmatch-wasm-runtime`): explicit bytes
 * -> explicit base64 -> explicit URL -> fs (Node) -> fetch (browser/Workers/
 * bundler). Any failure throws; index.ts turns that into the pure-TS
 * fallback (or rethrows under { require: true }).
 */
import {
  resolveWasmBytes as sharedResolveWasmBytes,
  type LoadOptions,
} from "goldenmatch-wasm-runtime";
import type { FlowWasmBackend } from "./backend.js";
import { adaptGlue, type FlowGlue } from "./adapter.js";

export type { LoadOptions };

/**
 * Resolve the raw wasm bytes, pinning goldenflow's own artifact URL (computed
 * here so `import.meta.url` resolves to THIS package's own dist — passing the
 * URL through the shared runtime would resolve to the wrong location).
 */
export function resolveWasmBytes(opts: LoadOptions): Promise<Uint8Array> {
  return sharedResolveWasmBytes(
    opts,
    new URL("./artifacts/goldenflow_wasm_bg.wasm", import.meta.url),
  );
}

/**
 * Instantiate the goldenflow-wasm module and adapt it to a FlowWasmBackend.
 * Uses the wasm-bindgen `--target web` glue: the default export is the async
 * `init`, which accepts `{ module_or_path: <bytes|url|module> }`.
 */
export async function instantiateBackend(bytes: Uint8Array): Promise<FlowWasmBackend> {
  // Dynamic import of the generated glue (absent in a default checkout).
  const glue = (await import("./artifacts/goldenflow_wasm.js" as string)) as FlowGlue & {
    // module_or_path accepts more (URL/Response/Module), but we only ever pass
    // the resolved bytes; typing it as Uint8Array avoids the DOM
    // `BufferSource` lib type (this package typechecks without the DOM lib).
    default: (input: { module_or_path: Uint8Array }) => Promise<unknown>;
  };
  await glue.default({ module_or_path: bytes });
  return adaptGlue(glue);
}
