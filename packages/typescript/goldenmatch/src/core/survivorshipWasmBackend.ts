/**
 * survivorshipWasmBackend.ts — lean registry for the survivorship-core wasm
 * kernel. Edge-safe and wasm-free: it owns only the process-wide slot and the
 * backend shape, so `golden.ts` can ask for the kernel without pulling the
 * inlined wasm into `goldenmatch/core`.
 *
 * `enableSurvivorshipWasm()` (the `goldenmatch/core/survivorship-wasm` subpath,
 * registered by default from the batteries entry) fills the slot; until then
 * `mergeField` runs its pure-TS strategies, the conformance-tested fallback.
 */
import { kernelSlot } from "./kernelSlot.js";

export interface SurvivorshipWasmBackend {
  /**
   * Views of the kernel's reused input buffers, at least `nInts` / `nFloats`
   * long. The caller writes one field into them, packed as survivorship-wasm's
   * layout (`packages/rust/extensions/survivorship-wasm/src/lib.rs`): the
   * `Int32Array` holds the header, value / source codes, code-point lengths,
   * date ranks and edge ends; the `Float64Array` quality weights and edge
   * scores. Valid until the next `buffers` call.
   */
  buffers(nInts: number, nFloats: number): { ints: Int32Array; floats: Float64Array };
  /**
   * Decide the field written into the first `nInts` / `nFloats` elements:
   * `[winning member index or -1, confidence]`, or null when the kernel does
   * not know the strategy or rejects the layout (the caller then uses pure TS).
   */
  decide(nInts: number, nFloats: number): readonly [number, number] | null;
}

const _slot = kernelSlot<SurvivorshipWasmBackend>("survivorship");

export function setSurvivorshipWasmBackend(backend: SurvivorshipWasmBackend): void {
  _slot.set(backend);
}

/** The registered backend, or null when the kernel is not enabled. */
export function getSurvivorshipWasmBackend(): SurvivorshipWasmBackend | null {
  return _slot.get();
}

/** Clear the backend: `mergeField` returns to the pure-TS strategies. */
export function disableSurvivorshipWasm(): void {
  _slot.set(null);
}

export function isSurvivorshipWasmEnabled(): boolean {
  return _slot.get() !== null;
}
