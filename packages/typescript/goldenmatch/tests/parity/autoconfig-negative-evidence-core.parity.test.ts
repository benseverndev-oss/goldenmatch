/**
 * M8, TS half: the negative-evidence gate reaches `autoconfig-core`.
 *
 * 1. Replay: `negative_evidence_vectors.json` (copied from
 *    `autoconfig-core/golden/` by `scripts/build_autoconfig_wasm.mjs`) holds
 *    random configs, real Arrow frames' measurements and column priors, and the
 *    negative evidence the PURE PYTHON reference promoted for each (emitted by
 *    `packages/python/goldenmatch/scripts/emit_negative_evidence_core_vectors.py`).
 *    Every case goes through `decideNegativeEvidence`, the entry the host calls,
 *    once with the wasm backend registered (the core) and once without (the
 *    pure-TS port of the Rust), and both must equal Python exactly.
 * 2. Host: `promoteNegativeEvidence` measures what the core asks for (the
 *    need round-trip), and the frame facts TS gained in M8 (nulls as one value,
 *    the row key, the numeric id) decide as Python does.
 * 3. Route: the controller's `promoteNegativeEvidence` on the conformance
 *    datasets calls the kernel with the backend registered (counted, never
 *    zero) and gives the same config as the pure port, which makes no call.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { enableAutoconfigWasm } from "../../src/core/autoconfigWasm.js";
import { disableAutoconfigWasm } from "../../src/core/autoconfigWasmBackend.js";
import {
  decideNegativeEvidence,
  negativeEvidenceCoreCalls,
  resetNegativeEvidenceCoreCalls,
  type NeInput,
  type NeOutput,
} from "../../src/core/autoconfigNegativeEvidenceCore.js";
import { promoteNegativeEvidence } from "../../src/core/autoconfigNegativeEvidence.js";
import { autoConfigureRows } from "../../src/core/autoconfig.js";
import { computeColumnPriors } from "../../src/core/indicators.js";
import type { GoldenMatchConfig, MatchkeyConfig, Row } from "../../src/core/types.js";

const here = dirname(fileURLToPath(import.meta.url));

interface Case {
  input: NeInput;
  expected: NeOutput;
}
const VECTORS = JSON.parse(
  readFileSync(join(here, "fixtures/autoconfig/negative_evidence_vectors.json"), "utf8"),
) as { cases: Case[] };

afterEach(() => {
  disableAutoconfigWasm();
  resetNegativeEvidenceCoreCalls();
});

describe("negative-evidence vectors: TS == Python reference", () => {
  it("has the full vector set, every branch firing", () => {
    expect(VECTORS.cases.length).toBeGreaterThanOrEqual(300);
    const adds = VECTORS.cases.flatMap((c) =>
      c.expected.kind === "decided" ? c.expected.matchkeys.flatMap((m) => m.add) : [],
    );
    expect(adds.some((f) => f.penalty !== 0.3)).toBe(true); // FD-admitted
    expect(adds.some((f) => f.scorer === "exact" && f.transforms.length === 0)).toBe(true); // numeric id
    expect(
      VECTORS.cases.some(
        (c) => c.expected.kind === "decided" && c.expected.matchkeys.some((m) => m.row_keys.length > 0),
      ),
    ).toBe(true);
  });

  it("wasm core replays every case exactly", () => {
    enableAutoconfigWasm();
    VECTORS.cases.forEach((c, i) => {
      expect(decideNegativeEvidence(c.input), `case ${i}`).toEqual(c.expected);
    });
    expect(negativeEvidenceCoreCalls.decideNegativeEvidence).toBe(VECTORS.cases.length);
  });

  it("pure-TS fallback replays every case exactly, with no kernel call", () => {
    VECTORS.cases.forEach((c, i) => {
      expect(decideNegativeEvidence(c.input), `case ${i}`).toEqual(c.expected);
    });
    expect(negativeEvidenceCoreCalls.decideNegativeEvidence).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// 2. Host measurements
// ---------------------------------------------------------------------------

const exact = (name: string, field: string): MatchkeyConfig =>
  ({ name, type: "exact", fields: [{ field, transforms: [], scorer: "exact", weight: 1 }] }) as MatchkeyConfig;

const hostConfig: GoldenMatchConfig = { matchkeys: [exact("exact_email", "email")] } as GoldenMatchConfig;
const prior = { identityScore: 0.9, corruptionScore: 0 };

function neFields(cfg: GoldenMatchConfig): { field: string; scorer: string }[] {
  const mk = (cfg.matchkeys ?? [])[0] as unknown as {
    negativeEvidence?: readonly { field: string; scorer: string }[];
  };
  return (mk.negativeEvidence ?? []).map((n) => ({ field: n.field, scorer: n.scorer }));
}

describe("promoteNegativeEvidence host facts (both modes)", () => {
  for (const mode of ["pure", "wasm"] as const) {
    it(`${mode}: row key skipped, numeric id exact, nulls one value`, () => {
      if (mode === "wasm") enableAutoconfigWasm();
      const rows: Row[] = Array.from({ length: 10 }, (_, i) => ({
        email: `e${i}@x`,
        id: `r${i}`, // unique generic: a row key
        acct: String(1000 + (i % 6)), // digit strings, 0.6: compares exact
        tag: i < 4 ? `t${i}` : null, // 4 values + null = 0.5 (Python n_unique)
      })) as Row[];
      const out = promoteNegativeEvidence(hostConfig, rows, {
        email: prior,
        id: prior,
        acct: prior,
        tag: prior,
      });
      expect(neFields(out)).toEqual([
        { field: "acct", scorer: "exact" },
        { field: "tag", scorer: "ensemble" },
      ]);
      const mk = (out.matchkeys ?? [])[0] as { threshold?: number };
      expect(mk.threshold).toBe(0.5);
      if (mode === "wasm") {
        // need cardinality, need numeric id, decided
        expect(negativeEvidenceCoreCalls.decideNegativeEvidence).toBe(3);
      } else {
        expect(negativeEvidenceCoreCalls.decideNegativeEvidence).toBe(0);
      }
    });
  }
});

// ---------------------------------------------------------------------------
// 3. Route on the conformance datasets
// ---------------------------------------------------------------------------

interface Dataset {
  n_rows: number;
  columns: Record<string, (string | null)[]>;
}

function load(id: string): Row[] {
  const ds = JSON.parse(
    readFileSync(join(here, "fixtures/autoconfig-conformance", `${id}.json`), "utf8"),
  ) as Dataset;
  const cols = Object.keys(ds.columns);
  const rows: Row[] = [];
  for (let i = 0; i < ds.n_rows; i++) {
    const r: Record<string, string | null> = {};
    for (const c of cols) r[c] = ds.columns[c]![i] ?? null;
    rows.push(r as Row);
  }
  return rows;
}

describe("promoteNegativeEvidence routes the gate", () => {
  for (const id of ["person_small", "person_medium", "company_small", "id_heavy_medium", "sparse_person"]) {
    it(`${id}: wasm and pure give the same config`, () => {
      const rows = load(id);
      const v0 = autoConfigureRows(rows);
      const priors = computeColumnPriors(rows);
      enableAutoconfigWasm();
      const viaCore = promoteNegativeEvidence(v0, rows, priors);
      expect(negativeEvidenceCoreCalls.decideNegativeEvidence).toBeGreaterThan(0);
      disableAutoconfigWasm();
      resetNegativeEvidenceCoreCalls();
      const viaPure = promoteNegativeEvidence(v0, rows, priors);
      expect(negativeEvidenceCoreCalls.decideNegativeEvidence).toBe(0);
      expect(viaCore).toEqual(viaPure);
    }, 60_000);
  }
});
