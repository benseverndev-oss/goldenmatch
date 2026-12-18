/**
 * loader.ts — universal WASM byte loader + instantiation. Edge-safe: the only
 * node:* touch is a guarded dynamic `import("node:fs/promises" as string)`, the
 * documented idiom that keeps tsup from statically resolving node built-ins.
 *
 * Resolution order: explicit bytes → explicit URL → fs (Node) → fetch
 * (browser/Workers/bundler). Any failure throws; index.ts turns that into the
 * pure-TS fallback (or rethrows under { require: true }).
 */
import {
  resolveWasmBytes as sharedResolveWasmBytes,
  type LoadOptions,
} from "goldenmatch-wasm-runtime";
import type { ScorerBackend } from "./backend.js";
import { injectScoreReferenceData, scorerBackendFrom, type ScoreGlue } from "./scoreGlue.js";

export type { LoadOptions };

/**
 * Resolve the raw wasm bytes, pinning goldenmatch's artifact URL (computed here
 * so `import.meta.url` resolves to this package's own dist). `enableWasm` now
 * resolves via `enableWasmBackend`; this thin wrapper is kept for direct
 * callers/tests.
 */
export function resolveWasmBytes(opts: LoadOptions): Promise<Uint8Array> {
  return sharedResolveWasmBytes(
    opts,
    new URL("./artifacts/score_wasm_bg.wasm", import.meta.url),
  );
}

/**
 * Instantiate the score-wasm module and adapt it to a ScorerBackend. Uses the
 * wasm-bindgen `--target web` glue: the default export is the async `init`,
 * which accepts `{ module_or_path: <bytes|url|module> }`.
 */
export async function instantiateBackend(bytes: Uint8Array): Promise<ScorerBackend> {
  // Dynamic import of the generated glue (absent in a default checkout).
  const glue = (await import("./artifacts/score_wasm.js" as string)) as ScoreGlue & {
    // module_or_path accepts more (URL/Response/Module), but we only ever pass
    // the resolved bytes; typing it as Uint8Array avoids the DOM `BufferSource`
    // lib type (this package typechecks without the DOM lib).
    default: (input: { module_or_path: Uint8Array }) => Promise<unknown>;
  };
  await glue.default({ module_or_path: bytes });
  // A second enableWasm() after disableWasm() re-instantiates a fresh module, so
  // the per-module injection runs against clean first-wins OnceLocks each time.
  injectScoreReferenceData(glue);
  const pairs = glue.score_pairs;
  return scorerBackendFrom(
    (v, sep, id) => glue.score_matrix(v, sep, id),
    typeof pairs === "function" ? (l, r, sep, id) => pairs(l, r, sep, id) : undefined,
    typeof glue.refdata_transform_batch === "function"
      ? (v, t) => glue.refdata_transform_batch!(v, t)
      : undefined,
  );
}
