/**
 * identityWasmBackend.ts — lean runtime registry for the identity-transition
 * decision core (identity-core compiled to wasm). Edge-safe: no `node:` imports,
 * and it pulls ZERO wasm bytes into the bundle; it owns only the registry slot and
 * the backend shape.
 *
 * Unlike the other kernels there is no pure-TS fallback: identity-core is the one
 * owner of the create / absorb / merge rule (design
 * docs/superpowers/specs/2026-12-15-identity-transition-core-design.md, D2). The
 * batteries `goldenmatch` entry registers it at import; `goldenmatch/core` callers
 * import `goldenmatch/core/identity-wasm` and call `enableIdentityWasm()`.
 * `resolveClusters` throws `IdentityWasmRequiredError` until one of them has.
 */
import { kernelSlot } from "./kernelSlot.js";

/**
 * A chunk of decided clusters, in parallel arrays (identity-core's output).
 * `action` is 0 skip, 1 create, 2 absorb, 3 merge, one per cluster. `entity` is
 * the absorbing entity or merge winner as an index into the caller's entity
 * table, or -1. `losers[loserOffsets[c]..loserOffsets[c + 1]]` are cluster c's
 * merged-away entities, best-ranked first. `changed` has one flag per member.
 */
export interface IdentityDecisions {
  action: number[];
  entity: number[];
  loserOffsets: number[];
  losers: number[];
  changed: boolean[];
}

/** The decision core, in identity-core's integer encoding. */
export interface IdentityWasmBackend {
  /**
   * Decide a chunk of clusters. A cluster is the run of members
   * `memberOffsets[c]..memberOffsets[c + 1]`. Per member, `owner` is -2 when it
   * has no record id, -1 when no entity holds its record yet, else an entity
   * index; `ownedRecord` is an index equal for two members sharing a record id
   * (-1 when unowned). `entityAgeRank[e]` orders entities oldest first; equal
   * ranks tie, and a tie goes to the entity met first in the cluster.
   */
  decideClusters(
    memberOffsets: Uint32Array,
    owner: Int32Array,
    ownedRecord: Int32Array,
    entityAgeRank: Uint32Array,
    emitSingletons: boolean,
  ): IdentityDecisions;
  /**
   * One manual operation (merge, split, claim, mediate, conflicts): a request
   * built from what the caller read, answered with a decision or
   * `{ error: code }`. Shapes: identity-core's `ops_json` module.
   */
  manualOp(request: ManualOpRequest): ManualOpResult;
}

/** A manual-operation request: `op` plus that operation's inputs. */
export type ManualOpRequest = { op: string } & Record<string, unknown>;
/** A manual-operation answer, or `{ error }` when the core refuses. */
export type ManualOpResult = Record<string, unknown> & { error?: string };

const _slot = kernelSlot<IdentityWasmBackend>("identity");

/** Register the backend (called by `enableIdentityWasm()`). */
export function setIdentityWasmBackend(backend: IdentityWasmBackend): void {
  _slot.set(backend);
}

/** The registered backend, or null when it has not been enabled. */
export function getIdentityWasmBackend(): IdentityWasmBackend | null {
  return _slot.get();
}

/** Clear the backend (test isolation). `resolveClusters` then throws. */
export function disableIdentityWasm(): void {
  _slot.set(null);
}

/** True when the backend is registered. */
export function isIdentityWasmEnabled(): boolean {
  return _slot.get() !== null;
}

/**
 * Ask identity-core about one manual operation. Throws
 * `IdentityWasmRequiredError` when the core is not enabled (there is no TS
 * copy of these rules).
 */
export function manualOp(request: ManualOpRequest): ManualOpResult {
  const backend = _slot.get();
  if (backend === null) throw new IdentityWasmRequiredError();
  return backend.manualOp(request);
}

/** An error code the caller does not map is a host / core contract bug. */
export function unexpectedManualOpError(result: ManualOpResult): Error {
  return new Error(`identity-core refused a manual operation: ${JSON.stringify(result)}`);
}

/** Thrown by identity operations when the decision core has not been enabled. */
export class IdentityWasmRequiredError extends Error {
  constructor() {
    super(
      "goldenmatch identity operations need the identity decision core. " +
        'Import from "goldenmatch" (it is enabled there), or from goldenmatch/core add: ' +
        'import { enableIdentityWasm } from "goldenmatch/core/identity-wasm"; enableIdentityWasm();',
    );
    this.name = "IdentityWasmRequiredError";
  }
}
