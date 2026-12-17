/**
 * GoldenCheck — data validation that discovers rules from your data.
 * Batteries-included package entry.
 *
 * Re-exports the edge-safe core AND registers goldencheck-core (compiled to
 * wasm, base64-embedded) as the default check kernel at import, the way the
 * batteries `goldenmatch` and `goldenpipe` entries register theirs:
 *
 * - freshness, sequence detection, age validation, correlation, denial-constraint
 *   evidence, composite keys, functional dependencies (strict + approximate),
 *   fuzzy values, Benford and drift run the SAME goldencheck-core functions the
 *   Python package runs (tests/parity/embedded-default.test.ts counts the calls a
 *   zero-config scan makes and holds its output to the pure-TS scan).
 * - the wasm compiles LAZILY with `initSync` on the first kernel call (a few ms
 *   once), so importing `goldencheck` stays cheap and no call ever runs before
 *   the kernel is ready.
 *
 * Cost: ~268 KB of base64, in its own dist bundle (dist/core/goldencheckWasm.*)
 * that this entry imports. Want the lean, wasm-free bundle? Import from
 * `goldencheck/core`: identical API, pure TS, and `enableGoldencheckWasm()` from
 * `goldencheck/core/wasm` opts in. Already on `goldencheck` and want pure TS?
 * Call `disableGoldencheckWasm()` once at startup. Cloudflare Workers ban
 * runtime wasm compilation, so Workers callers should use `goldencheck/core`.
 *
 * For Node-only features (file reading, Polars integration), import from
 * "goldencheck/node". Like goldenmatch's, the node entry and the CLI / MCP
 * servers do not register the kernel themselves: import `goldencheck` too (the
 * registry is process-wide) or call `enableGoldencheckWasm()`.
 */
export * from "./core/index.js";
export {
  enableGoldencheckWasm,
  disableGoldencheckWasm,
  isGoldencheckWasmInstantiated,
} from "./core/goldencheckWasm.js";

import { enableGoldencheckWasm } from "./core/goldencheckWasm.js";

// Batteries default: route to goldencheck-core. Idempotent; no wasm is compiled
// until a kernel is first called.
enableGoldencheckWasm();
