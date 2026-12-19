/**
 * autoconfigWasmBackend.ts — lean runtime registry for the OPT-IN autoconfig
 * wasm backend. Edge-safe: no `node:` imports, and (critically) NO value import
 * of the heavy `autoconfigWasm` module — only `import type`, which tsc/esbuild
 * fully erase. So importing this registry (which the always-on planner/classifier
 * do) pulls ZERO wasm bytes into the bundle.
 *
 * The heavy `goldenmatch/core/autoconfig-wasm` subpath registers a backend here
 * via `enableAutoconfigWasm()`; until then `get*` returns null and callers use
 * their pure-TS path. This mirrors the score-wasm `goldenmatch-wasm-runtime`
 * split (shared lean registry + consumer-owned heavy enable) and Python's
 * default-OFF native gate (`native_enabled("autoconfig")`).
 */
import { kernelSlot } from "./kernelSlot.js";
import type { ExecutionPlan } from "./executionPlan.js";
import type {
  PlannerInput,
  CoreColumnStats,
  CoreColumnProfile,
} from "./autoconfigWasm.js";
import type {
  UnionColumn,
  UnionConfigOut,
  UnionPass,
} from "./blockingUnion.js";

/** The shared decision surface the wasm core implements. */
export interface AutoconfigWasmBackend {
  decidePlan(input: PlannerInput): ExecutionPlan;
  classifyColumns(cols: readonly CoreColumnStats[]): CoreColumnProfile[];
  /**
   * The #1207 strong-id blocking union (`select_blocking.rs`), phase 1 and 2.
   * Optional so a backend registered by an older goldenmatch copy in the same
   * process (same slot version, no union methods) is still valid: callers then
   * take the pure-TS port, which the parity suite pins to the same answers.
   */
  assembleStrongIdUnion?(cols: readonly UnionColumn[]): UnionPass[] | null;
  finalizeStrongIdUnion?(
    passes: readonly UnionPass[],
    coverage: number,
    passSurvives: readonly boolean[],
    maxSafeBlock: number,
  ): UnionConfigOut | null;
  /**
   * M3: the auto-config controller's decisions (`autoconfig-core/src/refit`),
   * JSON in / JSON out in the core's snake_case wire shape, exactly what the
   * Python native shims send. `autoconfigRefitCore.ts` builds the inputs from
   * the TS controller's measured signals and applies the returned edits.
   * Optional for the same older-copy reason as the union methods: without all
   * four, the controller runs its pure-TS policy.
   */
  decideRefitJson?(inputJson: string): string;
  decideStopJson?(inputJson: string): string;
  pickCommittedJson?(inputJson: string): string;
  profileHealthJson?(profileJson: string): string;
  /**
   * M4: the matchkey field decision (`autoconfig-core/src/fields.rs`), JSON in
   * / JSON out in the core's wire shape. Optional for the older-copy reason
   * above: without it, `autoconfigFieldsCore.ts` runs its pure-TS port.
   */
  decideFieldsJson?(inputJson: string): string;
  /**
   * M5: the composite identity matchkeys (`autoconfig-core/src/composite.rs`),
   * JSON `CompositeInput` in, JSON matchkey array out. `autoconfigCompositeCore.ts`
   * builds the input; without this method it runs its pure-TS port.
   */
  decideCompositeMatchkeysJson?(inputJson: string): string;
  /**
   * M8: the negative-evidence gate (`autoconfig-core/src/negative_evidence.rs`),
   * JSON `NeInput` in, JSON `NeOutput` (`need` / `decided`) out.
   * `autoconfigNegativeEvidenceCore.ts` builds the input and answers the needs;
   * without this method it runs its pure-TS port.
   */
  decideNegativeEvidenceJson?(inputJson: string): string;
  /**
   * M6: the auto-config column-exclusion decision (`autoconfig-core/src/exclusions.rs`),
   * JSON in / JSON out. Optional for the older-copy reason above: without it,
   * `autoconfigExclusionsCore.ts` runs its pure-TS port.
   */
  decideExclusionsJson?(inputJson: string): string;
  /**
   * M7: the auto-config blocking builder (`autoconfig-core/src/blocking.rs`),
   * JSON `BlockingInput` in, JSON `BlockingOutput` (`need` / `decided`) out.
   * Optional for the older-copy reason above: without it,
   * `autoconfigBlockingCore.ts` runs its pure-TS port.
   */
  decideBlockingJson?(inputJson: string): string;
  /** M7: the adaptive / learned blocking promotions, JSON in / JSON out. */
  decideBlockingPromotionJson?(inputJson: string): string;
  /**
   * M9: the weighted threshold (`autoconfig-core/src/weighted_threshold.rs`),
   * JSON `ThresholdInput` (`step`: ladder / nudge / finalize) in, JSON
   * `ThresholdOutput` out. Without it `autoconfigThresholdCore.ts` runs its
   * pure-TS port.
   */
  decideThresholdJson?(inputJson: string): string;
}

const _slot = kernelSlot<AutoconfigWasmBackend>("autoconfig");

/** Register the wasm backend (called by the opt-in subpath's enable fn). */
export function setAutoconfigWasmBackend(backend: AutoconfigWasmBackend): void {
  _slot.set(backend);
}

/** The registered backend, or null when wasm is not enabled (the default). */
export function getAutoconfigWasmBackend(): AutoconfigWasmBackend | null {
  return _slot.get();
}

/** Clear the backend — restores the pure-TS path (test isolation / opt-out). */
export function disableAutoconfigWasm(): void {
  _slot.set(null);
}

/** True when the opt-in wasm backend is currently registered. */
export function isAutoconfigWasmEnabled(): boolean {
  return _slot.get() !== null;
}
