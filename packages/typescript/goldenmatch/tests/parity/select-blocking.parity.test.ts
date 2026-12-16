/**
 * Cross-surface parity for the #1207 strong-identifier blocking union.
 *
 * The fixture `select_blocking_vectors.json` is the shared oracle — a
 * byte-identical copy of `autoconfig-core/golden/select_blocking_vectors.json`
 * (checked by the Rust golden test, and by the Python equivalence test in
 * increment 3). This asserts that BOTH TS decision paths reproduce it:
 *   - the pure-TS port (`blockingUnion.ts`, the always-on runtime path), and
 *   - the shared wasm core (the `autoconfig_*_strong_id_union` shims).
 * So TS-pure == wasm == Rust == Python on the union's assemble + finalize
 * decision — the drift #1317 was about cannot recur.
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import { afterEach, describe, it, expect } from "vitest";

import {
  assembleStrongIdUnion,
  assembleStrongIdUnionPure,
  finalizeStrongIdUnion,
  finalizeStrongIdUnionPure,
  type UnionColumn,
  type UnionConfigOut,
  type UnionPass,
} from "../../src/core/blockingUnion.js";
import { tryStrongIdUnion } from "../../src/core/blockingUnionMeasure.js";
import {
  assembleStrongIdUnionRawJson,
  enableAutoconfigWasm,
  finalizeStrongIdUnionRawJson,
} from "../../src/core/autoconfigWasm.js";
import {
  disableAutoconfigWasm,
  getAutoconfigWasmBackend,
  setAutoconfigWasmBackend,
} from "../../src/core/autoconfigWasmBackend.js";
import type { Row } from "../../src/core/types.js";

const __dirname = dirname(fileURLToPath(import.meta.url));
const fixture = JSON.parse(
  readFileSync(
    resolve(__dirname, "fixtures/select-blocking/select_blocking_vectors.json"),
    "utf8",
  ),
) as {
  assemble: {
    name: string;
    input: Array<{
      name: string;
      col_type: string;
      null_rate: number;
      cardinality_ratio: number;
    }>;
    expected: unknown;
  }[];
  finalize: {
    name: string;
    input: {
      passes: Array<{ fields: string[]; transforms: string[]; is_strong_id: boolean }>;
      coverage: number;
      pass_survives: boolean[];
      max_safe_block: number;
    };
    expected: unknown;
  }[];
};

// snake_case (the wire/fixture shape) <-> the pure-TS camelCase types.
const toUnionColumn = (c: {
  name: string;
  col_type: string;
  null_rate: number;
  cardinality_ratio: number;
}): UnionColumn => ({
  name: c.name,
  colType: c.col_type,
  nullRate: c.null_rate,
  cardinalityRatio: c.cardinality_ratio,
});
const passToSnake = (p: UnionPass) => ({
  fields: [...p.fields],
  transforms: [...p.transforms],
  is_strong_id: p.isStrongId,
});
const passFromSnake = (p: {
  fields: string[];
  transforms: string[];
  is_strong_id: boolean;
}): UnionPass => ({
  fields: p.fields,
  transforms: p.transforms,
  isStrongId: p.is_strong_id,
});

const configToSnake = (out: UnionConfigOut | null) =>
  out === null
    ? null
    : {
        strategy: out.strategy,
        keys: out.keys.map(passToSnake),
        passes: out.passes.map(passToSnake),
        max_block_size: out.maxBlockSize,
        skip_oversized: out.skipOversized,
      };

describe("select_blocking golden parity — assemble", () => {
  for (const c of fixture.assemble) {
    it(`wasm: ${c.name}`, () => {
      const got = JSON.parse(assembleStrongIdUnionRawJson(JSON.stringify(c.input)));
      expect(got).toEqual(c.expected);
    });
    it(`pure-TS: ${c.name}`, () => {
      const out = assembleStrongIdUnionPure(c.input.map(toUnionColumn));
      const got = out === null ? null : out.map(passToSnake);
      expect(got).toEqual(c.expected);
    });
  }
});

describe("select_blocking golden parity — finalize", () => {
  for (const c of fixture.finalize) {
    it(`wasm: ${c.name}`, () => {
      const got = JSON.parse(finalizeStrongIdUnionRawJson(JSON.stringify(c.input)));
      expect(got).toEqual(c.expected);
    });
    it(`pure-TS: ${c.name}`, () => {
      const out = finalizeStrongIdUnionPure(
        c.input.passes.map(passFromSnake),
        c.input.coverage,
        c.input.pass_survives,
        c.input.max_safe_block,
      );
      expect(configToSnake(out)).toEqual(c.expected);
    });
  }
});

// ---------------------------------------------------------------------------
// Runtime routing (plan step 5g): the entry points `buildBlocking` calls reach
// the kernel when the opt-in backend is registered, and agree with pure TS.
// ---------------------------------------------------------------------------

/** Register the real wasm backend wrapped with call counters. */
function enableCounted(): { assemble: number; finalize: number } {
  enableAutoconfigWasm();
  const real = getAutoconfigWasmBackend()!;
  const calls = { assemble: 0, finalize: 0 };
  setAutoconfigWasmBackend({
    ...real,
    assembleStrongIdUnion: (cols) => {
      calls.assemble += 1;
      return real.assembleStrongIdUnion!(cols);
    },
    finalizeStrongIdUnion: (...args) => {
      calls.finalize += 1;
      return real.finalizeStrongIdUnion!(...args);
    },
  });
  return calls;
}

