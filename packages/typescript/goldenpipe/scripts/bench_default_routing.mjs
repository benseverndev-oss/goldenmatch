#!/usr/bin/env node
/**
 * bench_default_routing.mjs — cost of the batteries default (goldenpipe-core via
 * the embedded wasm) against the pure-TS default it replaced, on the BUILT
 * package (`pnpm build` first). Every sample is a FRESH node process, so cold
 * import and the first call's lazy wasm compile are measured, not hidden by a
 * warm module cache.
 *
 *   node scripts/bench_default_routing.mjs [runs=9]
 *
 * Arms:
 *   before  dist/core/index.js  the pure-TS path (the old `goldenpipe` entry was
 *                               exactly `export * from "./core/index.js"`)
 *   after   dist/index.js       the batteries entry, kernel registered at import
 *
 * Per arm and process: cold import ms, then runDf at 500 and 2000 rows (first
 * call, which includes the wasm compile in `after`, and the median of 5 warm
 * calls), plus a hash of each result minus wall-clock fields. Prints medians
 * across processes and fails if the two arms' outputs differ.
 */
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../dist");
const RUNS = Number(process.argv[2] ?? 9);

const child = (entry) => `
const { createHash } = await import("node:crypto");
const CLOCK = new Set(["timing", "createdAt", "created_at", "elapsed", "elapsedMs", "durationMs"]);
const hash = (r) => createHash("sha256").update(JSON.stringify(r, (k, v) => (CLOCK.has(k) ? undefined : v))).digest("hex").slice(0, 16);
function rows(n) {
  const first = ["John", "Jon", "Jane", "Ana", "Jose", "Robert", "Bob", "Maria"];
  const last = ["Smith", "Doe", "Jones", "Garcia", "Lee", "Brown"];
  const city = ["Boston", "Austin", "Denver", "Salem"];
  const out = [];
  for (let i = 0; i < n; i++) {
    const b = Math.floor(i / 2), f = first[b % 8], l = last[(b * 7) % 6];
    out.push({
      first_name: i % 2 ? f.toUpperCase() : f, last_name: l,
      email: f.toLowerCase() + "." + l.toLowerCase() + b + "@Example.com" + (i % 3 === 0 ? " " : ""),
      phone: (i % 2 ? "(555) " : "555-") + String(1000 + b).padStart(4, "0"),
      city: city[b % 4],
    });
  }
  return out;
}
const t0 = performance.now();
const m = await import(${JSON.stringify(entry)});
const importMs = performance.now() - t0;
const out = { importMs, enabled: m.isWasmEnabled() };
for (const n of [500, 2000]) {
  const data = rows(n);
  let t = performance.now();
  const r = await m.runDf(data);
  out["first" + n] = performance.now() - t;
  const warm = [];
  for (let i = 0; i < 5; i++) { t = performance.now(); await m.runDf(data); warm.push(performance.now() - t); }
  warm.sort((a, b) => a - b);
  out["warm" + n] = warm[2];
  out["hash" + n] = hash(r);
  out["status" + n] = r.status;
}
process.stdout.write(JSON.stringify(out));
`;

const median = (xs) => [...xs].sort((a, b) => a - b)[Math.floor(xs.length / 2)];
const arms = { before: `${dist}/core/index.js`, after: `${dist}/index.js` };
const res = { before: [], after: [] };
for (let i = 0; i < RUNS; i++) {
  for (const [arm, entry] of Object.entries(arms)) {
    const r = spawnSync(process.execPath, ["--input-type=module", "-e", child(entry)], { encoding: "utf8" });
    if (r.status !== 0) throw new Error(`${arm}: ${r.stderr}`);
    res[arm].push(JSON.parse(r.stdout));
  }
}
const keys = ["importMs", "first500", "warm500", "first2000", "warm2000"];
console.log(`node ${process.version}, ${RUNS} fresh processes per arm, medians in ms`);
console.log(["arm", "kernel", ...keys].join("\t"));
for (const arm of Object.keys(arms)) {
  const xs = res[arm];
  console.log([arm, xs[0].enabled, ...keys.map((k) => median(xs.map((x) => x[k])).toFixed(1))].join("\t"));
}
let same = true;
for (const n of [500, 2000]) {
  const hs = new Set([...res.before, ...res.after].map((x) => x["hash" + n]));
  const st = new Set([...res.before, ...res.after].map((x) => x["status" + n]));
  console.log(`runDf ${n} rows: ${hs.size === 1 ? "identical output" : "OUTPUT DIFFERS"} (${[...hs].join(",")}), status ${[...st].join(",")}`);
  if (hs.size !== 1) same = false;
}
if (res.before[0].enabled !== false || res.after[0].enabled !== true) throw new Error("arms are not what they claim");
process.exit(same ? 0 : 1);
