/**
 * Whether the goldenflow `.wasm` artifact is built, probed ONCE at module load.
 *
 * `it.skipIf(cond)` evaluates `cond` while vitest COLLECTS the file, before any
 * `beforeAll` runs, so a `let wasmAvailable = false` flipped inside `beforeAll`
 * is still `false` at collection and the wasm legs skip even where the artifact
 * is present (the wasm_flow lane included). A top-level await settles the
 * answer before collection. The probe leaves the backend disabled; each test
 * file enables it in its own `beforeAll`.
 */
import { enableWasm, disableWasm } from "../src/core/wasm/index.js";

export const WASM_BUILT: boolean = await enableWasm();
disableWasm();
