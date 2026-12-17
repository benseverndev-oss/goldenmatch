// default-routing.built.mjs — run against the BUILT package (`pnpm run test:dist`
// after `pnpm build`). The batteries `goldenpipe` entry imports core/index and
// the embedded kernel as sibling bundles (tsup batteries-siblings plugin +
// scripts/trim_dist.mjs), so the routing only exists in dist: vitest runs src/
// and cannot see a broken sibling require or a registry copied per bundle.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../../dist");
const require = createRequire(import.meta.url);
// Must match the key in src/core/wasm/backend.ts.
const SLOT = Symbol.for("goldenmatch-wasm-runtime:goldenpipe.pipeline.v1");

const rows = Array.from({ length: 24 }, (_, i) => ({
  first_name: ["John", "Jon", "Jane", "Ana"][i % 4],
  email: `user${Math.floor(i / 2)}@Example.com`,
  phone: i % 2 ? `(555) 10${i}` : `555-10${i}`,
}));

for (const [label, load] of [
  ["ESM", () => import(`${dist}/index.js`)],
  ["CJS", async () => require(`${dist}/index.cjs`)],
]) {
  test(`${label}: importing goldenpipe routes runDf to goldenpipe-core with no enable call`, async () => {
    globalThis[SLOT] = null;
    const pipe = await load();
    const real = globalThis[SLOT];
    assert.ok(real, "the batteries entry registered no backend");
    assert.equal(pipe.isWasmEnabled(), true);
    const calls = {};
    globalThis[SLOT] = new Proxy(real, {
      get(target, prop) {
        const v = target[prop];
        return typeof v === "function"
          ? (...a) => { calls[prop] = (calls[prop] ?? 0) + 1; return v.apply(target, a); }
          : v;
      },
    });
    const result = await pipe.runDf(rows);
    assert.equal(result.status, "success");
    for (const fn of ["planPipelineJson", "applyScaleHintsJson", "bandOfJson", "resolveJson", "buildRepairPlanJson"]) {
      assert.equal(calls[fn], 1, `${fn} was called ${calls[fn] ?? 0} times, expected 1`);
    }
    pipe.disableWasm();
    assert.equal(globalThis[SLOT] ?? null, null);
  });
}

test("goldenpipe/core stays lean: no backend registered on import", () => {
  const code = `import(${JSON.stringify(`${dist}/core/index.js`)}).then((m) => { process.stdout.write(String(m.isWasmEnabled())); });`;
  const r = spawnSync(process.execPath, ["-e", code], { encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.stdout, "false");
});
