/**
 * index.ts -- Batteries-included package entry (`goldenmatch`).
 *
 * Re-exports the full edge-safe core API AND auto-registers the shared Rust
 * kernels (compiled to wasm) whose default routing has been measured:
 *
 * - `fs_core`, Fellegi-Sunter block scoring. The DEFAULT `dedupe()` / `match()`
 *   probabilistic path runs the SAME kernel the Python `goldenmatch-native` wheel
 *   runs (Python's #1854 FIXED full-field weight operating point). The pure-TS
 *   `scoreProbabilistic` stays the classified fallback for configs the kernel
 *   can't express (embedding / name-refdata / TF-adjusted fields). Gated on a
 *   measured F1 delta: tests/unit/fs-default-f1-measure.test.ts.
 * - `cluster_core`, MST oversized-cluster split + cluster confidence. Output is
 *   identical to the pure-TS port (tests/parity/cluster-wasm.parity.test.ts), and
 *   end-to-end `dedupe()` wall time was neutral at 2k / 10k / 50k rows, so the
 *   reason to default it is one semantic owner, not speed.
 * - `score_core`, the string-similarity scorers behind `scoreMatrix` (jaro_winkler,
 *   levenshtein, token_sort, the name scorers, ...). Zero-config `dedupe()`
 *   produced identical clusters and pair scores to the pure-TS scorers at 2k /
 *   10k / 50k rows over 5 seeds, and ran 1.4-1.9x faster at 10k-50k (2026-12-11).
 *   The pure-TS scorers stay the fallback for scorers the kernel doesn't cover.
 *   Per-pair `scoreField` and the batched `matchOne` reach it too (5h, 2026-12-16).
 * - `identity_core`, the create / absorb / merge decision in `resolveClusters`.
 *   This one has NO pure-TS fallback: identity-core is the only copy of the rule
 *   (design docs/superpowers/specs/2026-12-15-identity-transition-core-design.md,
 *   D2). From `goldenmatch/core`, import `goldenmatch/core/identity-wasm` and call
 *   `enableIdentityWasm()` before resolving identities.
 * - `survivorship_core`, the eight golden-record strategies behind `mergeField`:
 *   the same `decide` as Python `merge_field` and native `golden_fused`, held to
 *   the Python-emitted corpus (tests/parity/survivorship-corpus.test.ts). Output
 *   is identical; the golden stage costs ~36% more and `dedupe()` +1.7% at 2k
 *   rows, flat at 10k (2026-12-16). The reason is one semantic owner; the cost is
 *   Rust-side work. Pure TS stays the lean-core fallback.
 * - `graph_core`, connected components in `buildClusters` (and every caller of
 *   `connectedComponents`): the same kernel as the Python native path and the
 *   DuckDB / Postgres UDFs. Identical partitions; +41.5 KB raw / 19 KB gzip of
 *   bundle, ~0.6 ms module load. Pure-TS union-find is the fallback.
 * - `fingerprint_core`, `recordFingerprint` on the identity path (every no-PK
 *   record `resolveClusters` stores): one canonicalizer across Python, native
 *   and SQL. Identical hashes; +161 KB raw / 77 KB gzip, ~1.3 ms module load.
 *   The pure-TS canonicalizer stays the fallback (bigint / Uint8Array records,
 *   and a wasm load failure).
 * - `suggest_core`, the healer behind `dedupe()`'s free hint: when the
 *   postflight trigger fires, `result.suggestions` carries the kernel's
 *   suggestions, as in Python (where the hint is on by default). +216 KB raw /
 *   89 KB gzip, ~1.3 ms module load. Without it the hint is graceful-empty (`[]`).
 *   Whole `dedupe()` with all three: +2.7% at 2k rows, +1.7% at 10k, identical
 *   output; +6.5% at 2k when the hint fires and returns suggestions (D4,
 *   2026-12-16).
 * - `autoconfig_core`, auto-config's decisions: the execution planner, the
 *   column classifier (`classify_columns`), the strong-id blocking union and
 *   the controller's refit / stop / commit / health rules. The same core the
 *   Python native wheel runs, so zero-config `dedupe()` and `autoConfigureRows`
 *   decide as Python does (AC-1 / M2 of
 *   docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md).
 *   The wasm was shrunk first (wasm-opt -Oz, opt-level z, only the regex
 *   Unicode tables the patterns use): 1.84 MB -> 0.97 MB (with M4 and M5). Pure TS stays the
 *   lean-core fallback, pinned to the core's golden vectors.
 *
 * Cost of this default: the bare `goldenmatch` bundle carries the inlined wasm
 * (fs ~490 KB + cluster ~65 KB + score ~1.97 MB of base64, ~670 KB of it after
 * gzip for score; graph, fingerprint, suggest and the rest are listed above).
 * All are registered eagerly but
 * COMPILED LAZILY -- no wasm is instantiated until a kernel is first called -- so
 * merely importing `goldenmatch` stays cheap.
 *
 * Want the LEAN, wasm-free bundle (bundle-size-sensitive edge)? Import from
 * `goldenmatch/core` instead: identical API, pure-TS throughout, and you opt IN
 * per kernel (`enableFsWasmScoring()`, `enableClusterWasm()`, `enableScoreWasm()`, ...). Cloudflare
 * Workers ban runtime wasm compilation, so Workers callers must use
 * `goldenmatch/core`. Already on `goldenmatch` and want the old pure-TS behavior?
 * Call `disableFsWasmScoring()` / `disableClusterWasm()` / `disableScoreWasm()`
 * once at startup.
 *
 * Kernel registries live in process-wide slots (src/core/kernelSlot.ts), so a
 * kernel enabled here is also seen by code imported from `goldenmatch/core`.
 *
 * For Node-only helpers (file I/O, config loading, CLI), import from
 * `goldenmatch/node`.
 */
