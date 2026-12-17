// default-routing.built.mjs — run against the BUILT package (`pnpm run test:dist`
// after `pnpm build`). The batteries `goldenflow` entry imports core/index and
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
const SLOT = Symbol.for("goldenmatch-wasm-runtime:goldenflow.identifiers.v3");

const rows = Array.from({ length: 30 }, (_, i) => ({
  name: [" John", "jane  ", "O'Brien", "Mr. Lee"][i % 4],
  phone: i % 2 ? `(555) 10${i}-2000` : `555.10${i}.2000`,
  signup_date: [`3/${1 + (i % 28)}/2020`, `2021-0${1 + (i % 9)}-15`, `Jan ${1 + (i % 28)}, 1999`][i % 3],
}));

for (const [label, load] of [
  ["ESM", () => import(`${dist}/index.js`)],
  ["CJS", async () => require(`${dist}/index.cjs`)],
]) {
  test(`${label}: importing goldenflow routes transformDf to goldenflow-core with no enable call`, async () => {
    globalThis[SLOT] = null;
    const flow = await load();
    const real = globalThis[SLOT];
    assert.ok(real, "the batteries entry registered no backend");
    assert.equal(flow.isWasmEnabled(), true);
    const calls = {};
    globalThis[SLOT] = new Proxy(real, {
      get(target, prop) {
        const v = target[prop];
        return typeof v === "function"
          ? (...a) => { calls[prop] = (calls[prop] ?? 0) + 1; return v.apply(target, a); }
          : v;
      },
    });
    const zero = new flow.TransformEngine().transformDf(rows);
    assert.equal(zero.rows[1].signup_date, "2021-02-15");
    assert.equal(calls.inferType, 3, `inferType was called ${calls.inferType ?? 0} times, expected 3`);
    assert.ok((calls.applyChainJoined ?? 0) >= 3, "the cleanup chains / date parse did not reach the kernel");
    // null_standardize crosses once per column, not once per value
    assert.ok((calls.nullStandardizeColumn ?? 0) >= 1, "null_standardize did not reach the column kernel");
    assert.equal(calls.nullStandardize ?? 0, 0, "a per-value null_standardize crossing remains");
    const cfg = new flow.TransformEngine({ transforms: [{ column: "phone", ops: ["phone_digits"] }] }).transformDf(rows);
    assert.equal(cfg.rows[0].phone, "5551002000");
    assert.equal(calls.phoneDigitsColumn, 1);
    const titled = new flow.TransformEngine({ transforms: [{ column: "name", ops: ["strip_titles"] }] }).transformDf(rows);
    assert.equal(titled.rows[3].name, "Lee");
    assert.equal(calls.stripTitlesColumn, 1);
    assert.equal(calls.stripTitles ?? 0, 0, "a per-value strip_titles crossing remains");
    flow.disableWasm();
    assert.equal(globalThis[SLOT] ?? null, null);
  });
}

test("goldenflow/core stays lean: no backend registered on import", () => {
  const code = `import(${JSON.stringify(`${dist}/core/index.js`)}).then((m) => { process.stdout.write(String(m.isWasmEnabled())); });`;
  const r = spawnSync(process.execPath, ["-e", code], { encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.stdout, "false");
});
