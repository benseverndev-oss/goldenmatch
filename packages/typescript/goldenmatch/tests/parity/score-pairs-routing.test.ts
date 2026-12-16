/**
 * score-pairs-routing.test.ts -- the per-pair scorer callers reach the shared
 * score-core kernel (plan step 5h, 2026-12-16).
 *
 * `scoreField` (and through it `scorePair`, `scoreStrings`, `scorePairRecord`,
 * `explainPair`, negative evidence and the FS per-pair fallbacks) routes every
 * covered scorer to the registered score-wasm backend's `scorePairs`; `matchOne`
 * scores each covered field as ONE `scorePairs` batch (probe vs every candidate).
 *
 * Two kinds of check, both against a call-COUNTING wrapper around the real
 * inlined kernel, so a bypassed kernel fails them:
 *   1. routing: the kernel is called (once per pair, or once per field batch),
 *      and an uncovered scorer never reaches it;
 *   2. conformance: the kernel answer equals the pure-TS `scoreFieldTs`
 *      reference (4dp, the bar the matrix path holds in wasm-scorer.test.ts),
 *      and `matchOne` returns the same hits as the pure-TS loop.
 */
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import { scoreWasmBackend } from "../../src/core/scoreWasm.js";
import {
  setScorerBackend,
  getScorerBackend,
  WASM_COVERED_SCORERS,
  type ScorerBackend,
} from "../../src/core/wasm/backend.js";
import { scoreField, scoreFieldTs, scorePair } from "../../src/core/scorer.js";
import { matchOne } from "../../src/core/match-one.js";
import { scoreStrings, scorePairRecord } from "../../src/core/api.js";
import { explainPair } from "../../src/core/explain.js";
import { makeMatchkeyConfig, makeMatchkeyField } from "../../src/core/types.js";
import type { Row } from "../../src/core/types.js";

// Valid inputs for every covered scorer. The test fails when a scorer joins
// WASM_COVERED_SCORERS without a corpus entry here, so new coverage is checked.
const CORPUS: Readonly<Record<string, readonly (readonly [string, string])[]>> = {
  jaro_winkler: [["MARTHA", "MARHTA"], ["John Smith", "Jon Smyth"], ["café", "cafe"], ["sitting", "saturday"]],
  levenshtein: [["kitten", "sitting"], ["john.smith@example.com", "jon.smith@example.com"], ["abc", "abc"]],
  token_sort: [["John SMITH", "smith john"], ["new york", "york new city"], ["a b c", "c b x"]],
  exact: [["abc", "abc"], ["abc", "abd"]],
  date: [["1990-05-12", "1990-05-21"], ["1990-05-12", "2003-11-28"], ["12 May 1990", "12 May 1991"]],
  qgram: [["SKU123", "sku123"], ["abcdef", "abcxyz"], ["cat", "dog"]],
  soundex_match: [["Robert", "Rupert"], ["Robert", "Smith"]],
  initialism_match: [["International Business Machines Corp", "IBM"], ["General Electric Company", "GE"], ["Acme", "Umbrella"]],
  alias_match: [["Acme Inc", "Acme Incorporated"], ["Google", "Alphabet Inc."], ["Bob", "Robert"], ["Acme", "Umbrella"]],
  dice: [["ffff", "ffff"], ["ff00", "00ff"], ["deadbeef", "deadbe"]],
  jaccard: [["ffff", "ffff"], ["ff00", "00ff"], ["deadbeef", "deadbe"]],
  phash: [["ff00ff00ff00ff00", "ff00ff00ff00ff01"], ["0000000000000000", "ffffffffffffffff"]],
  ensemble: [["John SMITH", "smith john"], ["Robert", "Rupert"], ["MARTHA", "MARHTA"]],
  radial: [["0a1b2c3d", "2c3d0a1b"], ["0a1b2c3d", "ffffffff"]],
  audio_fp: [["deadbeefcafebabe", "deadbeefcafebabe"], ["12345678", "87654321"]],
  date_diff: [["1990-01-01", "1990-01-02"], ["1990-01-01", "1990-01-15"]],
  geo_haversine: [["40.0,-73.0", "40.004,-73.0"], ["40.0,-73.0", "41.0,-73.0"]],
  array_intersect: [["a|b|c", "b|c|d"], ["a|b", "c|d"]],
  numeric_diff: [["100", "105"], ["100", "900"]],
  cosine: [["1,0,0", "1,0,0"], ["1,2,3", "3,2,1"]],
  given_name_aliased_jw: [["William", "Bill"], ["William", "Walter"]],
  name_freq_weighted_jw: [["smith", "smyth"], ["johnson", "jonson"]],
};

