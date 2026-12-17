/**
 * DOB parsing in the age-validation profiler must read the year LITERALLY, as
 * Python does (`_parse_date32`: `str.to_date("%Y-%m-%d", strict=False)`, chrono
 * `%Y`, the same as the goldencheck-core `str_to_date` kernel): `0050-03-04` and
 * `50-03-04` are both the year 50, never 1950.
 *
 * Regression: TS read an ISO-prefixed DOB with `Date.UTC`, which maps years
 * 0-99 to 1900-1999, and anything else with `new Date(s)` (which also guesses
 * a century for two-digit years and accepts formats Python rejects).
 */
import { describe, it, expect } from "vitest";
import { AgeValidationProfiler } from "../../../src/core/relations/age-validation.js";
import { TabularData } from "../../../src/core/data.js";

/** 40 rows: age 30, measured at a 2020-01-01 visit, against `dob`. */
function rows(dob: string): Record<string, unknown>[] {
  return Array.from({ length: 40 }, () => ({ age: 30, dob, visit: "2020-01-01" }));
}

const mismatches = (dob: string): number => {
  const f = new AgeValidationProfiler()
    .profile(new TabularData(rows(dob)))
    .filter((x) => x.check === "cross_column");
  return f.length === 0 ? 0 : f[0]!.affectedRows;
};

describe("age validation reads DOB years literally (Python %Y)", () => {
  it("a 4-digit 1990 DOB matches age 30 at 2020", () => {
    expect(mismatches("1990-01-01")).toBe(0);
  });

  it("0090-01-01 is the year 90, not 1990", () => {
    expect(mismatches("0090-01-01")).toBe(40);
  });

  it("90-01-01 is the year 90, not 1990 or 2090", () => {
    expect(mismatches("90-01-01")).toBe(40);
  });

  it("a non-%Y-%m-%d DOB is not a date (Python: null), so no mismatch", () => {
    // `new Date("01/01/90")` reads 1990 (no mismatch); `"01/01/50"` would read
    // 1950 (a mismatch). Python reads neither.
    expect(mismatches("01/01/50")).toBe(0);
  });
});
