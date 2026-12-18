/**
 * `legal_form_strip` / `address_normalize` against the golden vectors the PURE
 * PYTHON fallback writes (`transforms-core/tests/fixtures/refdata_transforms_golden.json`,
 * `packages/python/goldenmatch/scripts/emit_refdata_transforms.py`). The owner is
 * transforms-core (AC-4): Rust replays these in `tests/refdata_golden.rs`, Python
 * through the native wheel and its fallback, and here both TS paths do — the
 * score-wasm kernel (batteries default) and the pure lean-core port — with the
 * kernel calls counted so a silent fallback cannot pass as the kernel.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import {
  addressNormalizePure,
  legalFormStripPure,
  refdataKernelCalls,
  resetRefdataKernelCalls,
} from "../../src/core/refdata/refdataTransforms.js";
import { disableScoreWasm, enableScoreWasm } from "../../src/core/scoreWasm.js";
import { applyTransform, applyTransforms, applyTransformsColumn } from "../../src/core/transforms.js";

interface Case {
  transform: string;
  input: string | null;
  expected: string | null;
}
interface Chain {
  chain: string[];
  input: string | null;
  expected: string | null;
}

const here = dirname(fileURLToPath(import.meta.url));
const GOLDEN = join(
  here,
  "../../../../rust/extensions/transforms-core/tests/fixtures/refdata_transforms_golden.json",
);
const doc = JSON.parse(readFileSync(GOLDEN, "utf-8")) as { cases: Case[]; chains: Chain[] };
const NAMES = ["legal_form_strip", "address_normalize"] as const;
const PURE = { legal_form_strip: legalFormStripPure, address_normalize: addressNormalizePure };

afterEach(() => {
  disableScoreWasm();
  resetRefdataKernelCalls();
});

describe("refdata transforms: TS == Python golden vectors", () => {
  it("has a broad corpus", () => {
    expect(doc.cases.length).toBeGreaterThan(1500);
  });

  it("pure port reproduces every vector (lean core, no kernel)", () => {
    const bad: string[] = [];
    for (const c of doc.cases) {
      const got = c.input === null ? null : PURE[c.transform as keyof typeof PURE](c.input);
      if (got !== c.expected) bad.push(`${c.transform} ${JSON.stringify(c.input)}: ${JSON.stringify(got)} != ${JSON.stringify(c.expected)}`);
      expect(applyTransform(c.input, c.transform)).toBe(c.expected);
    }
    expect(bad).toEqual([]);
    expect(refdataKernelCalls()).toBe(0);
  });

  it("score-wasm kernel reproduces every vector, one call per column", () => {
    enableScoreWasm();
    for (const name of NAMES) {
      const mine = doc.cases.filter((c) => c.transform === name);
      resetRefdataKernelCalls();
      const got = applyTransformsColumn(mine.map((c) => c.input), [name]);
      expect(refdataKernelCalls()).toBe(1);
      expect(got).toEqual(mine.map((c) => c.expected));
    }
  });

  it("per-value transforms route to the kernel too", () => {
    enableScoreWasm();
    const c = doc.cases.find((x) => x.transform === "legal_form_strip" && x.input !== null)!;
    expect(applyTransform(c.input, "legal_form_strip")).toBe(c.expected);
    expect(refdataKernelCalls()).toBe(1);
  });

  for (const wasm of [false, true]) {
    it(`chains match Python and the column path equals per-value (${wasm ? "wasm" : "pure"})`, () => {
      if (wasm) enableScoreWasm();
      for (const c of doc.chains) {
        expect(applyTransforms(c.input, c.chain)).toBe(c.expected);
      }
      for (const chain of [["legal_form_strip", "lowercase", "strip"], ["address_normalize", "token_sort"]]) {
        const values = doc.cases.filter((c) => c.transform === chain[0]).map((c) => c.input);
        expect(applyTransformsColumn(values, chain)).toEqual(values.map((v) => applyTransforms(v, chain)));
      }
    });
  }
});
