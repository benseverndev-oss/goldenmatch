/**
 * kernelSlot.ts — the ONE process-wide registry slot for an opt-in kernel backend.
 *
 * Why not a module-level `let _backend`: tsup builds every entry as its own
 * bundle (`splitting: false`), so a module variable is COPIED into each bundle
 * that imports it. `enableClusterWasm()` imported from `goldenmatch/core/cluster-wasm`
 * then wrote the subpath bundle's copy while `dedupe()` from `goldenmatch/core`
 * read its own, always-null copy — and because nothing in the subpath bundle
 * read its copy, tsup tree-shook the write away entirely. Every documented
 * opt-in kernel was a silent no-op for npm consumers, while the src-level tests
 * (one module graph) passed. The same split hit batteries `goldenmatch` vs
 * `goldenmatch/core`, and ESM vs CJS.
 *
 * A `Symbol.for` key on `globalThis` is shared across all of those copies, and
 * the write is an observable side effect, so it cannot be tree-shaken.
 *
 * The key carries a slot VERSION. Two different goldenmatch versions in one
 * process share a slot, so if a backend interface changes shape, bump that
 * kernel's version here: an old backend is then invisible to new code instead
 * of being called with the wrong shape.
 *
 * Guarded by `tests/built/kernel-routing.built.mjs`, which runs against the BUILT
 * bundles (the only place this bug was visible).
 */

export const KERNEL_SLOT_VERSIONS = {
  autoconfig: 1,
  cluster: 1,
  domainExtract: 1,
  fingerprint: 1,
  fsScore: 1,
  graph: 1,
  identity: 1,
  keyIntegrity: 1,
  scorer: 1,
  sketch: 1,
  suggest: 1,
  survivorship: 1,
} as const;

export type KernelName = keyof typeof KERNEL_SLOT_VERSIONS;

export interface KernelSlot<B> {
  get(): B | null;
  set(backend: B | null): void;
}

/** The global key for a kernel's slot (exported for the dist routing test). */
export function kernelSlotKey(name: KernelName): symbol {
  return Symbol.for(`goldenmatch.kernel.${name}.v${KERNEL_SLOT_VERSIONS[name]}`);
}

export function kernelSlot<B>(name: KernelName): KernelSlot<B> {
  const key = kernelSlotKey(name);
  const g = globalThis as unknown as Record<symbol, B | null | undefined>;
  return {
    get: () => g[key] ?? null,
    set: (backend) => {
      g[key] = backend;
    },
  };
}
