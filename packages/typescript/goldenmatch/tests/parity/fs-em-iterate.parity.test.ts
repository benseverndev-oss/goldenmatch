/**
 * trainEM's EM loop runs in the shared kernel (score-core `em_core::em_iterate`,
 * reached through fs-wasm) whenever the fs backend is registered -- the
 * batteries entry registers it at import. The pure-TS loop is the lean-core
 * fallback. These train the same configs both ways and require the same model
 * to rounding: the kernel sums `log p + (sum of field terms)` where the TS loop
 * sums left to right, so bit-identity is not the contract.
 *
 * Covered: 2-, 3- and 4-level fields, unobserved values, blocking (fixed)
 * fields and negative-evidence dimensions.
 */
import { afterEach, describe, expect, it } from "vitest";
import { trainEM } from "../../src/core/probabilistic.js";
import { enableFsWasmScoring, disableFsWasmScoring } from "../../src/core/fsScore.js";
import { getFsScoreBackend } from "../../src/core/fsScoreBackend.js";
import {
  makeMatchkeyConfig,
  makeMatchkeyField,
  makeNegativeEvidenceField,
  type MatchkeyConfig,
  type Row,
} from "../../src/core/types.js";

const TOL = 1e-9;

function rng(seed: number): () => number {
  let s = seed >>> 0;
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0;
    return s / 2 ** 32;
  };
}

const FIRST = ["Ann", "Bob", "Cara", "Dev", "Eli", "Fay", "Gus", "Hal", "Ivy", "Jon"];
const LAST = ["Smith", "Jones", "Brown", "Nguyen", "Garcia", "Lee", "Khan", "Diaz"];
const CITY = ["Austin", "Boston", "Denver", "Miami"];

function rows(seed: number, n: number): Row[] {
  const r = rng(seed);
  const out: Row[] = [];
  for (let i = 0; i < n; i++) {
    const base = Math.floor(i / 2); // pairs of near-duplicates
    const typo = r() < 0.3;
    const name = `${FIRST[base % FIRST.length]} ${LAST[(base * 7) % LAST.length]}`;
    out.push({
      __row_id__: i,
      name: typo ? name.slice(0, -1) + "x" : name,
      city: r() < 0.1 ? null : CITY[(base * 3) % CITY.length]!,
      zip: r() < 0.15 ? null : String(10000 + ((base * 37) % 900)),
      phone: r() < 0.2 ? null : `555-${1000 + (r() < 0.1 ? base + 1 : base)}`,
    } as Row);
  }
  return out;
}

function mk(withNe: boolean, levels: number): MatchkeyConfig {
  return makeMatchkeyConfig({
    name: "p",
    type: "probabilistic",
    fields: [
      makeMatchkeyField({ field: "name", scorer: "jaro_winkler", levels }),
      makeMatchkeyField({ field: "city", scorer: "exact" }),
      makeMatchkeyField({ field: "zip", scorer: "levenshtein", levels: 3 }),
    ],
    ...(withNe
      ? {
          negativeEvidence: [
            makeNegativeEvidenceField({ field: "phone", scorer: "exact", threshold: 0.5 }),
          ],
        }
      : {}),
  });
}

function close(
  a: Readonly<Record<string, readonly number[]>>,
  b: Readonly<Record<string, readonly number[]>>,
): void {
  expect(Object.keys(a).sort()).toEqual(Object.keys(b).sort());
  for (const k of Object.keys(b)) {
    expect(a[k]!.length).toBe(b[k]!.length);
    a[k]!.forEach((v, i) => expect(Math.abs(v - b[k]![i]!)).toBeLessThan(TOL));
  }
}

afterEach(() => disableFsWasmScoring());

describe("trainEM: kernel and pure-TS loop agree", () => {
  const cases: Array<[string, number, boolean, number, string[]]> = [];
  for (const seed of [1, 2, 3, 4, 5, 6]) {
    for (const withNe of [false, true]) {
      const levels = 2 + (seed % 3);
      const blocking = seed % 2 === 0 ? ["city"] : [];
      cases.push([`seed ${seed} ne=${withNe} levels=${levels}`, seed, withNe, levels, blocking]);
    }
  }
  it.each(cases)("%s", (_label, seed, withNe, levels, blocking) => {
    const data = rows(seed, 160);
    const config = mk(withNe, levels);
    const opts = { blockingFields: blocking, seed };
    disableFsWasmScoring();
    const ts = trainEM(data, config, opts);
    enableFsWasmScoring();
    expect(getFsScoreBackend()?.emIterate).toBeTypeOf("function");
    const kernel = trainEM(data, config, opts);
    expect(kernel.iterations).toBe(ts.iterations);
    expect(kernel.converged).toBe(ts.converged);
    expect(Math.abs(kernel.proportionMatched - ts.proportionMatched)).toBeLessThan(TOL);
    close(kernel.m, ts.m);
    close(kernel.u, ts.u);
    close(kernel.matchWeights, ts.matchWeights);
  });

  it("routes through the kernel when the backend is registered", () => {
    enableFsWasmScoring();
    const backend = getFsScoreBackend()!;
    let calls = 0;
    const real = backend.emIterate!;
    backend.emIterate = (input) => {
      calls += 1;
      return real(input);
    };
    trainEM(rows(9, 120), mk(true, 3));
    expect(calls).toBe(1);
  });
});
