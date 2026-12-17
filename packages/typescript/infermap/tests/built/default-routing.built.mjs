// default-routing.built.mjs: run against the BUILT package (`pnpm run test:dist`
// after `pnpm build`). The batteries `infermap` entry reaches the wasm bytes
// through a dist-only rewrite (tsup.config.ts + scripts/trim_dist.mjs), so the
// default routing only exists in dist: vitest runs src/ and cannot see a broken
// bytes path or a registry copied per bundle.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../../dist");
const require = createRequire(import.meta.url);
// Must match createBackendRegistry("infermap.mapping.v2") in src/core/wasm/backend.ts.
const SLOT = Symbol.for("goldenmatch-wasm-runtime:infermap.mapping.v2");

const SRC = { records: [{ email: "a@b.co", first_name: "Ann", zip: "12345", phone: "555-1234" }] };
const TGT = { records: [{ email_address: "c@d.co", fname: "Bo", postal_code: "54321", tel: "555-9876" }] };

for (const [label, load] of [
  ["ESM", () => import(`${dist}/index.js`)],
  ["CJS", async () => require(`${dist}/index.cjs`)],
]) {
  test(`${label}: importing infermap routes map() to infermap-core with no enable call`, async () => {
    globalThis[SLOT] = null;
    const im = await load();
    // node --test runs this file in its own process, and each format's bundle
    // is loaded here for the first time, so the registration is the import's.
    const real = globalThis[SLOT];
    assert.ok(real, "the batteries entry registered no backend");
    const calls = {};
    globalThis[SLOT] = new Proxy(real, {
      get(target, prop) {
        const v = target[prop];
        return typeof v === "function"
          ? (...a) => { calls[prop] = (calls[prop] ?? 0) + 1; return v.apply(target, a); }
          : v;
      },
    });
    const result = im.map(SRC, TGT);
    assert.ok(result.mappings.length >= 2);
    for (const fn of ["exactScore", "fuzzyNameScore", "initialismScore", "profileScore"]) {
      assert.equal(calls[fn], 16, `${fn} was called ${calls[fn] ?? 0} times, expected 16`);
    }
    assert.equal(calls.patternMatchTypes, 8); // once per field, not per pair
    assert.equal(calls.linearSumAssignment, 1);
    im.disableInfermapWasm();
    assert.equal(globalThis[SLOT] ?? null, null);
  });
}

test("a fresh process: import registers the backend; the first kernel call compiles and answers", () => {
  const code = `
    const SLOT = Symbol.for("goldenmatch-wasm-runtime:infermap.mapping.v2");
    import(${JSON.stringify(`${dist}/index.js`)}).then((m) => {
      const registered = !!globalThis[SLOT];
      const s = globalThis[SLOT].fuzzyNameScore("city_2", "tgt_sku");
      process.stdout.write(JSON.stringify({ registered, s }));
    });`;
  const r = spawnSync(process.execPath, ["-e", code], { encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  // Python's goldenfuzz.jaro_winkler("city2", "tgtsku"); pure TS gives ...555555 (one ulp off).
  assert.deepEqual(JSON.parse(r.stdout), { registered: true, s: 0.4555555555555555 });
});

test("infermap/core stays lean: no backend registered on import", () => {
  const code = `import(${JSON.stringify(`${dist}/core/index.js`)}).then(() => { process.stdout.write(String(globalThis[Symbol.for("goldenmatch-wasm-runtime:infermap.mapping.v2")] ?? null)); });`;
  const r = spawnSync(process.execPath, ["-e", code], { encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.stdout, "null");
});
