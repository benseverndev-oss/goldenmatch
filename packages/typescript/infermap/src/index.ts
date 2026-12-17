/**
 * infermap: TypeScript port of the Python infermap library. Batteries-included
 * package entry.
 *
 * Re-exports the edge-safe core AND registers infermap-core (compiled to wasm,
 * base64-embedded) as the default kernel at import, the way the batteries
 * `goldenmatch` and `goldenpipe` entries register theirs:
 *
 * - the scorers (exact, fuzzy name, initialism, profile, pattern type), domain
 *   detect, identity layers and the Hungarian assignment run the SAME
 *   infermap-core functions the Python package runs, so a zero-config `map()`
 *   maps exactly as Python does (tests/parity/embedded-default.test.ts).
 * - the wasm compiles LAZILY with `initSync` on the first kernel call (~15 ms
 *   once), so importing `infermap` stays cheap and no call runs before the
 *   kernel is ready.
 *
 * Cost: ~1.5 MB of base64 (~0.6 MB gzipped), in ONE dist file
 * (dist/core/wasm/infermap_wasm_bytes.cjs) this entry imports. Want the lean,
 * wasm-free bundle? Import from `infermap/core`: identical API, pure TS, and
 * `await enableInfermapWasm()` from `infermap/core/wasm` opts in. Already on
 * `infermap` and want pure TS? Call `disableInfermapWasm()` once at startup.
 * Cloudflare Workers ban runtime wasm compilation, so Workers callers should
 * use `infermap/core`.
 *
 * Node-only features (DB providers, CLI) live under `infermap/node`; the
 * `infermap-mcp` server enables the kernel itself.
 */
export * from "./core/index.js";
export { enableEmbeddedWasm } from "./core/wasm/embedded.js";
export { disableInfermapWasm } from "./core/wasm/index.js";

import { enableEmbeddedWasm } from "./core/wasm/embedded.js";

// Batteries default: route to infermap-core. Idempotent; no wasm is compiled
// until a kernel is first called.
enableEmbeddedWasm();