interface Counts {
  pairs: number;
  pairsScored: number;
  matrix: number;
}

/** The real inlined kernel behind a call counter. */
function countingBackend(counts: Counts): ScorerBackend {
  return {
    scoreMatrix: (values, name) => {
      counts.matrix += 1;
      return scoreWasmBackend.scoreMatrix(values, name);
    },
    scorePairs: (left, right, name) => {
      counts.pairs += 1;
      counts.pairsScored += left.length;
      return scoreWasmBackend.scorePairs!(left, right, name);
    },
  };
}

let counts: Counts;
beforeEach(() => {
  counts = { pairs: 0, pairsScored: 0, matrix: 0 };
  setScorerBackend(countingBackend(counts));
});
afterEach(() => setScorerBackend(null));

describe("scoreField routes covered scorers to the kernel, one call per pair", () => {
  it("every covered scorer has a corpus entry", () => {
    const missing = [...WASM_COVERED_SCORERS].filter((s) => CORPUS[s] === undefined);
    expect(missing).toEqual([]);
  });

  for (const scorer of WASM_COVERED_SCORERS) {
    for (const [a, b] of CORPUS[scorer] ?? []) {
      it(`${scorer}("${a}","${b}") == scoreFieldTs, via the kernel`, () => {
        const before = counts.pairs;
        const got = scoreField(a, b, scorer);
        expect(counts.pairs).toBe(before + 1);
        const ref = scoreFieldTs(a, b, scorer);
        expect(ref).not.toBeNull();
        expect(got).toBeCloseTo(ref!, 4);
      });
    }
  }

  it("null on either side short-circuits before the kernel", () => {
    expect(scoreField(null, "x", "jaro_winkler")).toBeNull();
    expect(scoreField("x", null, "jaro_winkler")).toBeNull();
    expect(counts.pairs).toBe(0);
  });

  it("an uncovered (parameterized) scorer stays pure-TS", () => {
    const got = scoreField("a|b|c", "b|c", "array_intersect:overlap");
    expect(got).toBe(scoreFieldTs("a|b|c", "b|c", "array_intersect:overlap"));
    expect(counts.pairs).toBe(0);
  });

  it("a value carrying the batch separator scores as if it were stripped", () => {
    expect(scoreField("jo\x1ehn", "john", "levenshtein")).toBe(1);
  });

  it("without a backend scoreField is the pure-TS scorer (negative control)", () => {
    setScorerBackend(null);
    expect(scoreField("MARTHA", "MARHTA", "jaro_winkler")).toBe(
      scoreFieldTs("MARTHA", "MARHTA", "jaro_winkler"),
    );
    expect(counts.pairs).toBe(0);
  });
});

