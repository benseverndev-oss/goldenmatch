#!/usr/bin/env node
/**
 * bench_default_routing.mjs — cost of the batteries default (goldencheck-core via
 * the embedded wasm) against the pure-TS default it replaced, on the BUILT
 * package (`pnpm build` first). Every sample is a FRESH node process, so cold
 * import and the first call's lazy wasm compile are measured, not hidden by a
 * warm module cache.
 *
 *   node scripts/bench_default_routing.mjs [runs=7] [sizes=2000,20000]
 *
 * Arms:
 *   before  dist/core/index.js  the pure-TS path (the old `goldencheck` entry was
 *                               exactly `export * from "./core/index.js"`)
 *   after   dist/index.js       the batteries entry, kernel registered at import
 *
 * Per arm and process: cold import ms, then a zero-config scanData per size
 * (first call, which includes the wasm compile in `after`, and the median of 3
 * warm calls), plus a hash of each result. Prints medians across processes and
 * fails if the two arms' outputs differ.
 */
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../dist");
const RUNS = Number(process.argv[2] ?? 7);
const SIZES = (process.argv[3] ?? "2000,20000").split(",").map(Number);
const SLOT = "goldenmatch-wasm-runtime:goldencheck.profiling.v2";

const child = (entry) => `
const { createHash } = await import("node:crypto");
const hash = (r) => createHash("sha256").update(JSON.stringify(r)).digest("hex").slice(0, 16);
// Mixed zero-config table: ids with gaps, dates, an age/dob pair, correlated
// numerics, a categorical FD (region -> tier), near-duplicate strings, emails.
function rows(n) {
  let seed = 42;
  const rnd = () => ((seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff);
  const DAY = 86400000, NOW = Date.UTC(2026, 11, 1);
  const iso = (ms) => new Date(ms).toISOString().slice(0, 10);
  const cities = ["Boston", "boston", "Bostn", "Austin", "Austn", "Denver", "Salem", "Dallas"];
  const regions = ["north", "south", "east", "west"];
  const tierOf = { north: "gold", south: "silver", east: "bronze", west: "gold" };
  const out = [];
  for (let i = 0; i < n; i++) {
    const age = 18 + Math.floor(rnd() * 70), a = rnd() * 100, region = regions[Math.floor(rnd() * 4)];
    out.push({
      id: String(i + 1 + (i > n / 2 ? 7 : 0)),
      updated_at: iso(NOW - Math.floor(rnd() * 900) * DAY),
      age: String(rnd() < 0.02 ? age + 9 : age),
      dob: iso(NOW - Math.round(age * 365.25 + rnd() * 300) * DAY),
      a: a.toFixed(3), b: (a * 2 + rnd() * 30).toFixed(3), amount: (Math.exp(rnd() * 8)).toFixed(2),
      region, tier: rnd() < 0.97 ? tierOf[region] : "silver",
      city: cities[Math.floor(rnd() * cities.length)],
      email: rnd() < 0.03 ? "not-an-email" : "user" + (i % 5000) + "@example.com",
      status: rnd() < 0.05 ? null : (rnd() < 0.5 ? "open" : "closed"),
    });
  }
  return out;
}
const t0 = performance.now();
const m = await import(${JSON.stringify(entry)});
const importMs = performance.now() - t0;
const out = { importMs, kernel: globalThis[Symbol.for(${JSON.stringify(SLOT)})] != null };
for (const n of ${JSON.stringify(SIZES)}) {
  const data = new m.TabularData(rows(n));
  let t = performance.now();
  const r = m.scanData(data);
  out["first" + n] = performance.now() - t;
  const warm = [];
  for (let i = 0; i < 3; i++) { t = performance.now(); m.scanData(data); warm.push(performance.now() - t); }
  warm.sort((a, b) => a - b);
  out["warm" + n] = warm[1];
  out["hash" + n] = hash(r);
  out["findings" + n] = r.findings.length;
}
process.stdout.write(JSON.stringify(out));
`;

const median = (xs) => [...xs].sort((a, b) => a - b)[Math.floor(xs.length / 2)];
const arms = { before: `${dist}/core/index.js`, after: `${dist}/index.js` };
const res = { before: [], after: [] };
for (let i = 0; i < RUNS; i++) {
  for (const [arm, entry] of Object.entries(arms)) {
    const r = spawnSync(process.execPath, ["--input-type=module", "-e", child(entry)], {
      encoding: "utf8",
      maxBuffer: 1 << 24,
    });
    if (r.status !== 0) throw new Error(`${arm}: ${r.stderr}`);
    res[arm].push(JSON.parse(r.stdout));
  }
}
const keys = ["importMs", ...SIZES.flatMap((n) => [`first${n}`, `warm${n}`])];
console.log(`node ${process.version}, ${RUNS} fresh processes per arm, medians in ms`);
console.log(["arm", "kernel", ...keys].join("\t"));
for (const arm of Object.keys(arms)) {
  const xs = res[arm];
  console.log([arm, xs[0].kernel, ...keys.map((k) => median(xs.map((x) => x[k])).toFixed(1))].join("\t"));
}
let same = true;
for (const n of SIZES) {
  const hs = new Set([...res.before, ...res.after].map((x) => x["hash" + n]));
  const f = res.before[0]["findings" + n];
  console.log(`scanData ${n} rows: ${hs.size === 1 ? "identical output" : "OUTPUT DIFFERS"} (${[...hs].join(",")}), ${f} findings`);
  if (hs.size !== 1) same = false;
}
if (res.before[0].kernel !== false || res.after[0].kernel !== true) throw new Error("arms are not what they claim");
process.exit(same ? 0 : 1);
