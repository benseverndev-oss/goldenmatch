#!/usr/bin/env node
/**
 * trim_dist.mjs — run after tsup (onSuccess). Two jobs:
 *
 * 1. dist/index.cjs (batteries entry) keeps core/index + the default kernels as
 *    runtime imports of their sibling bundles (tsup.config.ts, batteries-siblings)
 *    instead of a second inlined copy. tsup emits those as require("./core/X.js"),
 *    the ESM files; point them at the .cjs siblings, and fail if any is missing.
 *
 * 2. Every inlined wasm
 * kernel is a generated module under src/core/_wasm/ (a multi-MB base64 string
 * plus wasm-bindgen glue). esbuild copies each module's full text into every
 * .map's `sourcesContent`, so each kernel's bytes were shipped once more per map
 * per format: ~54 MB of the 85 MB 1.30.0 package was source maps, mostly these.
 * Nobody steps through generated base64, so null those entries; the mappings and
 * every real source stay.
 */
import { readdir, readFile, writeFile } from "node:fs/promises";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const dist = join(dirname(fileURLToPath(import.meta.url)), "..", "dist");

// 1. batteries cjs -> cjs siblings
const SIBLINGS = ["index", "fsScore", "clusterWasm", "scoreWasm", "identityWasm", "survivorshipWasm", "graphWasm", "fingerprintWasm", "suggestWasm", "autoconfigWasm"];
const cjsPath = join(dist, "index.cjs");
let cjs = await readFile(cjsPath, "utf8");
for (const name of SIBLINGS) {
  const from = `require('./core/${name}.js')`;
  if (!cjs.includes(from) && !cjs.includes(`require('./core/${name}.cjs')`)) {
    console.error(`[trim_dist] dist/index.cjs has no require of ./core/${name}; the batteries-siblings plugin did not run`);
    process.exit(1);
  }
  cjs = cjs.split(from).join(`require('./core/${name}.cjs')`);
}
if (/require\('\.\/core\/[^']+\.js'\)/.test(cjs)) {
  console.error("[trim_dist] dist/index.cjs still requires an ESM ./core/*.js file");
  process.exit(1);
}
await writeFile(cjsPath, cjs);

// 2. drop generated wasm source from source maps
const GENERATED = /(^|\/)src\/core\/_wasm\//;

async function* maps(dir) {
  for (const e of await readdir(dir, { withFileTypes: true })) {
    const p = join(dir, e.name);
    if (e.isDirectory()) yield* maps(p);
    else if (e.name.endsWith(".map")) yield p;
  }
}

let files = 0;
let saved = 0;
for await (const file of maps(dist)) {
  const text = await readFile(file, "utf8");
  const map = JSON.parse(text);
  if (!Array.isArray(map.sourcesContent)) continue;
  let changed = false;
  map.sources.forEach((src, i) => {
    if (GENERATED.test(src) && map.sourcesContent[i] != null) {
      map.sourcesContent[i] = null;
      changed = true;
    }
  });
  if (!changed) continue;
  const out = JSON.stringify(map);
  saved += text.length - out.length;
  files += 1;
  await writeFile(file, out);
}
console.log(`[trim_dist] ${files} map(s), ${(saved / 1048576).toFixed(1)} MB of generated wasm source dropped`);
