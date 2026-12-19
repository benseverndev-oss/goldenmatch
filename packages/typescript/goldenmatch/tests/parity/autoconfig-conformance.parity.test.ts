/**
 * TS auto-config against the cross-engine auto-config conformance fixture.
 *
 * Each fixture under `fixtures/autoconfig-conformance/` is a seeded data sample
 * plus what Python decides for it, emitted by
 * `packages/python/goldenmatch/scripts/emit_autoconfig_conformance.py` (Python is
 * the reference). Two stages are compared:
 *
 * - `v0`: Python `_legacy_auto_configure_v0` vs TS `autoConfigureRows`.
 * - `committed`: Python `auto_configure_df` (controller-backed) vs the TS
 *   controller `autoConfigureRowsIterate` runs, plus the controller verdict.
 *
 * Every comparison belongs to a decision family (`classify`, `v0.blocking`,
 * `committed.matchkeys.fields`, `controller.health`, ...). Divergences are listed
 * in `KNOWN` by family, with the datasets that diverge, and compared EXACTLY in
 * both directions: a new divergence fails, and so does a listed one that has
 * stopped diverging. Plan step 6 phase 3 closes them one family per PR.
 *
 * Two modes, each with its own exact ratchet. `wasm` registers the autoconfig
 * wasm backend (`enableAutoconfigWasm()`), which the batteries `goldenmatch`
 * entry does at import since M2 (decision AC-1), so it is the default TS mode:
 * the classifier, the strong-id union, the controller's refit / stop /
 * commit / health decisions (M3), the field decision (M4), the composite
 * identity matchkeys (M5) and the weighted threshold (M9) run in the shared
 * Rust core. `pure` is the lean
 * `goldenmatch/core` path, the pure-TS ports pinned to the core. `KNOWN_WASM` lists only the families whose datasets differ from
 * `KNOWN` in wasm mode.
 *
 * Determinism clamp, mirrored from the emitter: the controller's wall-clock
 * budget is lifted, so a slow runner cannot turn a `green` stop into a
 * `budget_time` one. Everything else is `autoConfigureRowsIterate` verbatim.
 */
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { autoConfigureRows, classifyColumn, type ClassifiedKind } from "../../src/core/autoconfig.js";
import { AutoConfigController, makeControllerBudget } from "../../src/core/autoconfigController.js";
import { HeuristicRefitPolicy } from "../../src/core/autoconfigPolicy.js";
import { DEFAULT_RULES_V1_7_V1_8 } from "../../src/core/autoconfigRules.js";
import { complexityHealth } from "../../src/core/complexityProfile.js";
import { profileRows } from "../../src/core/profiler.js";
import { enableAutoconfigWasm } from "../../src/core/autoconfigWasm.js";
import { applyAutoconfigExclusions } from "../../src/core/autoconfigExclusionsCore.js";
import { disableAutoconfigWasm } from "../../src/core/autoconfigWasmBackend.js";
import type { GoldenMatchConfig, MatchkeyConfig, Row } from "../../src/core/types.js";

// ---------------------------------------------------------------------------
// Fixture shape (snake_case: Python's wire)
// ---------------------------------------------------------------------------

interface Field {
  field: string | null;
  transforms: string[];
  scorer: string | null;
  weight: number | null;
}
interface Ne {
  field: string;
  transforms: string[];
  scorer: string;
  threshold: number | null;
  penalty: number | null;
}
interface Mk {
  name: string;
  type: string | null;
  threshold: number | null;
  fields: Field[];
  negative_evidence: Ne[];
}
interface BlockKey {
  fields: string[];
  transforms: string[];
}
interface Blocking {
  strategy: string;
  keys: BlockKey[];
  passes: BlockKey[];
  max_block_size: number;
  skip_oversized: boolean;
}
interface Config {
  matchkeys: Mk[];
  blocking: Blocking | null;
}
interface Controller {
  health: string | null;
  stop_reason: string | null;
  decisions: string[];
  n_errors: number;
}
interface Stage {
  refused: string | null;
  config: Config | null;
}
interface Committed extends Stage {
  controller: Controller | null;
  exclusions: string[];
}
interface Dataset {
  id: string;
  note: string;
  n_rows: number;
  columns: Record<string, (string | null)[]>;
  expected: {
    classify: Record<string, string>;
    budget: { max_iterations: number; sample_size_default: number; sample_skip_below: number };
    v0: Stage;
    committed: Committed;
  };
}

