#!/usr/bin/env node
/**
 * bench_default_routing.mjs: cost of the batteries default (infermap-core via
 * the embedded wasm) against the pure-TS default it replaced, on the BUILT
 * package (`pnpm build` first). Every sample is a FRESH node process, so cold
 * import and the first call's lazy wasm compile are measured, not hidden by a
 * warm module cache.
 *
 *   node scripts/bench_default_routing.mjs [runs=7]
 *
 * Arms:
 *   before  dist/core/index.js  the pure-TS path (the old `infermap` entry was
 *                               exactly `export * from "./core/index.js"`)
 *   after   dist/index.js       the batteries entry, kernel registered at import
 *
 * Per arm and process: cold import ms, then a zero-config map() at two sizes
 * (first call, which includes the wasm compile in `after`, and the median of 5
 * warm calls), plus a hash of each result minus wall clock and the raw fuzzy
 * score (the one documented last-ulp difference, pinned in
 * tests/parity/embedded-default.test.ts). Prints medians across processes and
 * fails if the two arms' outputs differ.
 */
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../dist");
const RUNS = Number(process.argv[2] ?? 7);
const SIZES = [
  [20, 200],
  [60, 1000],
];

// Same generator as tests/parity/embedded-default.test.ts `schemas` (keep in sync).
const child = (entry) => `
const { createHash } = await import("node:crypto");
const BASES = ["first_name","last_name","email","phone","zip","city","state","dob","order_id","sku","amount","created_at","customer_id","address","country","ip","url","uuid","company","title"];
function value(b, r) {
  switch (b) {
    case "email": return "u" + r + "@ex.com";
    case "phone": return "555-" + String(1000 + r).slice(-4) + "-1234";
    case "zip": return String(10000 + r);
    case "amount": return "$" + r + ".00";
    case "dob": case "created_at": return "2026-01-0" + (1 + (r % 9));
    case "ip": return "10.0.0." + (r % 255);
    case "url": return "https://x.com/" + r;
    default: return b + (r % 17);
  }
}
function schemas(cols, rows) {
  const make = (target) => {
    const records = [];
    for (let r = 0; r < rows; r++) {
      const o = {};
      for (let c = 0; c < cols; c++) {
        const b = BASES[c % BASES.length], k = Math.floor(c / BASES.length);
        const name = target ? (c % 3 === 0 ? b.toUpperCase() : c % 3 === 1 ? b.replace("_", "") : "tgt_" + b) : (k === 0 ? b : b + "_" + k);
        o[k > 0 && target ? name + k : name] = value(b, r);
      }
      records.push(o);
    }
    return { records };
  };
  return { src: make(false), tgt: make(true) };
}
const hash = (r) => createHash("sha256").update(JSON.stringify(r, (k, v) =>
  k === "elapsed_seconds" ? undefined : k === "FuzzyNameScorer" ? { ...v, score: undefined } : v)).digest("hex").slice(0, 16);
const t0 = performance.now();
const m = await import(${JSON.stringify(entry)});
const importMs = performance.now() - t0;
const out = { importMs, kernel: !!globalThis[Symbol.for("goldenmatch-wasm-runtime:infermap.mapping.v2")] };
for (const [cols, rows] of ${JSON.stringify(SIZES)}) {
  const { src, tgt } = schemas(cols, rows);
  const key = cols + "x" + rows;
  let t = performance.now();
  const r = m.map(src, tgt);
  out["first" + key] = performance.now() - t;
  const warm = [];
  for (let i = 0; i < 5; i++) { t = performance.now(); m.map(src, tgt); warm.push(performance.now() - t); }
  warm.sort((a, b) => a - b);
  out["warm" + key] = warm[2];
  out["hash" + key] = hash(r);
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
const keys = ["importMs", ...SIZES.flatMap(([c, r]) => [`first${c}x${r}`, `warm${c}x${r}`])];
console.log(`node ${process.version}, ${RUNS} fresh processes per arm, medians in ms`);
console.log(["arm", "kernel", ...keys].join("\t"));
for (const arm of Object.keys(arms)) {
  const xs = res[arm];
  console.log([arm, xs[0].kernel, ...keys.map((k) => median(xs.map((x) => x[k])).toFixed(1))].join("\t"));
}
let same = true;
for (const [c, r] of SIZES) {
  const hs = new Set([...res.before, ...res.after].map((x) => x[`hash${c}x${r}`]));
  console.log(`map ${c} cols x ${r} rows: ${hs.size === 1 ? "identical output" : "OUTPUT DIFFERS"} (${[...hs].join(",")})`);
  if (hs.size !== 1) same = false;
}
if (res.before[0].kernel !== false || res.after[0].kernel !== true) throw new Error("arms are not what they claim");
process.exit(same ? 0 : 1);
