/**
 * The controller reruns the dedupe pipeline only when a refit changes
 * something the pipeline reads. `cluster.splitWeakBridges` (recorded by
 * `low_transitivity`) has no TS pipeline port, so a cluster-only refit reuses
 * the last profile; any other change (here a matchkey threshold) is measured
 * again. Pipeline runs are counted by wrapping `runDedupePipeline`.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { beforeEach, describe, expect, it, vi } from "vitest";

const calls = vi.hoisted(() => ({ n: 0 }));
vi.mock("../../src/core/pipeline.js", async (importOriginal) => {
  const real = await importOriginal<typeof import("../../src/core/pipeline.js")>();
  return {
    ...real,
    runDedupePipeline: (...args: Parameters<typeof real.runDedupePipeline>) => {
      calls.n += 1;
      return real.runDedupePipeline(...args);
    },
  };
});

import { AutoConfigController, makeControllerBudget } from "../../src/core/autoconfigController.js";
import { HeuristicRefitPolicy, type Rule } from "../../src/core/autoconfigPolicy.js";
import { disableAutoconfigWasm } from "../../src/core/autoconfigWasmBackend.js";
import { StopReason } from "../../src/core/complexityProfile.js";
import type { GoldenMatchConfig, Row } from "../../src/core/types.js";

const here = dirname(fileURLToPath(import.meta.url));

/** person_small: pure-TS rolls it up RED at iteration 0, so the policy is asked. */
function personSmall(): Row[] {
  const ds = JSON.parse(
    readFileSync(join(here, "../parity/fixtures/autoconfig-conformance/person_small.json"), "utf8"),
  ) as { n_rows: number; columns: Record<string, (string | null)[]> };
  const cols = Object.keys(ds.columns);
  return Array.from(
    { length: ds.n_rows },
    (_, i) => Object.fromEntries(cols.map((c) => [c, ds.columns[c]![i] ?? null])) as Row,
  );
}

/** A rule that fires once (at the first iteration) with `edit`, then never. */
function onceRule(name: string, edit: (cfg: GoldenMatchConfig) => GoldenMatchConfig): Rule {
  return ({ config, history }) =>
    history.entries.length === 1
      ? [edit(config), { ruleName: name, rationale: name, configDiff: {} }]
      : null;
}

async function run(rule: Rule) {
  const controller = new AutoConfigController({
    policy: new HeuristicRefitPolicy([rule]),
    budget: makeControllerBudget({ maxSeconds: Number.POSITIVE_INFINITY }),
  });
  calls.n = 0;
  const out = await controller.run(personSmall());
  return { out, pipelineRuns: calls.n };
}

beforeEach(() => disableAutoconfigWasm());

describe("controller profile reuse", () => {
  it("a cluster-only refit reuses the last profile (one pipeline run)", async () => {
    const { out, pipelineRuns } = await run(
      onceRule("split_only", (cfg) => ({ ...cfg, cluster: { splitWeakBridges: true } })),
    );
    const real = out.history.entries.filter((e) => e.iteration >= 0);
    expect(out.history.decisions.map((d) => d.ruleName)).toEqual(["split_only"]);
    expect(out.history.stopReason).toBe(StopReason.POLICY_SATISFIED);
    expect(real).toHaveLength(2);
    // Iteration 0 runs the pipeline; iteration 1 reuses it; the v0 entry
    // re-stamps iteration 0.
    expect(pipelineRuns).toBe(1);
    const [p0, p1] = [real[0]!.profile, real[1]!.profile];
    expect(p1.meta.iteration).toBe(1);
    expect({ ...p1, meta: p0.meta }).toEqual(p0);
  });

  it("a refit the pipeline reads (a matchkey threshold) reruns it", async () => {
    const { out, pipelineRuns } = await run(
      onceRule("threshold_step", (cfg) => ({
        ...cfg,
        matchkeys: (cfg.matchkeys ?? []).map((mk) =>
          mk.type === "weighted" ? { ...mk, threshold: mk.threshold - 0.05 } : mk,
        ),
      })),
    );
    expect(out.history.decisions.map((d) => d.ruleName)).toEqual(["threshold_step"]);
    expect(out.history.entries.filter((e) => e.iteration >= 0)).toHaveLength(2);
    expect(pipelineRuns).toBe(2);
  });
});
