/**
 * WASM-vs-pure-TS parity for infermap `detect`. The WASM backend wraps
 * infermap-core::detect_domain (== Python == the Rust FFI); scoreDomains is the
 * pure-TS reimplementation. This gate asserts they agree byte-for-byte over a
 * synthetic domain corpus (the Wave-1 kernel-parity cases, non-empty columns).
 *
 * Skipped when the built artifact is absent (default checkout / no toolchain);
 * the CI `infermap_wasm` lane builds it first and runs this un-skipped. Any
 * DISAGREEMENT is a real TS-vs-Rust `detect` drift finding (hintMatches token
 * logic, tie order) — WASM is the reference; surface it, don't skip it.
 */
import { describe, it, expect, afterAll } from "vitest";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { scoreDomains } from "../../src/core/detect.js";
import {
  enableInfermapWasm,
  disableInfermapWasm,
} from "../../src/core/wasm/index.js";
import {
  getInfermapBackend,
  setInfermapBackend,
  type InfermapBackend,
} from "../../src/core/wasm/backend.js";
import {
  linearSumAssignment,
  optimalAssign,
} from "../../src/core/assignment/hungarian.js";
import { linearSumAssignmentPure } from "../../src/core/assignment/hungarian-pure.js";
import { map } from "../../src/core/map.js";
import { jaroWinklerSimilarity } from "../../src/core/util/string-distance.js";
import { scorePair } from "../../src/core/scorers/initialism.js";
import { _profileScorePure } from "../../src/core/scorers/profile.js";
import { _matchTypesPure } from "../../src/core/scorers/pattern-type.js";

const artifact = fileURLToPath(
  new URL("../../src/core/wasm/artifacts/infermap_wasm_bg.wasm", import.meta.url),
);
const d = existsSync(artifact) ? describe : describe.skip;

// (columns, domains [name,hints[]][], minScore) — non-empty columns only.
// Mirrors infermap Python test_native_parity._CASES (minus the empty-columns case).
type Case = [string[], Array<[string, string[]]>, number];
const CASES: Case[] = [
  [["provider_npi", "first_name"], [["health", ["provider npi"]], ["fin", ["iban"]]], 0.3], // confident
  [["a", "b"], [["x", ["a"]], ["y", ["b"]]], 0.3], // 2-way tie
  [["a", "b"], [["x", ["a"]], ["y", ["b"]], ["z", ["a"]]], 0.3], // 3-way tie (host order)
  [["a", "b", "c", "d"], [["h", ["a"]]], 0.3], // below_min_score (0.25)
  [["a"], [["h", []]], 0.3], // no_data (all hint-less)
  [["patient_id", "provider_npi", "dob"], [["health", ["patient id", "npi"]], ["fin", ["iban"]]], 0.3],
  [["a"], [["h", ["a b c"]]], 0.3], // hint longer than column
  [["ORDER_ID", "Sku"], [["ecom", ["order id", "sku"]]], 0.3], // ASCII case-insensitivity
];

d("infermap detect WASM-vs-pure parity", () => {
  afterAll(() => disableInfermapWasm());

  it("enableInfermapWasm() succeeds in this lane (artifact present)", async () => {
    disableInfermapWasm();
    const ok = await enableInfermapWasm({ require: true });
    expect(ok).toBe(true);
    disableInfermapWasm();
  });

  for (let i = 0; i < CASES.length; i++) {
    const [columns, domains, minScore] = CASES[i]!;
    it(`case ${i}: kernel == scoreDomains`, async () => {
      const pure = scoreDomains(columns, domains, minScore);
      const ok = await enableInfermapWasm({ require: true });
      expect(ok).toBe(true);
      const backend = getInfermapBackend()!;
      const wasm = backend.detectDomain(columns, domains, minScore);
      disableInfermapWasm();
      expect(wasm).toEqual(pure); // deep-equal DetectionResult; drift => fail
    });
  }
});

// ---------------------------------------------------------------------------
// Wave B: name-scorer parity (drift audit — 2 JW impls, 2 tokenizers)
// ---------------------------------------------------------------------------

const normalize = (s: string): string =>
  s.trim().toLowerCase().replace(/[_\- ]/g, "");
const pureExact = (a: string, b: string): number =>
  a.trim().toLowerCase() === b.trim().toLowerCase() ? 1.0 : 0.0;

// ASCII pairs — mirrors the Python Wave 2 _NAME_PAIRS. The toLowerCase / chars()
// Unicode edges stay out of the must-pass corpus (Wave 1/2 documented boundary).
const NAME_PAIRS: Array<[string, string]> = [
  ["City", "city"],
  ["provider_npi", "ProviderNPI"],
  ["first_name", "firstName"],
  ["assay_id", "ASSI"],
  ["confidence_score", "CONSC"],
  ["variant_id", "VARI"],
  ["order_id", "orderid"],
  ["abc", "xyz"],
  ["HTTPSConnection", "https_connection"],
  ["a", "a"],
  ["dob", "date_of_birth"],
  ["providerIDs", "provider_i_ds"],
  ["URLs", "ur_ls"],
  ["macOS", "mac_os"],
  ["iOS", "i_os"],
];

