/**
 * identityWasm.ts — synchronous, edge-safe loader for identity-core (the
 * create / absorb / merge decision for resolve clusters), compiled to wasm.
 *
 * This is the SAME decision the Python native path makes, and the only copy in
 * TypeScript: `resolveClusters` has no hand-written fallback. The shared identity
 * conformance suite (tests/parity/identity-conformance.test.ts) checks it against
 * Python end to end.
 *
 * Edge-safe: no `node:*`. The wasm is inlined as base64 and instantiated
 * synchronously via `initSync`. Cloudflare Workers ban runtime wasm compilation,
 * so a Workers build must ship the kernel as a build-time module instead.
 */
import { initSync, decide_clusters, manual_op } from "./_wasm/identityWasmBindings.js";
import { IDENTITY_WASM_BASE64 } from "./_wasm/identityWasmBytes.js";
import {
  setIdentityWasmBackend,
  disableIdentityWasm,
  type IdentityDecisions,
  type ManualOpRequest,
  type ManualOpResult,
} from "./identityWasmBackend.js";

let initialized = false;

function base64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64); // browsers, Workers, Node >= 18 — edge-safe
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function ensureInit(): void {
  if (initialized) return;
  initSync({ module: base64ToBytes(IDENTITY_WASM_BASE64) });
  initialized = true;
}

/** Decide a chunk of clusters through identity-core. See `IdentityWasmBackend`. */
export function decideClusters(
  memberOffsets: Uint32Array,
  owner: Int32Array,
  ownedRecord: Int32Array,
  entityAgeRank: Uint32Array,
  emitSingletons: boolean,
): IdentityDecisions {
  ensureInit();
  const out = JSON.parse(
    decide_clusters(memberOffsets, owner, ownedRecord, entityAgeRank, emitSingletons),
  ) as IdentityDecisions | { error: string };
  if ("error" in out) throw new Error(`identity-core: ${out.error}`);
  return out;
}

/** One manual identity operation through identity-core. See `IdentityWasmBackend`. */
export function manualOp(request: ManualOpRequest): ManualOpResult {
  ensureInit();
  return JSON.parse(manual_op(JSON.stringify(request))) as ManualOpResult;
}

/**
 * Register identity-core as the decision backend for `resolveClusters` and the
 * manual operations (merge, split, claim, mediation).
 * Idempotent. Registers only: the wasm compiles on the first decision, so the
 * batteries entry can register this at import without paying the compile.
 */
export function enableIdentityWasm(): void {
  setIdentityWasmBackend({ decideClusters, manualOp });
}

export { disableIdentityWasm };
