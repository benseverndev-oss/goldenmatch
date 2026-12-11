// registry-routing.built.mjs — run against the BUILT package (`pnpm run test:dist`
// after `pnpm build`). Guards the bug where `enableGoldengraphWasm()` from
// `goldengraph/wasm` registered into a copy of the registry that the main entry
// never read (tsup `splitting: false` copies module state per bundle), so every
// query threw "requires the wasm backend" from npm even after the documented
// enable call. vitest runs src/ as one module graph and could not see it.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../../dist");
const require = createRequire(import.meta.url);
const mentions = [
  { name: "Apple Inc", typ: "Company" },
  { name: "Apple", typ: "Company" },
];
const resolution = { 0: 0, 1: 0 };

test("ESM: enable from goldengraph/wasm, then query from goldengraph", async () => {
  const wasm = await import(`${dist}/core/goldengraphWasm.js`);
  const main = await import(`${dist}/index.js`);
  main.disableGoldengraphWasm();
  assert.throws(() => main.buildGraph(mentions, [], resolution), /requires the wasm backend/);
  wasm.enableGoldengraphWasm();
  assert.equal(main.isGoldengraphWasmEnabled(), true);
  const graph = main.buildGraph(mentions, [], resolution);
  assert.equal(graph.entities.length, 1);
  assert.deepEqual(main.communities(graph), [{ id: 0, members: [0] }]);
  main.disableGoldengraphWasm();
});

test("CJS enable is visible to the ESM main entry", async () => {
  const wasm = require(`${dist}/core/goldengraphWasm.cjs`);
  const main = await import(`${dist}/index.js`);
  main.disableGoldengraphWasm();
  wasm.enableGoldengraphWasm();
  assert.equal(main.buildGraph(mentions, [], resolution).entities.length, 1);
  main.disableGoldengraphWasm();
});
