#!/usr/bin/env node
/**
 * trim_dist.mjs: run after tsup (onSuccess). Ships the embedded infermap-core
 * wasm ONCE.
 *
 * tsup.config.ts rewrites every import of src/core/_wasm/infermapWasmBytes.js to
 * an external placeholder. Here we:
 *   1. write dist/core/wasm/infermap_wasm_bytes.cjs from the committed base64
 *      (`exports.INFERMAP_WASM_BASE64 = "..."`: Node's CJS lexer exposes the
 *      named export to ESM `import`, and bundlers handle it natively);
 *   2. point every bundle's placeholder at that file by its relative path;
 *   3. fail if a bundle still carries an inlined copy of the base64.
 * The bytes never enter a bundle, so no sourcemap carries them either.
 */
import { readdir, readFile, writeFile } from "node:fs/promises";
import { join, dirname, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const dist = join(here, "..", "dist");
const SENTINEL = "__infermap_embedded_wasm_bytes__";
const BYTES_FILE = join(dist, "core", "wasm", "infermap_wasm_bytes.cjs");

const src = await readFile(join(here, "..", "src", "core", "_wasm", "infermapWasmBytes.ts"), "utf8");
const m = src.match(/INFERMAP_WASM_BASE64 =\s*"([A-Za-z0-9+/=]+)"/);
if (!m) {
  console.error("[trim_dist] could not read the base64 from src/core/_wasm/infermapWasmBytes.ts");
  process.exit(1);
}
const b64 = m[1];
await writeFile(
  BYTES_FILE,
  "/* infermap-core compiled to wasm, base64 (scripts/build_embedded_wasm.mjs). */\n" +
    `"use strict";\nexports.INFERMAP_WASM_BASE64 = "${b64}";\n`,
);

async function* bundles(dir) {
  for (const e of await readdir(dir, { withFileTypes: true })) {
    const p = join(dir, e.name);
    if (e.isDirectory()) yield* bundles(p);
    else if (/\.(c?js)$/.test(e.name) && p !== BYTES_FILE) yield p;
  }
}
const probe = b64.slice(1000, 1064);
let rewired = 0;
for await (const file of bundles(dist)) {
  let text = await readFile(file, "utf8");
  if (text.includes(probe)) {
    console.error(`[trim_dist] ${relative(dist, file)} inlines the wasm base64; the tsup plugin did not run`);
    process.exit(1);
  }
  if (!text.includes(SENTINEL)) continue;
  let rel = relative(dirname(file), BYTES_FILE).split(sep).join("/");
  if (!rel.startsWith(".")) rel = `./${rel}`;
  // Only the quoted specifier: esbuild's CJS output also derives a variable
  // name from the placeholder (`var import___infermap_... = require(...)`).
  for (const q of ["'", '"']) text = text.split(`${q}${SENTINEL}${q}`).join(`${q}${rel}${q}`);
  if (/['"]__infermap_embedded_wasm_bytes__['"]/.test(text)) {
    console.error(`[trim_dist] ${relative(dist, file)}: placeholder specifier left unrewritten`);
    process.exit(1);
  }
  await writeFile(file, text);
  rewired += 1;
}
if (rewired === 0) {
  console.error("[trim_dist] no bundle imports the embedded wasm bytes; expected at least dist/index.*");
  process.exit(1);
}
console.log(`[trim_dist] wasm bytes written once (${(b64.length / 1024).toFixed(0)} KB base64); ${rewired} bundle(s) point at it`);
