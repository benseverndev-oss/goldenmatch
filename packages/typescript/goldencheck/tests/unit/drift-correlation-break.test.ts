/**
 * The drift detector's correlation_break rule (mirrors Python
 * `goldencheck.drift.detector._check_correlations`): a strong baseline
 * correlation whose MAGNITUDE drops by more than 0.1 is a break.
 *
 * Regressions pinned here:
 * - Cramer's V strong -> weak reported nothing: the drift path read the
 *   analyzer entry, which is null below the moderate cutoff, so the biggest
 *   possible drop was skipped as "not computable".
 * - A strong NEGATIVE Pearson that decays to ~0 reported nothing: the drop was
 *   `baseline - current` (-0.95 - 0 < 0.1), not a drop in |r|.
 */
import { describe, it, expect } from "vitest";
import { runDriftChecks } from "../../src/core/drift/detector.js";
import type { BaselineProfile, CorrelationEntry } from "../../src/core/baseline/models.js";
import { TabularData } from "../../src/core/data.js";

function baselineWith(entry: CorrelationEntry): BaselineProfile {
  return {
    sourceFilename: null,
    rowCount: 0,
    columnCount: 2,
    stats: {},
    functionalDeps: [],
    candidateKeys: [],
    temporalOrders: [],
    correlations: [entry],
    patterns: {},
    confidencePriors: {},
    semanticTypes: {},
  };
}

const breaks = (rows: Record<string, unknown>[], entry: CorrelationEntry) =>
  runDriftChecks(new TabularData(rows), baselineWith(entry)).filter(
    (f) => f.check === "correlation_break",
  );

describe("drift correlation_break", () => {
  it("reports a strong-to-weak Cramer's V drop", () => {
    // 3x3 with every cell equally populated: V == 0 (independent).
    const rows: Record<string, unknown>[] = [];
    for (let rep = 0; rep < 10; rep++)
      for (const a of ["p", "q", "r"]) for (const b of ["u", "v", "w"]) rows.push({ a, b });
    const found = breaks(rows, {
      col1: "a", col2: "b", method: "cramers_v", value: 0.95, strength: "strong",
    });
    expect(found).toHaveLength(1);
    expect(found[0]!.metadata!["current_value"]).toBeLessThan(0.4);
    expect(found[0]!.metadata!["drop"]).toBeGreaterThan(0.1);
  });

  it("reports a strong negative Pearson that decays to ~0", () => {
    // Orthogonal pattern: x cycles 0..3, y cycles 0,1 twice per x cycle -> r == 0.
    const rows: Record<string, unknown>[] = [];
    for (let i = 0; i < 80; i++) rows.push({ x: i % 4, y: [0, 1, 1, 0][i % 4]! });
    const found = breaks(rows, {
      col1: "x", col2: "y", method: "pearson", value: -0.95, strength: "strong",
    });
    expect(found).toHaveLength(1);
    expect(found[0]!.metadata!["drop"]).toBeGreaterThan(0.1);
  });

  it("does not report a strong negative correlation that holds", () => {
    const rows: Record<string, unknown>[] = [];
    for (let i = 0; i < 80; i++) rows.push({ x: i, y: -2 * i + (i % 3) });
    expect(
      breaks(rows, { col1: "x", col2: "y", method: "pearson", value: -0.95, strength: "strong" }),
    ).toEqual([]);
  });
});
