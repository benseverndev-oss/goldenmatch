/**
 * survivorshipWasm.ts — synchronous, edge-safe loader for survivorship-core
 * compiled to wasm (`survivorship-wasm`).
 *
 * The kernel is `decide::decide`, the one implementation of the eight golden
 * survivorship strategies: native's golden_fused and Python `merge_field` call
 * the same function, so a TS golden record keeps the same survivor and
 * confidence. `tests/parity/survivorship-corpus.test.ts` holds it to the
 * corpus emitted from Python `merge_field`.
 *
 * Same pattern as clusterWasm.ts: base64-inlined wasm, `initSync` on first use,
 * no `node:*` / fetch / import.meta.url. A field is written straight into two
 * buffers the kernel keeps in wasm memory (survivorship-wasm's layout), so a
 * decision allocates and copies nothing: passing arrays through wasm-bindgen
 * cost a malloc and a copy each, which made the golden stage 84% slower.
 */
import {
  initSync,
  survivorship_decide_in_place,
  survivorship_floats_ptr,
  survivorship_ints_ptr,
} from "./_wasm/survivorshipWasmBindings.js";
import { SURVIVORSHIP_WASM_BASE64 } from "./_wasm/survivorshipWasmBytes.js";
import {
  setSurvivorshipWasmBackend,
  disableSurvivorshipWasm,
} from "./survivorshipWasmBackend.js";

/** The kernel's wasm memory (just what this loader reads of it). */
type KernelMemory = { readonly buffer: ArrayBuffer };
let memory: KernelMemory | null = null;

function base64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64); // browsers, Workers, Node >= 18 — edge-safe
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function ensureInit(): KernelMemory {
  if (memory === null) {
    memory = initSync({ module: base64ToBytes(SURVIVORSHIP_WASM_BASE64) }).memory;
  }
  return memory;
}

// Cached views of the kernel's input buffers. Rebuilt when a field needs more
// room or wasm memory grows. Growth detaches every view of the old buffer, and
// a detached view has length 0, so the length checks below see it without
// reading `memory.buffer` (a getter call) on every field. Both views sit on the
// same buffer, and every field needs at least the header's ints, so checking
// `intsView` alone covers a detach.
let intsView = new Int32Array(0);
let floatsView = new Float64Array(0);
let intsPtr = 0;
// The one object `survivorshipBuffers` returns: refreshed in place, so asking
// for the buffers once per field allocates nothing.
const views: { ints: Int32Array; floats: Float64Array } = { ints: intsView, floats: floatsView };

/** Views at least `nInts` / `nFloats` long over the kernel's reused buffers. */
export function survivorshipBuffers(
  nInts: number,
  nFloats: number,
): { ints: Int32Array; floats: Float64Array } {
  const mem = ensureInit();
  if (intsView.length < nInts || floatsView.length < nFloats) {
    const iCap = Math.max(nInts, 2 * intsView.length, 256);
    const fCap = Math.max(nFloats, 2 * floatsView.length, 64);
    const iPtr = (intsPtr = survivorship_ints_ptr(iCap));
    const fPtr = survivorship_floats_ptr(fCap);
    // Views only after both calls: either one may grow (and detach) memory.
    intsView = new Int32Array(mem.buffer, iPtr, iCap);
    floatsView = new Float64Array(mem.buffer, fPtr, fCap);
    views.ints = intsView;
    views.floats = floatsView;
  }
  return views;
}

/** Decide the field written into the buffers. Exported for the parity test. */
export function decideSurvivorship(
  nInts: number,
  nFloats: number,
): readonly [number, number] | null {
  const mem = ensureInit();
  const confidence = survivorship_decide_in_place(nInts, nFloats);
  // The kernel wrote the winning index over ints[0]. Deciding may have grown
  // wasm memory, which detaches (empties) the cached view: read through a
  // fresh one then.
  const idx =
    intsView.length > 0 ? intsView[0]! : new Int32Array(mem.buffer, intsPtr, 1)[0]!;
  // -2 unknown strategy, -3 malformed layout: let pure TS decide.
  if (idx < -1) return null;
  return [idx, confidence];
}

/**
 * Route `mergeField` through survivorship-core. Idempotent; the wasm compiles
 * on the first decision, not here. The batteries `goldenmatch` entry calls this
 * at import; `goldenmatch/core` callers opt in.
 */
export function enableSurvivorshipWasm(): void {
  setSurvivorshipWasmBackend({ buffers: survivorshipBuffers, decide: decideSurvivorship });
}

export { disableSurvivorshipWasm };
