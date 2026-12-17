#!/usr/bin/env node
/**
 * bench_survivorship_golden.mjs — whole-path cost of deciding golden fields in
 * survivorship-core (wasm) against the pure-TS strategies.
 *
 * Two workloads, each timed in FRESH processes (one sample per process, after a
 * warm-up pass), interleaved across arms, reported as medians:
 *
 *   golden  buildGoldenRecord over 20k clusters (2-6 members) x 4 field rules
 *           (most_complete, majority_vote, first_non_null, quality-weighted
 *           majority_vote). The microbench behind #3452's "+36%".
 *   dedupe  the public dedupe() on N synthetic person rows (default 2k and 10k).
 *
 * Arms (repeatable `--arm label=distDir:mode`, mode `ts` or `wasm`): `ts` runs
 * the pure-TS strategies, `wasm` registers survivorship-core. Pointing two arms
 * at two builds of dist/ compares wasm before and after a kernel change.
 * Default: this package's dist/, ts vs wasm.
 *
 *   pnpm --filter goldenmatch build
 *   node scripts/bench_survivorship_golden.mjs [--runs 11] [--rows 2000,10000]
 *        [--arm before=/path/dist:wasm --arm after=dist:wasm --arm ts=dist:ts]
 */
import { execFileSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";
import { dirname, resolve } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const argv = process.argv.slice(2);
const opt = (name, dflt) => {
  const i = argv.indexOf(`--${name}`);
  return i < 0 ? dflt : argv[i + 1];
};

function rng(seed) {
  let s = seed >>> 0;
  return () => ((s = (Math.imul(s, 1103515245) + 12345) >>> 0) / 2 ** 32);
}
const FIRST = ["Ann", "Bob", "Carla", "Dmitri", "Eve", "Fatima", "Gus", "Hiro", "Ines", "Jon"];
const LAST = ["Smith", "Nguyen", "Garcia", "Okafor", "Kowalski", "Lee", "Brown", "Rossi"];
const CITY = ["Springfield", "Shelbyville", "Ogdenville", "North Haverbrook", "Capital City"];
const pick = (r, xs) => xs[Math.floor(r() * xs.length)];

/** One cluster's rows: variants of one person, with gaps and typos. */
function clusterRows(r, base, size) {
  const name = `${pick(r, FIRST)} ${pick(r, LAST)}`;
  const rows = [];
  for (let m = 0; m < size; m++) {
    const gap = () => r() < 0.15;
    rows.push({
      __row_id__: base + m,
      name: gap() ? null : r() < 0.3 ? name.toUpperCase() : r() < 0.2 ? `${name} Jr` : name,
      city: gap() ? null : r() < 0.25 ? pick(r, CITY) : CITY[base % CITY.length],
      email: gap() ? null : `${name.split(" ")[0].toLowerCase()}${r() < 0.3 ? m : ""}@ex.com`,
      zip: gap() ? null : String(10000 + ((base * 7 + (r() < 0.3 ? m : 0)) % 90000)),
    });
  }
  return rows;
}

async function child(distDir, mode, workload, rows) {
  const core = await import(pathToFileURL(resolve(distDir, "core/index.js")).href);
  const surv = await import(pathToFileURL(resolve(distDir, "core/survivorshipWasm.js")).href).catch(
    () => import(pathToFileURL(resolve(distDir, "index.js")).href),
  );
  if (mode === "wasm") surv.enableSurvivorshipWasm();
  else surv.disableSurvivorshipWasm();

  if (workload === "golden") {
    const r = rng(7);
    const clusters = [];
    let base = 0;
    for (let c = 0; c < 20000; c++) {
      const size = 2 + Math.floor(r() * 5);
      clusters.push(clusterRows(r, base, size));
      base += size;
    }
    const rules = core.makeGoldenRulesConfig({
      fieldRules: {
        name: { strategy: "most_complete" },
        city: { strategy: "majority_vote" },
        email: { strategy: "first_non_null" },
        zip: { strategy: "majority_vote" },
      },
    });
    const q = new Map();
    for (const rows of clusters)
      for (const row of rows) q.set(`${row.__row_id__}:zip`, 0.5 + r() / 2);
    const run = () => {
      let acc = 0;
      for (const rows of clusters) acc += core.buildGoldenRecord(rows, rules, q).goldenConfidence;
      return acc;
    };
    const check = run(); // warm-up, and the checksum every arm must agree on
    const t0 = performance.now();
    run();
    return { ms: performance.now() - t0, check: check.toFixed(9) };
  }

  const r = rng(11);
  const data = [];
  let base = 0;
  while (data.length < rows) {
    const size = 1 + Math.floor(r() * 3);
    for (const row of clusterRows(r, base, size)) {
      delete row.__row_id__;
      data.push(row);
    }
    base += size;
  }
  data.length = rows;
  const opts = {
    fuzzy: { name: 0.85, email: 0.9 },
    blocking: ["zip"],
    threshold: 0.85,
  };
  const warm = await core.dedupe(data, opts); // warm-up
  const t0 = performance.now();
  const res = await core.dedupe(data, opts);
  const ms = performance.now() - t0;
  const golden = res.goldenRecords ?? res.golden ?? [];
  return { ms, check: `${golden.length}/${warm.goldenRecords?.length ?? "?"}` };
}

const median = (xs) => {
  const s = [...xs].sort((a, b) => a - b);
  return s[Math.floor(s.length / 2)];
};

if (argv[0] === "--child") {
  const [, distDir, mode, workload, rows] = argv;
  const out = await child(distDir, mode, workload, Number(rows));
  process.stdout.write(JSON.stringify(out));
} else {
  const runs = Number(opt("runs", 11));
  const dflt = resolve(here, "../dist");
  const arms = [];
  argv.forEach((a, i) => {
    if (a === "--arm") {
      const [label, spec] = argv[i + 1].split("=");
      const [dist, mode] = spec.split(":");
      arms.push({ label, dist: resolve(dist), mode });
    }
  });
  if (arms.length === 0) arms.push({ label: "ts", dist: dflt, mode: "ts" }, { label: "wasm", dist: dflt, mode: "wasm" });
  const workloads = [["golden", 0], ...String(opt("rows", "2000,10000")).split(",").filter(Boolean).map((n) => ["dedupe", Number(n)])];
  for (const [workload, rows] of workloads) {
    const samples = Object.fromEntries(arms.map((a) => [a.label, []]));
    const checks = new Set();
    for (let k = 0; k < runs; k++) {
      for (const a of arms) {
        const out = JSON.parse(
          execFileSync(process.execPath, [fileURLToPath(import.meta.url), "--child", a.dist, a.mode, workload, String(rows)], {
            encoding: "utf8",
          }),
        );
        samples[a.label].push(out.ms);
        checks.add(out.check);
      }
    }
    const label = workload === "golden" ? "golden stage (20k clusters x 4 rules)" : `dedupe() ${rows} rows`;
    console.log(`${label}, ${runs} fresh processes per arm, checks ${[...checks].join(" | ")}`);
    for (const a of arms) console.log(`  ${a.label.padEnd(8)} median ${median(samples[a.label]).toFixed(1)} ms`);
  }
}