describe("select_blocking runtime routing — kernel when registered", () => {
  afterEach(() => disableAutoconfigWasm());

  it("assemble: the runtime entry reaches the kernel and matches the fixture", () => {
    const calls = enableCounted();
    for (const c of fixture.assemble) {
      const out = assembleStrongIdUnion(c.input.map(toUnionColumn));
      expect(out === null ? null : out.map(passToSnake), c.name).toEqual(c.expected);
    }
    expect(calls.assemble).toBe(fixture.assemble.length);
  });

  it("finalize: the runtime entry reaches the kernel and matches the fixture", () => {
    const calls = enableCounted();
    for (const c of fixture.finalize) {
      const out = finalizeStrongIdUnion(
        c.input.passes.map(passFromSnake),
        c.input.coverage,
        c.input.pass_survives,
        c.input.max_safe_block,
      );
      expect(configToSnake(out), c.name).toEqual(c.expected);
    }
    expect(calls.finalize).toBe(fixture.finalize.length);
  });

  it("without the backend the runtime entry runs pure TS (no kernel calls)", () => {
    const calls = enableCounted();
    const counted = getAutoconfigWasmBackend()!;
    disableAutoconfigWasm();
    const c = fixture.assemble[0]!;
    const out = assembleStrongIdUnion(c.input.map(toUnionColumn));
    expect(out === null ? null : out.map(passToSnake)).toEqual(c.expected);
    expect(calls.assemble).toBe(0);
    // An older backend without the union methods falls back to pure TS too.
    const { assembleStrongIdUnion: _a, finalizeStrongIdUnion: _f, ...legacy } = counted;
    setAutoconfigWasmBackend(legacy);
    expect(assembleStrongIdUnion(c.input.map(toUnionColumn))).toEqual(
      assembleStrongIdUnionPure(c.input.map(toUnionColumn)),
    );
    expect(calls.assemble).toBe(0);
  });

  it("a host col_type outside the core enum is treated like `string`", () => {
    enableCounted();
    const cols: UnionColumn[] = [
      { name: "member_id", colType: "identifier", nullRate: 0.1, cardinalityRatio: 0.5 },
      { name: "email", colType: "email", nullRate: 0.1, cardinalityRatio: 0.5 },
      { name: "notes", colType: "unknown", nullRate: 0, cardinalityRatio: 0.9 },
    ];
    expect(assembleStrongIdUnion(cols)).toEqual(assembleStrongIdUnionPure(cols));
  });
});

// ---------------------------------------------------------------------------
// Randomized kernel == pure TS through the full host path (`tryStrongIdUnion`:
// assemble, measure coverage and per-pass scale safety, finalize).
// ---------------------------------------------------------------------------

/** Deterministic PRNG (mulberry32) so a failure reproduces. */
function rng(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const NAMES = [
  "member_id", "email", "phone", "ssn", "first_name", "last_name", "surname",
  "first", "last", "zip", "city", "notes", "__title_key__",
];
const TYPES = [
  "identifier", "email", "phone", "exact_derived", "name", "zip", "geo",
  "string", "address", "numeric", "date", "description",
];

function randomCase(r: () => number): { cols: UnionColumn[]; rows: Row[]; maxSafe: number } {
  const pick = <T>(xs: readonly T[]): T => xs[Math.floor(r() * xs.length)]!;
  const names = [...NAMES].sort(() => r() - 0.5).slice(0, 2 + Math.floor(r() * 6));
  const cols: UnionColumn[] = names.map((name) => ({
    name,
    colType: pick(TYPES),
    nullRate: pick([0, 0.01, 0.3, 0.5, 0.985, 1]),
    cardinalityRatio: pick([0.1, 0.5, 0.99, 1, 1.2]),
  }));
  const n = 4 + Math.floor(r() * 40);
  const rows: Row[] = [];
  for (let i = 0; i < n; i++) {
    const row: Record<string, unknown> = {};
    for (const c of cols) row[c.name] = r() < c.nullRate ? null : `${c.name}${Math.floor(r() * 6)}`;
    rows.push(row as Row);
  }
  return { cols, rows, maxSafe: pick([1, 2, 3, 1000]) };
}

describe("select_blocking randomized — kernel == pure TS", () => {
  afterEach(() => disableAutoconfigWasm());

  it("tryStrongIdUnion agrees on 500 random profiles + rows", () => {
    const r = rng(0x5e1ec7);
    const cases = Array.from({ length: 500 }, () => randomCase(r));
    disableAutoconfigWasm();
    const pure = cases.map((c) => tryStrongIdUnion(c.cols, c.rows, c.maxSafe));
    const calls = enableCounted();
    const kernel = cases.map((c) => tryStrongIdUnion(c.cols, c.rows, c.maxSafe));
    expect(kernel).toEqual(pure);
    expect(calls.assemble).toBe(cases.length);
    // finalize runs only when assemble returned passes; the corpus must exercise
    // both outcomes or it proves little.
    expect(calls.finalize).toBeGreaterThan(50);
    expect(pure.filter((x) => x !== null).length).toBeGreaterThan(20);
    expect(pure.filter((x) => x === null).length).toBeGreaterThan(20);
  });
});