const dir = join(dirname(fileURLToPath(import.meta.url)), "fixtures/autoconfig-conformance");
const DATASETS: Dataset[] = readdirSync(dir)
  .filter((f) => f.endsWith(".json"))
  .sort()
  .map((f) => JSON.parse(readFileSync(join(dir, f), "utf8")) as Dataset);

function toRows(ds: Dataset): Row[] {
  const cols = Object.keys(ds.columns);
  const rows: Row[] = [];
  for (let i = 0; i < ds.n_rows; i++) {
    const r: Record<string, string | null> = {};
    for (const c of cols) r[c] = ds.columns[c]![i] ?? null;
    rows.push(r as Row);
  }
  return rows;
}

// ---------------------------------------------------------------------------
// TS -> fixture shape
// ---------------------------------------------------------------------------

/** TS classifier kind -> Python col_type vocabulary. */
const KIND_TO_COL_TYPE: Record<ClassifiedKind, string> = {
  email: "email",
  phone: "phone",
  zip: "zip",
  geo: "geo",
  date: "date",
  year: "year",
  name: "name",
  multi_name: "multi_name",
  id: "identifier",
  address: "address",
  description: "description",
  numeric: "numeric",
  text: "string",
};

const r6 = (x: number | null | undefined): number | null =>
  x === null || x === undefined || !Number.isFinite(x) ? null : Math.round(x * 1e6) / 1e6;

function tsMatchkey(mk: MatchkeyConfig): Mk {
  const exact = mk.type === "exact";
  return {
    name: mk.name,
    type: mk.type,
    threshold: r6(mk.threshold),
    // Python leaves scorer/weight unset on exact fields; TS stamps "exact"/1.0.
    // That is representation, not a decision, so exact fields compare as unset.
    fields: mk.fields.map((f) => ({
      field: f.field,
      transforms: [...f.transforms],
      scorer: exact ? null : (f.scorer ?? null),
      weight: exact ? null : r6(f.weight),
    })),
    negative_evidence: (mk.negativeEvidence ?? []).map((n) => ({
      field: n.field,
      transforms: [...n.transforms],
      scorer: n.scorer,
      threshold: r6(n.threshold),
      penalty: r6(n.penalty),
    })),
  };
}

function tsConfig(cfg: GoldenMatchConfig): Config {
  const mks = cfg.matchkeys ?? cfg.matchSettings ?? [];
  const b = cfg.blocking;
  return {
    matchkeys: mks.map(tsMatchkey),
    blocking:
      b === undefined
        ? null
        : {
            strategy: b.strategy,
            keys: b.keys.map((k) => ({ fields: [...k.fields], transforms: [...k.transforms] })),
            passes: (b.passes ?? []).map((k) => ({ fields: [...k.fields], transforms: [...k.transforms] })),
            max_block_size: b.maxBlockSize,
            skip_oversized: b.skipOversized,
          },
  };
}

// Python's fixture writes exact-field scorer/weight as null already; normalize
// the same way so the comparison is symmetric.
function pyConfig(cfg: Config): Config {
  return {
    ...cfg,
    matchkeys: cfg.matchkeys.map((mk) =>
      mk.type === "exact"
        ? { ...mk, fields: mk.fields.map((f) => ({ ...f, scorer: null, weight: null })) }
        : mk,
    ),
  };
}

// ---------------------------------------------------------------------------
// Decision families
// ---------------------------------------------------------------------------

type Families = Map<string, { python: unknown; ts: unknown }>;