export * from "./core/index.js";

// Re-export the kernel controls so batteries consumers can opt out (or re-enable)
// without reaching into the subpaths.
export { enableFsWasmScoring, disableFsWasmScoring } from "./core/fsScore.js";
export { enableClusterWasm, disableClusterWasm } from "./core/clusterWasm.js";
export { enableScoreWasm, disableScoreWasm } from "./core/scoreWasm.js";
export { enableIdentityWasm, disableIdentityWasm } from "./core/identityWasm.js";
export { enableSurvivorshipWasm, disableSurvivorshipWasm } from "./core/survivorshipWasm.js";
export { enableGraphWasm, disableGraphWasm } from "./core/graphWasm.js";
export { enableFingerprintWasm, disableFingerprintWasm } from "./core/fingerprintWasm.js";
export { enableSuggestWasm, disableSuggestWasm } from "./core/suggestWasm.js";
export { enableAutoconfigWasm, disableAutoconfigWasm } from "./core/autoconfigWasm.js";

import { enableFsWasmScoring as registerFsKernel } from "./core/fsScore.js";
import { enableClusterWasm as registerClusterKernel } from "./core/clusterWasm.js";
import { enableScoreWasm as registerScoreKernel } from "./core/scoreWasm.js";
import { enableIdentityWasm as registerIdentityKernel } from "./core/identityWasm.js";
import { enableSurvivorshipWasm as registerSurvivorshipKernel } from "./core/survivorshipWasm.js";
import { enableGraphWasm as registerGraphKernel } from "./core/graphWasm.js";
import { enableFingerprintWasm as registerFingerprintKernel } from "./core/fingerprintWasm.js";
import { enableSuggestWasm as registerSuggestKernel } from "./core/suggestWasm.js";
import { enableAutoconfigWasm as registerAutoconfigKernel } from "./core/autoconfigWasm.js";

// Batteries-included default: register the shared kernels. Idempotent; no wasm
// is instantiated until a kernel is first called.
registerFsKernel();
registerClusterKernel();
registerScoreKernel();
registerIdentityKernel();
registerSurvivorshipKernel();
registerGraphKernel();
registerFingerprintKernel();
registerSuggestKernel();
registerAutoconfigKernel();