describe("public per-pair surfaces reach the kernel", () => {
  const fields = [
    makeMatchkeyField({ field: "name", scorer: "jaro_winkler", transforms: ["lowercase"], weight: 2 }),
    makeMatchkeyField({ field: "city", scorer: "token_sort", transforms: [], weight: 1 }),
  ];
  const a: Row = { name: "John Smith", city: "new york" };
  const b: Row = { name: "Jon Smyth", city: "york new" };

  it("scoreStrings", () => {
    expect(scoreStrings("MARTHA", "MARHTA")).toBeCloseTo(0.9611, 4);
    expect(counts.pairs).toBe(1);
  });

  it("scorePair / scorePairRecord: one call per non-null field", () => {
    const got = scorePairRecord(a, b, fields);
    expect(counts.pairs).toBe(2);
    setScorerBackend(null);
    expect(got).toBeCloseTo(scorePair(a, b, fields), 12);
  });

  it("explainPair", () => {
    const mk = makeMatchkeyConfig({ name: "mk", type: "weighted", threshold: 0.5, fields });
    explainPair(a, b, mk);
    expect(counts.pairs).toBeGreaterThanOrEqual(2);
  });
});

describe("matchOne batches each covered field into one kernel call", () => {
  const FIRST = ["john", "jon", "jane", "mary", "maria", "robert", "bob", "sarah", "sara"];
  const LAST = ["smith", "smyth", "johnson", "jonson", "brown", "braun", "garcia"];
  const CITY = ["new york", "york new", "los angeles", "chicago", "san jose"];
  const rows: Row[] = [];
  for (let i = 0; i < 60; i++) {
    const f = FIRST[(i * 7) % FIRST.length]!;
    const l = LAST[(i * 5) % LAST.length]!;
    rows.push({
      __row_id__: i,
      name: `${f} ${l}`,
      // Every 6th email missing: that row's weight drops the field.
      email: i % 6 === 0 ? null : `${f}.${l}${i % 10}@example.com`,
      city: CITY[(i * 3) % CITY.length]!,
      tags: i % 2 === 0 ? "a|b|c" : "b|c",
    });
  }
  const probe: Row = { name: "John Smith", email: "john.smith3@example.com", city: "new york", tags: "a|b" };
  const mk = makeMatchkeyConfig({
    name: "mk",
    type: "weighted",
    threshold: 0.3,
    fields: [
      makeMatchkeyField({ field: "name", scorer: "jaro_winkler", transforms: ["lowercase", "strip"], weight: 2 }),
      makeMatchkeyField({ field: "email", scorer: "levenshtein", transforms: ["lowercase"], weight: 1 }),
      makeMatchkeyField({ field: "city", scorer: "token_sort", transforms: [], weight: 1 }),
      // Uncovered (parameterized): scored pure-TS per pair inside the batch path.
      makeMatchkeyField({ field: "tags", scorer: "array_intersect:overlap", transforms: [], weight: 1 }),
    ],
  });

  it("one scorePairs call per covered field, every non-null candidate in it", () => {
    matchOne(probe, rows, mk);
    expect(counts.pairs).toBe(3);
    expect(counts.pairsScored).toBe(60 + 50 + 60);
    expect(counts.matrix).toBe(0);
  });

  it("returns the pure-TS hits (same rows, scores to 1e-12)", () => {
    const got = matchOne(probe, rows, mk);
    setScorerBackend(null);
    const want = matchOne(probe, rows, mk);
    expect(got.length).toBeGreaterThan(5);
    const byId = (h: readonly { rowId: number; score: number }[]) =>
      [...h].sort((x, y) => x.rowId - y.rowId);
    const g = byId(got);
    const w = byId(want);
    expect(g.map((h) => h.rowId)).toEqual(w.map((h) => h.rowId));
    for (let k = 0; k < g.length; k++) expect(g[k]!.score).toBeCloseTo(w[k]!.score, 12);
  });

  it("a backend without scorePairs (stub / older artifact) keeps the pure-TS loop", () => {
    const stub: ScorerBackend = { scoreMatrix: (v) => new Float64Array(v.length * v.length) };
    setScorerBackend(stub);
    const got = matchOne(probe, rows, mk);
    setScorerBackend(null);
    expect(got).toEqual(matchOne(probe, rows, mk));
  });

  it("the batteries entry registers a backend with scorePairs", async () => {
    setScorerBackend(null);
    await import("../../src/index.js");
    expect(typeof getScorerBackend()?.scorePairs).toBe("function");
  });
});