/** Per-family projections of one config, so each family diverges independently. */
function configFamilies(prefix: string, py: Config | null, ts: Config | null, out: Families): void {
  const pyMks = py?.matchkeys ?? [];
  const tsMks = ts?.matchkeys ?? [];
  const byName = (mks: Mk[]) => new Map(mks.map((m) => [m.name, m]));
  const pyBy = byName(pyMks);
  const tsBy = byName(tsMks);
  const common = [...pyBy.keys()].filter((n) => tsBy.has(n)).sort();
  const project = (by: Map<string, Mk>, f: (m: Mk) => unknown) =>
    Object.fromEntries(common.map((n) => [n, f(by.get(n)!)]));

  out.set(`${prefix}.matchkeys.set`, {
    python: pyMks.map((m) => `${m.name}:${m.type}`).sort(),
    ts: tsMks.map((m) => `${m.name}:${m.type}`).sort(),
  });
  // fields + transforms + scorer of every matchkey both engines emit
  const shape = (m: Mk) => m.fields.map((f) => `${f.field}|${f.transforms.join(",")}|${f.scorer}`);
  out.set(`${prefix}.matchkeys.fields`, { python: project(pyBy, shape), ts: project(tsBy, shape) });
  const weights = (m: Mk) => m.fields.map((f) => f.weight);
  out.set(`${prefix}.matchkeys.weights`, { python: project(pyBy, weights), ts: project(tsBy, weights) });
  const threshold = (m: Mk) => m.threshold;
  out.set(`${prefix}.matchkeys.threshold`, {
    python: project(pyBy, threshold),
    ts: project(tsBy, threshold),
  });
  const ne = (m: Mk) => m.negative_evidence;
  out.set(`${prefix}.negative_evidence`, { python: project(pyBy, ne), ts: project(tsBy, ne) });
  out.set(`${prefix}.blocking`, { python: py?.blocking ?? null, ts: ts?.blocking ?? null });
}

async function tsCommitted(rows: Row[]) {
  // autoConfigureRowsIterate, with the wall-clock budget lifted (see header):
  // the M6 exclusions first, then the controller on the remaining columns.
  const { rows: candidates, exclusions } = applyAutoconfigExclusions(rows);
  const controller = new AutoConfigController({
    policy: new HeuristicRefitPolicy(DEFAULT_RULES_V1_7_V1_8),
    budget: makeControllerBudget({ maxSeconds: Number.POSITIVE_INFINITY }),
  });
  return { run: await controller.run(candidates), exclusions };
}

async function families(ds: Dataset): Promise<Families> {
  const rows = toRows(ds);
  const out: Families = new Map();
  const exp = ds.expected;

  const tsClassify = Object.fromEntries(
    profileRows(rows).columns.map((p) => [p.name, KIND_TO_COL_TYPE[classifyColumn(p)]]),
  );
  out.set("classify", { python: exp.classify, ts: tsClassify });

  const b = makeControllerBudget();
  out.set("budget", {
    python: exp.budget,
    ts: {
      max_iterations: b.maxIterations,
      sample_size_default: b.sampleSizeDefault,
      sample_skip_below: b.sampleSkipBelow,
    },
  });

  // ---- v0 ----
  let tsV0: Config | null = null;
  let tsV0Refused: string | null = null;
  try {
    tsV0 = tsConfig(autoConfigureRows(rows));
  } catch (e) {
    tsV0Refused = (e as Error).name;
  }
  out.set("v0.refused", { python: exp.v0.refused, ts: tsV0Refused });
  configFamilies("v0", exp.v0.config && pyConfig(exp.v0.config), tsV0, out);

  // ---- committed + controller verdict ----
  let tsC: Config | null = null;
  let tsRefused: string | null = null;
  let ctrl: Controller | null = null;
  let tsExclusions: string[] = [];
  try {
    const { run, exclusions } = await tsCommitted(rows);
    tsExclusions = exclusions.map((e) => e.column).sort();
    tsC = tsConfig(run.committedConfig);
    ctrl = {
      health: complexityHealth(run.profile),
      stop_reason: run.history.stopReason,
      decisions: run.history.decisions.map((d) => d.ruleName),
      n_errors: run.history.errors.length,
    };
  } catch (e) {
    tsRefused = (e as Error).name;
  }
  out.set("committed.refused", { python: exp.committed.refused, ts: tsRefused });
  // M6: both engines run the GoldenCheck exclusion detectors (autoconfig-core).
  out.set("committed.exclusions", { python: exp.committed.exclusions, ts: tsExclusions });
  configFamilies("committed", exp.committed.config && pyConfig(exp.committed.config), tsC, out);
  const pc = exp.committed.controller;
  out.set("controller.health", { python: pc?.health ?? null, ts: ctrl?.health ?? null });
  out.set("controller.stop_reason", { python: pc?.stop_reason ?? null, ts: ctrl?.stop_reason ?? null });
  out.set("controller.decisions", { python: pc?.decisions ?? null, ts: ctrl?.decisions ?? null });
  out.set("controller.errors", { python: pc?.n_errors ?? null, ts: ctrl?.n_errors ?? null });
  return out;
}

