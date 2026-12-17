/**
 * The age-validation DOB / reference-date parser == Python `_parse_date32`
 * (`str.to_date("%Y-%m-%d", strict=False)`, chrono `%Y`) == the goldencheck-core
 * `str_to_date` kernel (`goldencheck-core/tests/dob_parse.rs` replays the same
 * vectors). Two-digit and `00xx` years are literal years, never 19xx.
 *
 * Vectors: the `dobParse` section of `fixtures/check_kernel_vectors.json`,
 * emitted by `packages/python/goldencheck/scripts/gen_check_kernel_vectors_js.py`.
 */
import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import { parseYmdEpochDays } from "../../src/core/relations/age-validation.js";

const here = dirname(fileURLToPath(import.meta.url));
const fx = JSON.parse(readFileSync(resolve(here, "fixtures/check_kernel_vectors.json"), "utf8"));
const cases = fx.dobParse as { s: string; expected: number | null }[];

describe("parseYmdEpochDays == Python _parse_date32 (dobParse vectors)", () => {
  it("has the vectors", () => {
    expect(cases.length).toBeGreaterThan(40);
  });
  for (const c of cases) {
    it(JSON.stringify(c.s), () => {
      expect(parseYmdEpochDays(c.s)).toBe(c.expected);
    });
  }
});