d("infermap name-scorer WASM-vs-pure parity", () => {
  afterAll(() => disableInfermapWasm());

  for (const [a, b] of NAME_PAIRS) {
    it(`exact '${a}'/'${b}' kernel == pure`, async () => {
      await enableInfermapWasm({ require: true });
      const be = getInfermapBackend()!;
      expect(be.exactScore(a, b)).toBe(pureExact(a, b));
      disableInfermapWasm();
    });
    it(`fuzzy '${a}'/'${b}' kernel == pure`, async () => {
      await enableInfermapWasm({ require: true });
      const be = getInfermapBackend()!;
      expect(be.fuzzyNameScore(a, b)).toBe(
        jaroWinklerSimilarity(normalize(a), normalize(b)),
      );
      disableInfermapWasm();
    });
    it(`initialism '${a}'/'${b}' kernel == pure`, async () => {
      await enableInfermapWasm({ require: true });
      const be = getInfermapBackend()!;
      expect(be.initialismScore(a, b)).toBe(scorePair(a, b));
      disableInfermapWasm();
    });
  }
});

// ---------------------------------------------------------------------------
// Wave C: profile scorer parity (float math)
// ---------------------------------------------------------------------------

// 10-tuple: (srcDtype, tgtDtype, srcNull, tgtNull, srcUniq, tgtUniq,
//            srcValCount, tgtValCount, srcAvgLen, tgtAvgLen). All nonzero
// valueCount (the scorer guards abstain before the kernel; the oracle doesn't).
type ProfileCase = [string, string, number, number, number, number, number, number, number, number];
const PROFILE_CASES: ProfileCase[] = [
  ["string", "string", 0.1, 0.1, 0.5, 0.5, 100, 100, 8, 8],
  ["string", "int", 0.1, 0.1, 0.5, 0.5, 100, 100, 8, 8],
  ["string", "string", 0.0, 0.0, 0.0, 0.0, 1, 1, 0, 0],
  ["string", "string", 0.0, 0.0, 0.5, 0.5, 100, 100, 0, 8],
  ["string", "string", 0.0, 0.0, 0.01, 0.02, 10, 10, 4, 4],
  ["string", "string", 0.0, 1.0, 0.5, 0.5, 100, 100, 8, 8],
  ["string", "string", 0.1, 0.1, 1.0, 0.0, 100, 100, 8, 8],
  ["string", "string", 0.1, 0.1, 0.5, 0.5, 100, 100, 3, 30],
  ["string", "int", 0.13, 0.87, 0.42, 0.58, 250, 90, 12.5, 7.25],
];

d("infermap profile-scorer WASM-vs-pure parity", () => {
  afterAll(() => disableInfermapWasm());
  for (let i = 0; i < PROFILE_CASES.length; i++) {
    const args = PROFILE_CASES[i]!;
    it(`profile case ${i}: kernel == pure`, async () => {
      await enableInfermapWasm({ require: true });
      const be = getInfermapBackend()!;
      expect(be.profileScore(...args)).toBe(_profileScorePure(...args));
      disableInfermapWasm();
    });
  }
});

// ---------------------------------------------------------------------------
// Wave C: pattern_type scorer parity (JS RegExp vs Rust regex — the drift audit)
// ---------------------------------------------------------------------------

// ASCII-digit corpus (mirrors the Python Wave 4 corpus). The only non-ASCII
// codepoints are the £/€ currency symbols, matched as literal char-class members.
const PATTERN_SAMPLES: string[] = [
  "user@example.com", "a@b.co", "no-at-sign.com", "user@nodot",
  "550e8400-e29b-41d4-a716-446655440000", "550e8400-e29b-41d4-a716-44665544000",
  "2026-07-06", "2026-13-99", "2026-7-6",
  "192.168.0.1", "999.999.999.999", "1.2.3", "1.2.3.4.5",
  "http://example.com", "https://example.com/path?q=1", "ftp://example.com",
  "+12345678", "123-456-7890", "12345", "1234567890123456",
  "12345-6789", "1234", "123456",
  "$5", "$ 5", "$1,000.00", "£12.50", "€1,000.00", "5.00",
  "hello world",
];

d("infermap pattern-type-scorer WASM-vs-pure parity", () => {
  afterAll(() => disableInfermapWasm());
  for (const s of PATTERN_SAMPLES) {
    it(`pattern_type ${JSON.stringify(s)}: kernel == pure`, async () => {
      await enableInfermapWasm({ require: true });
      const be = getInfermapBackend()!;
      expect(be.patternMatchTypes([s])[0]).toBe(_matchTypesPure(s));
      disableInfermapWasm();
    });
  }
});

// ---------------------------------------------------------------------------
// Plan step 5f: Hungarian assignment routes to infermap-core::linear_sum_assignment
// ---------------------------------------------------------------------------