// ---------------------------------------------------------------------------
// Known divergences: family -> datasets that diverge, and why
// ---------------------------------------------------------------------------

const KNOWN: Record<string, { reason: string; datasets: string[] }> = {
  // `classify` closed in M2: TS classifies with the core's classify_columns
  // (batteries default) or its pinned pure-TS port, over up to 1,000 sampled
  // values per column as Python does, with no TS name-override layer on top.
  "v0.matchkeys.set": {
    reason:
      "the product domain extractor's `domain_exact_model` / `domain_exact_model_norm` (M10). " +
      "The person / biblio composites (`exact_identity`, `phonetic_identity`) closed with M5",
    datasets: ["product_small"],
  },
  "v0.matchkeys.fields": {
    reason:
      "scorer choice converges (M4: one `decide_fields` owner; the noise-aware `jaro_winkler` " +
      "upgrade and the `qgram` short-code route now run on TS too). Biblio converged with " +
      "classify (M2); company and person_small converged once `address_normalize` / " +
      "`legal_form_strip` ran on TS (AC-4, transforms-core). What remains is not the decision: " +
      "product lacks the domain-extracted `__color__` field (M10), and person_medium differs " +
      "only in the M5 composite keys' name order (TS builds `exact_identity` / " +
      "`phonetic_identity` as last_name, first_name, dob; Python as first_name, last_name, dob)",
    datasets: ["person_medium", "product_small"],
  },
  "v0.matchkeys.weights": {
    reason:
      "the product `__color__` field (0.2) is Python-only (M10). The `description` weight (1.5) " +
      "converged with classify (M2)",
    datasets: ["product_small"],
  },
  "v0.matchkeys.threshold": {
    reason:
      "the decision is one owner since M9 (ladder, nudge and blocking rescale in `autoconfig-core`, " +
      "`weighted_threshold.rs`; fed Python's inputs it gives Python's values, see " +
      "autoconfig-threshold-core.parity.test.ts). What differs is the input: since M2 TS reaches " +
      "the same 0.70 ladder on biblio, but Python also scores and blocks on the extracted " +
      "`__title_key__`, which the rescale drops (0.70 -> 0.6368). TS shares the blocking builder " +
      "since M7, and the extraction itself since the M10 prerequisite, but TS auto-config does " +
      "not call it yet, so it has no such field to score or block on (M10). Product is " +
      "the same rescale over `__brand__` blocking (0.6442, M10)",
    datasets: ["biblio_small", "product_small"],
  },
  "v0.blocking": {
    reason:
      "the builder is single-sourced in autoconfig-core since M7 (person and company converged). " +
      "What remains is its input: Python blocks on domain-derived keys (`__title_key__`+year on " +
      "biblio, `__brand__` on product) that TS does not extract (M10). Without them TS keys biblio " +
      "on `year` and routes product's description corpus to near-duplicate blocking",
    datasets: ["biblio_small", "product_small"],
  },
  "committed.matchkeys.set": {
    reason: "same as v0.matchkeys.set (the controller does not add or remove these)",
    datasets: ["product_small"],
  },
  "committed.matchkeys.fields": {
    reason:
      "same as v0.matchkeys.fields (composite name order on person_medium, domain on product); " +
      "on product both engines now drop the excluded `description` (M6), leaving only the " +
      "domain-extracted `__color__` field (M10)",
    datasets: ["person_medium", "product_small"],
  },
  "committed.matchkeys.weights": {
    reason: "same as v0.matchkeys.weights",
    datasets: ["product_small"],
  },
  "committed.matchkeys.threshold": {
    reason:
      "data-derived weighted threshold as in v0 (product moves to 0.7111 after the exclusion). " +
      "person_medium converged with M7: TS now blocks on `phone` as Python does, so it no longer " +
      "promotes NE onto `exact_email`",
    datasets: ["biblio_small", "product_small"],
  },
  "committed.blocking": {
    reason:
      "v0.blocking carried through (person and company converged in M7, sparse_person in M6). " +
      "On product Python's `uniform_heavy_blocking` refit re-keys `__brand__` blocking to `title`; " +
      "TS never had the derived key, so its refit lands elsewhere",
    datasets: ["biblio_small", "product_small"],
  },
  "controller.health": {
    reason:
      "product_small: without the derived `__brand__` key (M10) TS blocks differently " +
      "(v0.blocking) and rolls up RED on low transitivity; Python's `uniform_heavy_blocking` refit " +
      "moves it to GREEN. person_medium converged with M7 (both block on `phone`)",
    datasets: ["product_small"],
  },
  "controller.stop_reason": {
    reason: "follows controller.health (product_small stops `policy_satisfied`)",
    datasets: ["product_small"],
  },
  "controller.decisions": {
    reason:
      "downstream of blocking: product_small never reaches `uniform_heavy_blocking` without the " +
      "derived `__brand__` key (person_medium converged with M7); on " +
      "biblio_small TS records `low_transitivity`'s split but its pipeline cannot split weak " +
      "bridges (no TS port of `transitive_consistency`), so `bridge_edge_count` never drops, " +
      "`rule_effect_was_negative` stops the rule and Python's second `low_transitivity` + " +
      "`recall_gap_suspected` never follow",
    datasets: ["biblio_small", "product_small"],
  },
};

