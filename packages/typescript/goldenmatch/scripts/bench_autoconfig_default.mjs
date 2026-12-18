#!/usr/bin/env node
/**
 * bench_autoconfig_default.mjs — wall time of the DEFAULT entry's zero-config
 * path on a built dist: `autoConfigureRows` and `dedupe()` (which runs the
 * auto-config controller), on the auto-config conformance fixture datasets and
 * a synthetic 10k-row person table. Each run is a fresh node process (import
 * excluded) timing the first call (one-time wasm compile included) and a second,
 * warm call; medians of --runs.
 *
 *   node scripts/bench_autoconfig_default.mjs [--dist <dir>] [--runs 5]
 *
 * M2 / AC-1 used it to compare the batteries entry before and after
 * autoconfig-wasm became a default kernel (`--dist` at a saved older build).
 */
import { execFileSync } from "node:child_process";
import { readdirSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const opt = (name, dflt) => {
  const i = args.indexOf(name);
  return i >= 0 ? args[i + 1] : dflt;
};
const dist = resolve(opt("--dist", join(here, "..", "dist")));
const runs = Number(opt("--runs", "5"));
const fixtures = join(here, "..", "tests/parity/fixtures/autoconfig-conformance");

const worker = `
const [dist, which, file] = process.argv.slice(1);
const gm = await import(dist + "/index.js");
const fs = await import("node:fs");
let rows;
if (file === "person_10k") {
  // Deterministic synthetic person table with ~30% duplicates (typos / blanks).
  let a = 12345;
  const r = () => ((a = (a * 1103515245 + 12345) >>> 0) / 4294967296);
  const F = ["james","mary","john","patricia","robert","jennifer","michael","linda","william","elizabeth","david","susan"];
  const L = ["smith","johnson","williams","brown","jones","garcia","miller","davis","rodriguez","martinez","lopez","wilson"];
  const base = [];
  for (let i = 0; i < 7000; i++) {
    base.push({
      first_name: F[Math.floor(r() * F.length)] + (i % 97),
      last_name: L[Math.floor(r() * L.length)] + (i % 89),
      email: "user" + i + "@example.com",
      phone: "555" + String(1000000 + i).slice(1),
      zip: String(10000 + Math.floor(r() * 900)),
      city: ["springfield","shelbyville","ogdenville","capital city"][Math.floor(r() * 4)],
    });
  }
  rows = [...base];
  for (let i = 0; i < 3000; i++) {
    const s = { ...base[Math.floor(r() * base.length)] };
    if (r() < 0.5) s.first_name = s.first_name.slice(0, -1);
    if (r() < 0.3) s.email = null;
    rows.push(s);
  }
} else {
  const ds = JSON.parse(fs.readFileSync(file, "utf8"));
  const cols = Object.keys(ds.columns);
  rows = Array.from({ length: ds.n_rows }, (_, i) => Object.fromEntries(cols.map((c) => [c, ds.columns[c][i]])));
}
const run = async () => {
  const t0 = performance.now();
  let out = null;
  try {
    if (which === "autoconfig") gm.autoConfigureRows(rows);
    else out = (await gm.dedupe(rows)).stats;
  } catch {}
  return [performance.now() - t0, out];
};
const [first, stats] = await run();
const [warm] = await run();
console.log(JSON.stringify([first, warm, stats ? stats.totalClusters : null]));
`;

const median = (xs) => [...xs].sort((a, b) => a - b)[Math.floor(xs.length / 2)];
const sets = [
  ...readdirSync(fixtures).filter((f) => f.endsWith(".json")).sort().map((f) => [f.replace(".json", ""), join(fixtures, f)]),
  ["person_10k", "person_10k"],
];
console.log(`dist: ${dist}`);
for (const which of ["autoconfig", "dedupe"]) {
  for (const [name, file] of sets) {
    const first = [];
    const warm = [];
    let clusters = null;
    for (let i = 0; i < runs; i++) {
      const out = execFileSync(process.execPath, ["--input-type=module", "-e", worker, dist, which, file], {
        encoding: "utf8",
        maxBuffer: 1 << 26,
        stdio: ["ignore", "pipe", "ignore"],
      });
      const [f, w, c] = JSON.parse(out.trim().split("\n").pop());
      first.push(f);
      warm.push(w);
      clusters = c;
    }
    console.log(
      `${which}\t${name}\tfirst ${median(first).toFixed(1)} ms\twarm ${median(warm).toFixed(1)} ms` +
        (clusters === null ? "" : `\tclusters ${clusters}`),
    );
  }
}
