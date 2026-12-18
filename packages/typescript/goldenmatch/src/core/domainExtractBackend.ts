/**
 * domainExtractBackend.ts — lean registry for the domain-extraction kernel.
 *
 * score-core's `domain` module (compiled into score-wasm) owns the `__`-prefixed
 * product / bibliographic columns. `enableScoreWasm()` registers it here (the
 * batteries entry does so at import), so `domainExtract.ts` reaches the kernel
 * with no import of the heavy wasm module; until then the pure-TS port runs.
 * Edge-safe, no wasm bytes.
 */
import { kernelSlot } from "./kernelSlot.js";

/** `extract` result: one array per string column (null for no value), then the
 *  `__extract_confidence__` values for the product kinds. */
export interface DomainKernelColumns {
  readonly columns: ReadonlyArray<ReadonlyArray<string | null>>;
  readonly confidence: readonly number[] | null;
}

export interface DomainExtractBackend {
  /** `kind` is "electronics" | "software" | "bibliographic"; one text per row. */
  extract(kind: string, texts: readonly string[]): DomainKernelColumns;
  /** Python `_detect_product_subdomain` over the host's sample. */
  detectProductSubdomain(sample: readonly string[]): string;
}

// Process-wide slot, not a per-bundle module variable: see kernelSlot.ts.
const _slot = kernelSlot<DomainExtractBackend>("domainExtract");

export function setDomainExtractBackend(b: DomainExtractBackend | null): void {
  _slot.set(b);
}

export function getDomainExtractBackend(): DomainExtractBackend | null {
  return _slot.get();
}