/**
 * Wasm mode: families whose diverging datasets differ from `KNOWN`. Empty since
 * M2: the wasm mode (the batteries default since AC-1) and the lean pure-TS
 * mode now diverge from Python in exactly the same places. Before M2 the
 * classifier and the strong-id union differed between the modes, and before M4
 * biblio's controller verdict did.
 */
const KNOWN_WASM: Record<string, { reason: string; datasets: string[] }> = {};

const MODES = [
  { name: "pure", wasm: false, known: KNOWN },
  { name: "wasm", wasm: true, known: { ...KNOWN, ...KNOWN_WASM } },
] as const;

afterEach(() => disableAutoconfigWasm());

describe("auto-config conformance: TS == Python per decision family", () => {
  it("covers a spread of shapes and sizes", () => {
    expect(DATASETS.length).toBeGreaterThanOrEqual(8);
    expect(DATASETS.some((d) => d.n_rows >= 5000)).toBe(true);
    expect(DATASETS.some((d) => d.n_rows < 1000)).toBe(true);
  });

  for (const mode of MODES) {
    it(
      `diverges exactly where KNOWN says (${mode.name})`,
      async () => {
        if (mode.wasm) enableAutoconfigWasm();
        else disableAutoconfigWasm();
        const diverged = new Map<string, string[]>();
        const detail: string[] = [];
        for (const ds of DATASETS) {
          for (const [family, { python, ts }] of await families(ds)) {
            if (JSON.stringify(python) === JSON.stringify(ts)) continue;
            diverged.set(family, [...(diverged.get(family) ?? []), ds.id]);
            detail.push(
              `${family} @ ${ds.id}\n  python: ${JSON.stringify(python)}\n  ts:     ${JSON.stringify(ts)}`,
            );
          }
        }
        if (process.env.AUTOCONFIG_CONFORMANCE_REPORT) console.log(detail.join("\n"));
        const observed = Object.fromEntries([...diverged].sort(([a], [b]) => a.localeCompare(b)));
        const known = Object.fromEntries(
          Object.entries(mode.known)
            .map(([f, k]) => [f, [...k.datasets].sort()] as const)
            .sort(([a], [b]) => a.localeCompare(b)),
        );
        expect(observed, detail.join("\n")).toEqual(known);
      },
      600_000,
    );
  }
});
