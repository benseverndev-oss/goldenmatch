/**
 * GoldenFlow — batteries-included package entry.
 *
 * Re-exports the edge-safe core AND registers goldenflow-core (compiled to wasm,
 * base64-embedded) as the default transform kernel at import, the way the
 * batteries `goldenmatch` and `goldenpipe` entries register theirs:
 *
 * - every kernel-backed transform (dates, phone_digits, soundex / double
 *   metaphone, identifiers, names, email, URL, address, text, numeric,
 *   categorical, category_auto_correct), the engine's fused no-arg chains and
 *   zero-config type inference run the SAME goldenflow-core functions the Python
 *   package runs (tests/parity/embedded-default.test.ts).
 * - the wasm compiles LAZILY with `initSync` on the first kernel call (a few ms
 *   once), so importing `goldenflow` stays cheap and no call ever runs before
 *   the kernel is ready.
 *
 * Cost: ~320 KB of base64 in its own dist bundle (dist/core/wasm/embedded.*)
 * that this entry imports. Want the lean, wasm-free bundle? Import from
 * `goldenflow/core`: identical API, pure-TS, and `await enableWasm()` opts in.
 * Already on `goldenflow` and want pure-TS? Call `disableWasm()` once at
 * startup. Cloudflare Workers ban runtime wasm compilation, so Workers callers
 * should use `goldenflow/core`.
 *
 * Like goldenpipe's, the `goldenflow/node` entry and the CLI / MCP servers do
 * not register the kernel themselves: import `goldenflow` too (the registry is
 * process-wide) or `await enableWasm()`.
 */
export * from "./core/index.js";
export { enableEmbeddedWasm } from "./core/wasm/embedded.js";

import { enableEmbeddedWasm } from "./core/wasm/embedded.js";

// Batteries default: route to goldenflow-core. Idempotent; no wasm is compiled
// until a kernel is first called.
enableEmbeddedWasm();
