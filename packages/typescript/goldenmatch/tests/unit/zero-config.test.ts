/**
 * Zero-config dedupe / match (#3388): with no config, exact or fuzzy fields,
 * `dedupe()` and `match()` auto-configure, as Python's `dedupe_df` / `match_df`
 * do, and the controller's verdict becomes the run's `confidence`.
 */
import { describe, expect, it } from "vitest";
import { AutoConfigFailedError, dedupe, match } from "../../src/core/api.js";
import { recordConfidence } from "../../src/core/autoconfigConfidence.js";
import {
  makeBlockingProfile,
  makeClusterProfile,
  makeComplexityProfile,
  makeDataProfile,
  makeScoringProfile,
  type ComplexityProfile,
} from "../../src/core/complexityProfile.js";
import { catalog, formatError } from "../../src/core/outputContract.js";
import { dedupeSummary, RunContext } from "../../src/core/outputRun.js";
import { classifyError } from "../../src/node/cli-errors.js";

// Python `goldenmatch dedupe` on these rows: 4 entities, 2 groups, confidence green.
const PEOPLE = [
  { first_name: "Ann", last_name: "Smith", email: "ann@example.com", phone: "555-0101" },
  { first_name: "Anne", last_name: "Smith", email: "ann@example.com", phone: "555-0101" },
  { first_name: "Bob", last_name: "Jones", email: "bob@example.com", phone: "555-0202" },
  { first_name: "Robert", last_name: "Jones", email: "bob@example.com", phone: "555-0202" },
  { first_name: "Cara", last_name: "Diaz", email: "cara@example.com", phone: "555-0303" },
  { first_name: "Dev", last_name: "Patel", email: "dev@example.com", phone: "555-0404" },
];

describe("zero-config dedupe and match", () => {
  it("dedupe() with no options finds the duplicates, as Python does", async () => {
    const result = await dedupe(PEOPLE);
    const summary = dedupeSummary(result);
    expect([summary.entities, summary.duplicate_groups]).toEqual([4, 2]);
    expect(result.confidence).toEqual({ level: "green", reason: "" });
  });

  it("explicit fields skip auto-config and carry no confidence", async () => {
    const result = await dedupe(PEOPLE, { exact: ["email"] });
    expect(dedupeSummary(result).duplicate_groups).toBe(2);
    expect(result.confidence).toBeNull();
  });

  it("match() with no options auto-configures over both inputs", async () => {
    const crm = [
      { first_name: "Ann", last_name: "Smith", email: "ann@example.com", phone: "555-0101" },
      { first_name: "Zed", last_name: "Quinn", email: "zed@example.com", phone: "555-0909" },
    ];
    const result = await match(PEOPLE, crm);
    expect(result.matched.length).toBeGreaterThan(0);
    expect(result.confidence?.level).toBeDefined();
  });
});

// Every check GREEN; each test overrides one sub-profile.
function healthy(o: Partial<ComplexityProfile> = {}): ComplexityProfile {
  return makeComplexityProfile({
    data: makeDataProfile({ nRows: 100, nCols: 3 }),
    blocking: makeBlockingProfile({ nBlocks: 20, reductionRatio: 0.9 }),
    scoring: makeScoringProfile({
      candidatesCompared: 100,
      nPairsScored: 50,
      massAboveThreshold: 0.6,
      massInBorderline: 0.1,
      dipStatistic: 0.05,
    }),
    cluster: makeClusterProfile({ clusterSizeMax: 2, transitivityRate: 1.0 }),
    ...o,
  });
}

describe("recordConfidence", () => {
  it("GREEN carries no reason and no notice", () => {
    const ctx = new RunContext(false);
    const conf = recordConfidence(ctx, healthy());
    expect(conf).toEqual({ level: "green", reason: "" });
    expect(ctx.notices).toEqual([]);
  });

  it("RED names the weakest check and raises GM-W002", () => {
    const ctx = new RunContext(false);
    const profile = healthy({
      cluster: makeClusterProfile({ clusterSizeMax: 40, transitivityRate: 1.0 }),
    });
    const conf = recordConfidence(ctx, profile);
    expect(conf.level).toBe("red");
    expect(conf.reason).toBe(
      (catalog as unknown as { confidence_reasons: Record<string, string> }).confidence_reasons["cluster"],
    );
    expect(ctx.notices.map((n) => n.code)).toEqual(["GM-W002"]);
  });
});

it("an auto-config failure is GM-E007 on the CLI", () => {
  const f = classifyError(new AutoConfigFailedError(new Error("no usable columns")));
  expect([f.code, f.params.reason]).toEqual(["GM-E007", "no usable columns"]);
  expect(formatError(f.code, f.params).exit).toBe(1);
});

describe("zero-config does not merge people who only share a name (#3388)", () => {
  // 4 first x 3 last names over 240 people, each with a unique email and phone,
  // plus 24 near-duplicates (same email and phone, first name misspelled). The
  // name matchkey alone would merge every name combination; negative evidence
  // on phone must stop it, as it does in Python.
  const FIRST = ["Ann", "Bob", "Cara", "Dev"];
  const LAST = ["Smith", "Jones", "Diaz"];
  const rows: Record<string, string>[] = [];
  for (let i = 0; i < 240; i++) {
    const f = FIRST[i % 4]!;
    const l = LAST[Math.floor(i / 4) % 3]!;
    rows.push({ first_name: f, last_name: l, email: `${f}.${l}${i}@example.com`.toLowerCase(), phone: `555-${String(i).padStart(5, "0")}` });
  }
  for (let i = 0; i < 240; i += 10) rows.push({ ...rows[i]!, first_name: `${rows[i]!.first_name}e` });

  it("finds the 24 planted duplicates and no name-only merges", async () => {
    const result = await dedupe(rows);
    const sizes = [...result.clusters.values()].map((c) => c.size).filter((n) => n >= 2);
    expect(sizes.length).toBe(24);
    expect(sizes.every((n) => n === 2)).toBe(true);
  });
});

describe("promoteNegativeEvidence blocking gate", () => {
  it("ignores multi-pass passes, as Python's _is_in_blocking does", async () => {
    const { promoteNegativeEvidence } = await import("../../src/core/autoconfigNegativeEvidence.js");
    const { computeColumnPriors } = await import("../../src/core/indicators.js");
    const rows = Array.from({ length: 40 }, (_, i) => ({
      first_name: ["Ann", "Bob"][i % 2]!,
      email: `p${i}@example.com`,
      phone: `555-${String(i).padStart(4, "0")}`,
    }));
    const config = {
      matchkeys: [
        { name: "exact_phone", type: "exact" as const, fields: [{ field: "phone", transforms: ["strip"], scorer: "exact", weight: 1 }] },
        { name: "fuzzy", type: "weighted" as const, threshold: 0.85, fields: [{ field: "first_name", transforms: ["lowercase"], scorer: "jaro_winkler", weight: 1 }] },
      ],
      blocking: {
        strategy: "multi_pass" as const,
        keys: [{ fields: ["email"], transforms: ["lowercase"] }],
        passes: [{ fields: ["phone"], transforms: ["strip"] }],
        maxBlockSize: 1000,
        skipOversized: true,
      },
    };
    const out = promoteNegativeEvidence(config as never, rows, computeColumnPriors(rows));
    const fuzzy = out.matchkeys!.find((m) => m.name === "fuzzy") as unknown as { negativeEvidence?: readonly { field: string }[] };
    expect(fuzzy.negativeEvidence?.map((n) => n.field)).toContain("phone");
  });
});
