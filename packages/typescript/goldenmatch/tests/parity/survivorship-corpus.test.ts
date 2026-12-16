/**
 * TS `mergeField` against the survivorship conformance corpus.
 *
 * The corpus is emitted from Python `merge_field` (the reference) by
 * `packages/python/goldenmatch/scripts/emit_survivorship_corpus.py`, which writes
 * this copy and the one `survivorship-core` reads. Each case is one field of one
 * cluster; TS must give the same value, confidence and winning member.
 *
 * Divergences are listed in `KNOWN` by strategy and compared EXACTLY in both
 * directions: a new divergence fails, and so does a listed strategy that has
 * stopped diverging. Plan step 4 removes them by routing TS to the Rust core.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { mergeField } from "../../src/core/golden.js";
import type { GoldenFieldRule } from "../../src/core/types.js";

interface Case {
  readonly id: number;
  readonly strategy: string;
  readonly values: readonly (string | null)[];
  readonly sources: readonly string[];
  readonly source_priority?: readonly string[];
  readonly dates?: readonly (string | null)[];
  readonly quality_weights?: readonly number[];
  readonly pair_scores?: readonly [number, number, number][];
  readonly expected: {
    readonly value: string | null;
    readonly confidence: number;
    readonly source_index: number | null;
  };
}

const here = dirname(fileURLToPath(import.meta.url));
const corpus = JSON.parse(
  readFileSync(join(here, "fixtures/survivorship/survivorship_corpus.json"), "utf8"),
) as { cases: Case[] };

/**
 * Strategy -> why TS differs from merge_field. TS implements five of the eight
 * strategies and throws "Unknown strategy" on the rest (a case whose members all
 * agree still matches, through the shared early-out), and takes no pair scores.
 */
const KNOWN: Record<string, string> = {
  longest_value: "not implemented in TS: throws Unknown strategy",
  unanimous_or_null: "not implemented in TS: throws Unknown strategy",
  confidence_majority: "not implemented in TS: throws Unknown strategy",
};

function run(c: Case): { value: unknown; confidence: number; sourceIndex: number | null } | string {
  const rule = {
    strategy: c.strategy,
    ...(c.source_priority !== undefined ? { sourcePriority: c.source_priority } : {}),
    ...(c.strategy === "most_recent" ? { dateColumn: "d" } : {}),
  } as GoldenFieldRule;
  try {
    return mergeField(c.values, rule, {
      ...(c.strategy === "source_priority" ? { sources: c.sources } : {}),
      ...(c.dates !== undefined ? { dates: c.dates } : {}),
      ...(c.quality_weights !== undefined ? { qualityWeights: c.quality_weights } : {}),
    });
  } catch (e) {
    return (e as Error).message;
  }
}

describe("survivorship corpus: TS mergeField == Python merge_field", () => {
  it("covers every strategy", () => {
    expect(new Set(corpus.cases.map((c) => c.strategy)).size).toBe(8);
  });

  it("matches on every case outside the known divergences", () => {
    const diverged = new Map<string, string[]>();
    for (const c of corpus.cases) {
      const got = run(c);
      const ok =
        typeof got !== "string" &&
        got.value === c.expected.value &&
        got.sourceIndex === c.expected.source_index &&
        Math.abs(got.confidence - c.expected.confidence) <= 1e-12;
      if (!ok) {
        const list = diverged.get(c.strategy) ?? [];
        list.push(`${c.id}: got ${JSON.stringify(got)}, want ${JSON.stringify(c.expected)}`);
        diverged.set(c.strategy, list);
      }
    }
    const unexpected = [...diverged].filter(([s]) => !(s in KNOWN));
    expect(unexpected, "new divergences").toEqual([]);
    const fixed = Object.keys(KNOWN).filter((s) => !diverged.has(s));
    expect(fixed, "now matches: drop from KNOWN").toEqual([]);
  });
});
