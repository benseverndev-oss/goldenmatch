#!/usr/bin/env node
/**
 * bench_graph_components.mjs: wall cost of the graph-core connected-components
 * crossing on the BUILT package (`pnpm build` first). The batteries entry
 * registers graph-core at import (D4); this times
 *
 *   kernel     `buildClusters` and zero-config `dedupe()` through the
 *              registered graph-core backend (the default)
 *   pure       the same calls with `disableGraphWasm()` (pure-TS union-find)
 *   crossing   the backend's `connectedComponents` alone (edges in, components
 *              out), i.e. the boundary + kernel without the cluster bookkeeping
 *
 * at buildClusters 10k / 100k ids (groups of 1-4 chained ids, ~0.6 edges per
 * id) and dedupe() 2k / 10k rows (pairs of near-duplicates). Medians of
 * interleaved warm runs in one process; the arms' partitions must be equal.
 *
 *   node scripts/bench_graph_components.mjs [runs=9]
 */
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../dist");
const gm = await import(`${dist}/index.js`);
const RUNS = Number(process.argv[2] ?? 9);

let seed = 7;
const rand = () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;

function graph(n) {
  const ids = Array.from({ length: n }, (_, i) => i);
  const pairs = [];
  for (let i = 0; i < n; ) {
    const g = 1 + ((rand() * 4) | 0);
    for (let k = 1; k < g && i + k < n; k++) pairs.push([i + k - 1, i + k, 0.9]);
    i += g;
  }
  return { ids, pairs };
}

function rowsFor(n) {
  const ch = "abcdefghijklmnopqrstuvwxyz";
  const word = (len) => Array.from({ length: len }, () => ch[(rand() * 26) | 0]).join("");
  const tail = (s, k) => s.slice(0, s.length - k) + "q".repeat(k);
  const base = Array.from({ length: n / 2 }, () => ({
    name: `${word(8)} ${word(8)}`,
    email: `${word(10)}@x.com`,
    zip: String(10000 + ((rand() * 5) | 0)),
  }));
  const rows = [...base];
  base.forEach((b, i) => {
    const k = i % 2 ? 1 : 2;
    rows.push({ ...b, name: tail(b.name, k), email: `${tail(b.email.split("@")[0], k)}@x.com` });
  });
  return rows;
}

const partition = (clusters) =>
  [...clusters.values()].map((c) => [...c.members].sort((a, b) => a - b).join(",")).sort().join("|");
const median = (xs) => [...xs].sort((a, b) => a - b)[Math.floor(xs.length / 2)];

const SLOT = Symbol.for("goldenmatch.kernel.graph.v1"); // kernelSlot.ts

/** The boundary alone: the registered backend's connectedComponents. */
function timeCrossing(label, pairs, ids) {
  const be = globalThis[SLOT];
  if (!be) throw new Error("batteries entry registered no graph backend");
  const t = [];
  for (let i = 0; i < RUNS + 2; i++) {
    const t0 = performance.now();
    be.connectedComponents(pairs, ids);
    if (i >= 2) t.push(performance.now() - t0);
  }
  console.log(`${label}	crossing ${median(t).toFixed(2)} ms`);
}

async function timeArms(label, fn) {
  const t = { kernel: [], pure: [] };
  let outK, outP;
  for (let i = 0; i < RUNS + 2; i++) {
    for (const arm of i % 2 ? ["kernel", "pure"] : ["pure", "kernel"]) {
      if (arm === "kernel") gm.enableGraphWasm();
      else gm.disableGraphWasm();
      const t0 = performance.now();
      const out = await fn();
      const ms = performance.now() - t0;
      if (i >= 2) t[arm].push(ms); // 2 warmup rounds
      if (arm === "kernel") outK = out;
      else outP = out;
    }
  }
  gm.enableGraphWasm();
  const same = partition(outK) === partition(outP);
  console.log(
    `${label}\tkernel ${median(t.kernel).toFixed(2)} ms\tpure ${median(t.pure).toFixed(2)} ms\t${same ? "identical partition" : "PARTITION DIFFERS"}`,
  );
  if (!same) process.exitCode = 1;
}

console.log(`node ${process.version}, ${RUNS} interleaved warm runs per arm, medians`);
for (const n of [1_000, 10_000, 100_000]) {
  const { ids, pairs } = graph(n);
  const label = `buildClusters ${n} ids (${pairs.length} edges)`;
  await timeArms(label, () => gm.buildClusters(pairs, ids));
  timeCrossing(`connectedComponents ${n} ids`, pairs.map((p) => [p[0], p[1]]), ids);
}
for (const n of [2_000, 10_000]) {
  const rows = rowsFor(n);
  await timeArms(`dedupe ${n} rows`, async () => (await gm.dedupe(rows)).clusters);
}
