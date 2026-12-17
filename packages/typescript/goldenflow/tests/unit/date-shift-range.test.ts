/**
 * `date_shift` past the representable range must fail like Python, not emit an
 * out-of-range date. Python (`_date_shift_scalar` / `_shift_hit`) computes
 * `date + timedelta(days=n)`, which raises `OverflowError("date value out of
 * range")` outside 0001-01-01..9999-12-31; the engine records that as a
 * transform error (row -1) and keeps the column unchanged.
 *
 * Regression: TS shifted through `setUTCFullYear`, which happily returns
 * 10000-01-01 or 0000-12-31, so `9999-12-31` + 1 day became `10000-01-01`.
 */
import { describe, it, expect, afterEach } from "vitest";
import { TransformEngine } from "../../src/core/engine/transformer.js";
import { getTransform } from "../../src/core/transforms/registry.js";
import "../../src/core/transforms/index.js";
import { enableWasm, disableWasm } from "../../src/core/wasm/index.js";
import type { ColumnValue } from "../../src/core/types.js";
import { WASM_BUILT } from "../_wasm_built.js";

const shift = (values: ColumnValue[], days: number): ColumnValue[] =>
  getTransform("date_shift")!.func(values, days) as ColumnValue[];

function engineRun(values: string[], op: string) {
  const engine = new TransformEngine({ transforms: [{ column: "d", ops: [op] }] });
  const r = engine.transformDf(values.map((d) => ({ d })));
  return { out: r.rows.map((row) => row["d"]), errors: r.manifest.errors };
}

const legs: Array<[string, () => Promise<void>]> = [["pure TS", async () => disableWasm()]];
if (WASM_BUILT) legs.push(["wasm", async () => void (await enableWasm({ require: true }))]);

afterEach(() => disableWasm());

for (const [leg, setup] of legs) {
  describe(`date_shift range (${leg})`, () => {
    it("shifts within range", async () => {
      await setup();
      expect(shift(["2020-01-01", "9999-12-30", "0001-01-02", null, "junk"], 1)).toEqual([
        "2020-01-02", "9999-12-31", "0001-01-03", null, "junk",
      ]);
      expect(shift(["0001-01-02"], -1)).toEqual(["0001-01-01"]);
    });

    for (const [v, days] of [
      ["9999-12-31", 1],
      ["0001-01-01", -1],
      ["2020-01-01", 3_000_000],
      ["2020-01-01", -3_000_000],
    ] as const) {
      it(`${v} ${days >= 0 ? "+" : ""}${days} days throws like Python`, async () => {
        await setup();
        expect(() => shift([v], days)).toThrow(RangeError);
        expect(() => shift([v], days)).toThrow("date value out of range");
      });
    }

    it("the engine records the error and keeps the column (Python transform_df)", async () => {
      await setup();
      const { out, errors } = engineRun(["9999-12-31", "2020-05-05"], "date_shift:1");
      expect(out).toEqual(["9999-12-31", "2020-05-05"]);
      expect(errors).toEqual([
        expect.objectContaining({
          column: "d", transform: "date_shift", row: -1, error: "date value out of range",
        }),
      ]);
    });
  });
}
