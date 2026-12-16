/**
 * loader.ts — instantiate infermap-wasm and adapt it to an InfermapBackend.
 * The wasm-bindgen glue import is dynamic (absent in a default checkout).
 */
import type { DetectionResult } from "goldencheck-types";
import type { InfermapBackend, RawLayerDetection } from "./backend.js";

export async function instantiateBackend(bytes: Uint8Array): Promise<InfermapBackend> {
  const glue = (await import("./artifacts/infermap_wasm.js" as string)) as {
    default: (input: { module_or_path: Uint8Array }) => Promise<unknown>;
    detect_domain_json: (input_json: string) => string;
    detect_identity_layers_json: (input_json: string) => string;
    exact_score: (a: string, b: string) => number;
    fuzzy_name_score: (a: string, b: string) => number;
    initialism_score: (a: string, b: string) => number | undefined;
    profile_score: (
      srcDtype: string, tgtDtype: string,
      srcNull: number, tgtNull: number, srcUniq: number, tgtUniq: number,
      srcValCount: number, tgtValCount: number, srcAvgLen: number, tgtAvgLen: number,
    ) => number;
    pattern_match_types: (samples: string[]) => Uint32Array;
    linear_sum_assignment_flat: (cost: Float64Array, rows: number, cols: number) => Uint32Array;
  };
  await glue.default({ module_or_path: bytes });
  return {
    detectDomain(columns, domains, minScore) {
      // One JSON crossing per call (perf-audit lesson).
      const input = JSON.stringify({ columns, domains, min_score: minScore });
      return JSON.parse(glue.detect_domain_json(input)) as DetectionResult;
    },
    detectIdentityLayers(columns, roles, typeHints, minScore) {
      const input = JSON.stringify({
        columns,
        roles,
        type_hints: typeHints,
        min_score: minScore,
      });
      return JSON.parse(glue.detect_identity_layers_json(input)) as RawLayerDetection;
    },
    exactScore: (a, b) => glue.exact_score(a, b),
    fuzzyNameScore: (a, b) => glue.fuzzy_name_score(a, b),
    initialismScore: (a, b) => glue.initialism_score(a, b) ?? null,
    profileScore: (sd, td, sn, tn, su, tu, sv, tv, sl, tl) =>
      glue.profile_score(sd, td, sn, tn, su, tu, sv, tv, sl, tl),
    patternMatchTypes: (samples) => Array.from(glue.pattern_match_types(samples)),
    linearSumAssignment: (cost, rows, cols) => glue.linear_sum_assignment_flat(cost, rows, cols),
  };
}
