// registry-routing.built.mjs — run against the BUILT package (`pnpm run test:dist`
// after `pnpm build`). Guards the bug where `enableGoldenprofileWasm()` from
// `goldenprofile/wasm` registered into a copy of the registry the main entry
// never read (tsup `splitting: false` copies module state per bundle), so
// `resolveProfiles` threw "requires the wasm backend" from npm even after the
// documented enable call. vitest runs src/ and could not see it.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const dist = resolve(here, "../../dist");
const require = createRequire(import.meta.url);
const fixture = JSON.parse(
  readFileSync(resolve(here, "../parity/fixtures/goldenprofile/resolutions.json"), "utf8"),
).cases[0];
const canon = (clusters) => clusters.map((c) => [...c].sort((a, b) => a - b).join(",")).sort();

test("ESM: enable from goldenprofile/wasm, then resolve from goldenprofile", async () => {
  const wasm = await import(`${dist}/core/goldenprofileWasm.js`);
  const main = await import(`${dist}/index.js`);
  main.disableGoldenprofileWasm();
  assert.throws(() => main.resolveProfiles(fixture.request), /requires the wasm backend/);
  wasm.enableGoldenprofileWasm();
  assert.equal(main.isGoldenprofileWasmEnabled(), true);
  const got = main.resolveProfiles(fixture.request);
  assert.deepEqual(canon(got.clusters), canon(fixture.expected.clusters));
  main.disableGoldenprofileWasm();
});

test("CJS enable is visible to the ESM main entry", async () => {
  const wasm = require(`${dist}/core/goldenprofileWasm.cjs`);
  const main = await import(`${dist}/index.js`);
  main.disableGoldenprofileWasm();
  wasm.enableGoldenprofileWasm();
  assert.equal(main.isGoldenprofileWasmEnabled(), true);
  main.disableGoldenprofileWasm();
});
