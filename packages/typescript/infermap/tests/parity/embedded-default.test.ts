/**
 * embedded-default.test.ts: the batteries `infermap` entry routes to
 * infermap-core BY DEFAULT. No enableInfermapWasm() call anywhere in this file.
 *
 * Always on (the embedded wasm is committed, so no artifact or rust toolchain):
 *  - Registration: importing the entry registers the embedded backend, and the
 *    wasm compiles lazily on the first kernel call, not at import.
 *  - Default path, counted: a zero-config map() asks the kernel for every
 *    exact / fuzzy / initialism / profile score, the pattern-type masks and the
 *    Hungarian assignment. A run that bypassed the kernel counts 0 and fails.
 *  - Same mappings as pure TS (source, target, confidence, reasoning, every
 *    breakdown score) except one documented, pinned difference: the raw
 *    FuzzyNameScorer score. The pure-TS Jaro-Winkler port can differ from
 *    infermap-core in the last ulp; the kernel is the value Python returns, so
 *    default routing makes TS match Python exactly there.
 */
import { describe, it, expect, afterEach } from "vitest";
import { map, disableInfermapWasm, enableEmbeddedWasm } from "../../src/index.js";
import {
  embeddedInfermapBackend,
  isEmbeddedWasmInstantiated,
} from "../../src/core/wasm/embedded.js";
import {
  getInfermapBackend,
  setInfermapBackend,
  type InfermapBackend,
} from "../../src/core/wasm/backend.js";
import { jaroWinklerSimilarity } from "../../src/core/util/string-distance.js";
import type { MapResult } from "../../src/core/types.js";

// Captured at module load, before any test touches the slot.
const registeredAtImport = getInfermapBackend();
const instantiatedAtImport = isEmbeddedWasmInstantiated();

type Counts = Record<keyof InfermapBackend, number>;
function counting(b: InfermapBackend): { backend: InfermapBackend; counts: Counts } {
  const counts = {} as Counts;
  const backend = {} as Record<string, unknown>;
  for (const k of Object.keys(b) as Array<keyof InfermapBackend>) {
    counts[k] = 0;
    backend[k] = (...args: unknown[]) => {
      counts[k]++;
      return (b[k] as (...a: unknown[]) => unknown)(...args);
    };
  }
  return { backend: backend as unknown as InfermapBackend, counts };
}

const BASES = [
  "first_name", "last_name", "email", "phone", "zip", "city", "state", "dob",
  "order_id", "sku", "amount", "created_at", "customer_id", "address", "country",
  "ip", "url", "uuid", "company", "title",
];

function value(base: string, r: number): string {
  switch (base) {
    case "email": return `u${r}@ex.com`;
    case "phone": return `555-${String(1000 + r).slice(-4)}-1234`;
    case "zip": return String(10000 + r);
    case "amount": return `$${r}.00`;
    case "dob":
    case "created_at": return `2026-01-0${1 + (r % 9)}`;
    case "ip": return `10.0.0.${r % 255}`;
    case "url": return `https://x.com/${r}`;
    default: return `${base}${r % 17}`;
  }
}

/** Deterministic source/target record sets: renamed, re-cased and suffixed
 *  columns with typed sample values, so every scorer contributes. Shared with
 *  scripts/bench_default_routing.mjs (keep in sync). */
export function schemas(cols: number, rows: number) {
  const make = (target: boolean) => {
    const records: Array<Record<string, string>> = [];
    for (let r = 0; r < rows; r++) {
      const o: Record<string, string> = {};
      for (let c = 0; c < cols; c++) {
        const b = BASES[c % BASES.length]!;
        const k = Math.floor(c / BASES.length);
        const name = target
          ? c % 3 === 0 ? b.toUpperCase() : c % 3 === 1 ? b.replace("_", "") : `tgt_${b}`
          : k === 0 ? b : `${b}_${k}`;
        o[k > 0 && target ? `${name}${k}` : name] = value(b, r);
      }
      records.push(o);
    }
    return { records };
  };
  return { src: make(false), tgt: make(true) };
}

/** The run minus wall clock and minus the raw fuzzy score (compared separately). */
function comparable(r: MapResult): unknown {
  return JSON.parse(
    JSON.stringify(r, (k, v) => (k === "elapsed_seconds" ? undefined : v)),
    function (k, v) {
      if (k === "FuzzyNameScorer" && v && typeof v === "object") return { ...v, score: undefined };
      return v;
    },
  );
}

afterEach(() => enableEmbeddedWasm());

describe("batteries entry registers infermap-core by default", () => {
  it("the import registered the embedded backend; nothing compiled yet", () => {
    expect(registeredAtImport).toBe(embeddedInfermapBackend);
    expect(instantiatedAtImport).toBe(false);
  });

  it("disableInfermapWasm() returns to pure TS", () => {
    disableInfermapWasm();
    expect(getInfermapBackend()).toBeNull();
  });
});

describe("default map() reaches the kernel (counted) and matches pure TS", () => {
  for (const [cols, rows] of [
    [12, 100],
    [40, 400],
  ] as const) {
    it(`zero-config map() at ${cols} columns x ${rows} rows`, () => {
      const { src, tgt } = schemas(cols, rows);
      const c = counting(getInfermapBackend()!);
      setInfermapBackend(c.backend);
      const viaKernel = map(src, tgt);

      disableInfermapWasm();
      const viaPure = map(src, tgt);

      const pairs = cols * cols;
      expect(viaKernel.mappings.length).toBeGreaterThan(cols / 2);
      expect(comparable(viaKernel)).toEqual(comparable(viaPure));
      expect(c.counts).toMatchObject({
        exactScore: pairs,
        fuzzyNameScore: pairs,
        initialismScore: pairs,
        profileScore: pairs,
        patternMatchTypes: 2 * cols, // once per field (pattern-type.ts mask cache), not per pair
        linearSumAssignment: 1,
      });

      // The raw fuzzy score: equal, or the pure port's last-ulp drift. Never more.
      for (let i = 0; i < viaKernel.mappings.length; i++) {
        const k = viaKernel.mappings[i]!.breakdown["FuzzyNameScorer"]!.score;
        const p = viaPure.mappings[i]!.breakdown["FuzzyNameScorer"]!.score;
        expect(Math.abs(k - p)).toBeLessThanOrEqual(2 * Number.EPSILON);
      }
    });
  }

  it("pinned: the default fuzzy score is Python's value, the pure port is one ulp off", () => {
    // A pair where the two Jaro-Winkler implementations round differently.
    // Python: goldenfuzz.jaro_winkler("city2", "tgtsku") == 0.4555555555555555,
    // and infermap.scorers.fuzzy_name returns exactly that (native or pure).
    const PYTHON = 0.4555555555555555;
    expect(getInfermapBackend()!.fuzzyNameScore("city_2", "tgt_sku")).toBe(PYTHON);
    expect(jaroWinklerSimilarity("city2", "tgtsku")).toBe(0.45555555555555555);
    // ...and visible in map() output: the breakdown carries the kernel value.
    const r = map(
      { records: [{ city_2: "Boston" }] },
      { records: [{ tgt_sku: "Austin" }] },
      { engineOptions: { minConfidence: 0 } },
    );
    expect(r.mappings[0]!.breakdown["FuzzyNameScorer"]!.score).toBe(PYTHON);
  });
});
