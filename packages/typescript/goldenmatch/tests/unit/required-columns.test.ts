import { describe, expect, it } from "vitest";
import { dedupe, match } from "../../src/core/api.js";
import { formatError } from "../../src/core/outputContract.js";
import {
  getRequiredColumns,
  MissingColumnsError,
  validateColumns,
} from "../../src/core/requiredColumns.js";
import type { GoldenMatchConfig } from "../../src/core/types.js";
import { classifyError } from "../../src/node/cli-errors.js";

const rows = [
  { name: "Ann Smith", email: "ann@x.com", zip: "10001" },
  { name: "Ann Smyth", email: "ann@x.com", zip: "10001" },
];

const config: GoldenMatchConfig = {
  matchkeys: [
    {
      name: "person",
      type: "weighted",
      threshold: 0.8,
      fields: [
        { field: "name", transforms: [], scorer: "jaro_winkler", weight: 1 },
        { field: "__brand__", transforms: [], scorer: "exact", weight: 1 },
        {
          field: "addr",
          transforms: [],
          scorer: "token_sort",
          weight: 1,
          columns: ["street", "city", "__title_key__"],
        },
      ],
    },
  ],
  blocking: {
    strategy: "static",
    keys: [{ fields: ["zip", "__source__"], transforms: [] }],
    maxBlockSize: 1000,
    skipOversized: false,
  },
} as unknown as GoldenMatchConfig;

describe("getRequiredColumns (Python _get_required_columns parity)", () => {
  it("collects fields, multi-column fields and blocking keys, skipping __generated__ columns", () => {
    // A field with `columns` requires those columns, not its own name.
    expect(getRequiredColumns(config)).toEqual(["city", "name", "street", "zip"]);
  });
});

describe("an explicit config is checked against the input (GM-E006)", () => {
  it("dedupe throws MissingColumnsError naming the missing and available columns", async () => {
    const err = await dedupe(rows, { exact: ["phone"] }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(MissingColumnsError);
    expect((err as MissingColumnsError).missing).toEqual(["phone"]);
    expect((err as MissingColumnsError).available).toEqual(["name", "email", "zip"]);
  });

  it("a config whose columns all exist runs", async () => {
    const result = await dedupe(rows, { exact: ["email"] });
    expect(result.stats.totalRecords).toBe(2);
  });

  it("zero-config skips the check", async () => {
    await expect(dedupe(rows)).resolves.toBeDefined();
  });

  it("match checks each side on its own, as Python checks each file", async () => {
    const reference = [{ name: "Ann Smith", zip: "10001" }];
    const err = await match(rows, reference, { exact: ["email"] }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(MissingColumnsError);
    expect((err as MissingColumnsError).missing).toEqual(["email"]);
  });

  it("an empty input has no columns to check", () => {
    expect(() => validateColumns([], config)).not.toThrow();
  });
});

it("a missing column is GM-E006 on the CLI, exit 1, with the available columns in the fix", () => {
  const f = classifyError(new MissingColumnsError(["phone"], ["name", "email"]));
  expect([f.code, f.params.missing, f.params.available]).toEqual(["GM-E006", "phone", "name, email"]);
  const e = formatError(f.code, f.params);
  expect(e.exit).toBe(1);
  expect(e.message).toBe("The config uses columns the input does not have: phone.");
  expect(e.fix).toContain("name, email");
});
