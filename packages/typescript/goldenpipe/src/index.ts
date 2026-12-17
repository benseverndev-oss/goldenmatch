/**
 * GoldenPipe — Golden Suite orchestrator. Batteries-included package entry.
 *
 * Re-exports the edge-safe core AND registers goldenpipe-core (compiled to wasm,
 * base64-embedded) as the default planner + repair kernel at import, the way the
 * batteries `goldenmatch` entry registers its kernels:
 *
 * - the planner seams (Resolver.resolve, Router.apply, the decision gates,
 *   computeAutoConfig, the runner's skip_if test) and `buildRepairPlan` run the
 *   SAME goldenpipe-core functions the Python package runs, so a TS pipeline plans
 *   and repairs exactly as Python does (tests/parity/embedded-default.test.ts).
 * - the wasm compiles LAZILY with `initSync` on the first kernel call (a few ms
 *   once), so importing `goldenpipe` stays cheap and no call ever runs before
 *   the kernel is ready.
 *
 * Cost: ~473 KB of base64 (~196 KB gzipped), in its own dist bundle
 * (dist/core/wasm/embedded.*) that this entry imports. Want the lean,
 * wasm-free bundle? Import from `goldenpipe/core`: identical API, pure-TS, and
 * `await enableWasm()` opts in. Already on `goldenpipe` and want pure-TS? Call
 * `disableWasm()` once at startup. Cloudflare Workers ban runtime wasm
 * compilation, so Workers callers should use `goldenpipe/core`.
 *
 * For Node-only helpers (YAML config loading, CSV file reads, the CLI), import
 * from `goldenpipe/node`. Like goldenmatch's, the node entry and the CLI / MCP
 * servers do not register the kernel themselves: import `goldenpipe` too (the
 * registry is process-wide) or `await enableWasm()`.
 */
export * from "./core/index.js";
export { enableEmbeddedWasm } from "./core/wasm/embedded.js";

import { enableEmbeddedWasm } from "./core/wasm/embedded.js";

// Batteries default: route to goldenpipe-core. Idempotent; no wasm is compiled
// until a kernel is first called.
enableEmbeddedWasm();
