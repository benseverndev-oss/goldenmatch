/**
 * autoconfigConfidence.ts -- the user-facing auto-config verdict (ADR 0071):
 * the run summary's `confidence` ({level, reason}) and a GM-W002 notice when
 * the controller could not reach a config it trusts. Mirrors Python's
 * `record_confidence` + `_first_subprofile_at` in `autoconfig_controller.py`.
 */
import { catalog, type ConfidenceLevel } from "./outputContract.js";
import type { RunContext } from "./outputRun.js";
import {
  blockingHealth,
  clusterHealth,
  complexityHealth,
  dataHealth,
  domainHealth,
  HealthVerdict,
  matchkeyHealth,
  profileScoringHealth,
  type ComplexityProfile,
} from "./complexityProfile.js";

const LEVEL: Record<HealthVerdict, ConfidenceLevel> = {
  [HealthVerdict.GREEN]: "green",
  [HealthVerdict.YELLOW]: "amber",
  [HealthVerdict.RED]: "red",
};

/** The first check (canonical order) at `verdict`; "rollup" if none is. */
function weakestCheck(p: ComplexityProfile, verdict: HealthVerdict): string {
  const n = p.data.nRows;
  const checks: [string, HealthVerdict][] = [
    ["data", dataHealth(p.data)],
    ["domain", domainHealth(p.domain)],
    ["matchkey", matchkeyHealth(p.matchkey)],
    ["blocking", blockingHealth(p.blocking, n)],
    ["scoring", profileScoringHealth(p)],
    ["cluster", clusterHealth(p.cluster, n)],
  ];
  return checks.find(([, h]) => h === verdict)?.[0] ?? "rollup";
}

/** Record the committed profile's verdict on `ctx`; GM-W002 on RED. */
export function recordConfidence(
  ctx: RunContext,
  profile: ComplexityProfile,
): { level: ConfidenceLevel; reason: string } {
  const health = complexityHealth(profile);
  const level = LEVEL[health];
  const reasons = (catalog as unknown as { confidence_reasons: Record<string, string> })
    .confidence_reasons;
  const reason =
    level === "green" ? "" : (reasons[weakestCheck(profile, health)] ?? reasons["rollup"] ?? "");
  ctx.confidence = { level, reason };
  if (health === HealthVerdict.RED) ctx.notice("GM-W002");
  return ctx.confidence;
}