// The SAME oracle the Python pure port and the Rust kernel are pinned to
// (packages/python/infermap/tests/test_assignment.py + test_native_parity.py).
const ASSIGN_CASES: Array<{ cost: number[][]; pairs: number[][] }> = JSON.parse(
  readFileSync(
    fileURLToPath(
      new URL("../../../../python/infermap/tests/fixtures/assignment_parity.json", import.meta.url),
    ),
    "utf-8",
  ),
);

// Seeded mulberry32: deterministic tie-heavy matrices (costs drawn from a
// handful of levels, so most matrices have several equally-optimal answers and
// the tie-break is what's under test).
function rng(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function tieMatrix(r: () => number, rows: number, cols: number, levels: number, holes: boolean): number[][] {
  return Array.from({ length: rows }, () =>
    Array.from({ length: cols }, () => {
      if (holes && r() < 0.05) return r() < 0.5 ? Number.NaN : Number.POSITIVE_INFINITY;
      return Math.floor(r() * levels) / levels;
    }),
  );
}

const pairsOf = (ps: Array<{ row: number; col: number }>) => ps.map((p) => [p.row, p.col]);

/** Wrap the real wasm backend so every linearSumAssignment crossing is counted:
 *  a routed path that silently fell back to pure TS would leave this at 0. */
function countingBackend(real: InfermapBackend): { be: InfermapBackend; calls: () => number } {
  let n = 0;
  const be: InfermapBackend = {
    ...real,
    linearSumAssignment(cost, rows, cols) {
      n++;
      return real.linearSumAssignment(cost, rows, cols);
    },
  };
  return { be, calls: () => n };
}

d("infermap Hungarian WASM-vs-pure parity (kernel is reached)", () => {
  afterAll(() => disableInfermapWasm());

  it("every oracle case: routed linearSumAssignment == oracle, via the kernel", async () => {
    expect(ASSIGN_CASES.length).toBeGreaterThan(0);
    await enableInfermapWasm({ require: true });
    const { be, calls } = countingBackend(getInfermapBackend()!);
    setInfermapBackend(be);
    for (const c of ASSIGN_CASES) {
      expect(pairsOf(linearSumAssignment(c.cost))).toEqual(c.pairs);
      expect(pairsOf(linearSumAssignmentPure(c.cost))).toEqual(c.pairs);
    }
    // Every non-empty case crossed into the kernel exactly once.
    const nonEmpty = ASSIGN_CASES.filter((c) => c.cost.length > 0 && c.cost[0]!.length > 0);
    expect(calls()).toBe(nonEmpty.length);
    disableInfermapWasm();
  });

  it("tie-heavy random matrices: kernel picks the same assignment as pure TS", async () => {
    await enableInfermapWasm({ require: true });
    const { be, calls } = countingBackend(getInfermapBackend()!);
    setInfermapBackend(be);
    const r = rng(0x5f);
    let n = 0;
    for (let trial = 0; trial < 300; trial++) {
      const rows = 1 + Math.floor(r() * 24);
      const cols = 1 + Math.floor(r() * 24);
      const levels = 2 + Math.floor(r() * 4); // 2..5 distinct costs -> many ties
      const m = tieMatrix(r, rows, cols, levels, trial % 3 === 0);
      const got = linearSumAssignment(m);
      const want = linearSumAssignmentPure(m);
      expect(got).toEqual(want); // pairs AND the cost each pair carries
      n++;
    }
    expect(calls()).toBe(n);
    disableInfermapWasm();
  });

  it("ragged rows pack as forbidden cells, like the pure port", async () => {
    await enableInfermapWasm({ require: true });
    const m = [[0.1, 0.5, 0.2], [0.3], [0.2, 0.2, 0.2]];
    expect(linearSumAssignment(m)).toEqual(linearSumAssignmentPure(m));
    disableInfermapWasm();
  });

  it("optimalAssign and map() reach the kernel when the backend is enabled", async () => {
    await enableInfermapWasm({ require: true });
    const { be, calls } = countingBackend(getInfermapBackend()!);
    setInfermapBackend(be);
    const scores = [
      [0.9, 0.9, 0.1],
      [0.9, 0.9, 0.1],
      [0.1, 0.1, 0.8],
    ];
    const routed = optimalAssign(scores, 0.2);
    expect(calls()).toBe(1);
    const res = map(
      { records: [{ email: "a@b.co", first_name: "Ann", zip: "12345" }] },
      { records: [{ email_address: "c@d.co", fname: "Bo", postal_code: "54321" }] },
    );
    expect(calls()).toBe(2);
    setInfermapBackend(null);
    expect(optimalAssign(scores, 0.2)).toEqual(routed);
    const pure = map(
      { records: [{ email: "a@b.co", first_name: "Ann", zip: "12345" }] },
      { records: [{ email_address: "c@d.co", fname: "Bo", postal_code: "54321" }] },
    );
    expect(calls()).toBe(2); // backend off: no crossing
    expect(pure.mappings.map((m) => [m.source, m.target])).toEqual(
      res.mappings.map((m) => [m.source, m.target]),
    );
    disableInfermapWasm();
  });
});
