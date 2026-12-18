#!/usr/bin/env node
/**
 * measure_batteries_cost.mjs — what the batteries `goldenmatch` entry costs to
 * load, measured on a BUILT dist (run `pnpm build` first).
 *
 *   node scripts/measure_batteries_cost.mjs [--dist <dir>] [--runs 5]
 *
 * Reports, for `dist/index.js`:
 * - bundle size: the ESM files the entry loads (itself plus every `./core/*.js`
 *   sibling it imports, transitively), raw and gzip (zlib default level);
 * - cold import: `await import(index.js)` timed inside N fresh node processes,
 *   median and range;
 * - autoconfig first-call cost: in a fresh process, the first and second
 *   `classifyColumns` call through `core/autoconfigWasm.js` (the first one
 *   compiles the inlined wasm).
 *
 * Decision AC-1 (M2) and D4 used these numbers; rerun it against two builds to
 * compare (`--dist` points at a saved copy of the other build).
 */
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";

const args = process.argv.slice(2);
const opt = (name, dflt) => {
  const i = args.indexOf(name);
  return i >= 0 ? args[i + 1] : dflt;
};
const dist = resolve(opt("--dist", join(dirname(fileURLToPath(import.meta.url)), "..", "dist")));
const runs = Number(opt("--runs", "5"));

function closure(entry) {
  const seen = new Set();
  const stack = [entry];
  while (stack.length > 0) {
    const file = stack.pop();
    if (seen.has(file)) continue;
    seen.add(file);
    const src = readFileSync(file, "utf8");
    for (const m of src.matchAll(/(?:from|import)\s*['"](\.{1,2}\/[^'"]+\.js)['"]/g)) {
      stack.push(resolve(dirname(file), m[1]));
    }
  }
  return [...seen].sort();
}

const files = closure(join(dist, "index.js"));
let raw = 0;
let gz = 0;
for (const f of files) {
  const buf = readFileSync(f);
  raw += buf.length;
  gz += gzipSync(buf).length;
}

const median = (xs) => {
  const s = [...xs].sort((a, b) => a - b);
  return s[Math.floor(s.length / 2)];
};

function fresh(code) {
  return JSON.parse(
    execFileSync(process.execPath, ["--input-type=module", "-e", code], { encoding: "utf8" }).trim(),
  );
}

const importMs = [];
for (let i = 0; i < runs; i++) {
  importMs.push(
    fresh(`
      const t0 = performance.now();
      await import(${JSON.stringify(join(dist, "index.js"))});
      console.log(JSON.stringify(performance.now() - t0));
    `),
  );
}

const firstCall = [];
for (let i = 0; i < runs; i++) {
  firstCall.push(
    fresh(`
      const m = await import(${JSON.stringify(join(dist, "core/autoconfigWasm.js"))});
      const cols = [{ name: "email", dtype: "String", sampleValues: ["a@x.com", "b@y.org"], nullRate: 0, cardinalityRatio: 1, avgLen: 7 }];
      const t0 = performance.now();
      m.classifyColumns(cols);
      const t1 = performance.now();
      m.classifyColumns(cols);
      const t2 = performance.now();
      console.log(JSON.stringify([t1 - t0, t2 - t1]));
    `),
  );
}

const kb = (n) => `${(n / 1024).toFixed(1)} KB`;
const ms = (xs) =>
  `median ${median(xs).toFixed(2)} ms (min ${Math.min(...xs).toFixed(2)}, max ${Math.max(...xs).toFixed(2)})`;
console.log(`dist: ${dist}`);
console.log(`batteries files: ${files.length} (${files.map((f) => f.slice(dist.length + 1)).join(", ")})`);
console.log(`batteries size: ${kb(raw)} raw, ${kb(gz)} gzip`);
console.log(`cold import (${runs} fresh processes): ${ms(importMs)}`);
console.log(`autoconfig first classifyColumns call (wasm compile): ${ms(firstCall.map((x) => x[0]))}`);
console.log(`autoconfig second call: ${ms(firstCall.map((x) => x[1]))}`);
