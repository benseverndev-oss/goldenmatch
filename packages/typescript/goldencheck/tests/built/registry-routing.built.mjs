// registry-routing.built.mjs — run against the BUILT package (`pnpm run test:dist`
// after `pnpm build`). Guards the bug where `enableGoldencheckWasm()` from
// `goldencheck/core/wasm` registered into a copy of the registry the profilers
// never read (tsup `splitting: false` copies module state per bundle), so the
// opt-in kernel silently never ran from npm. vitest runs src/ and could not see it.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../../dist");
const require = createRequire(import.meta.url);
// Must match the key in src/core/goldencheckWasmBackend.ts.
const SLOT = Symbol.for("goldenmatch-wasm-runtime:goldencheck.profiling.v1");

// Columns with a clean functional dependency (city -> state) so the FD
// profiler has work to hand the kernel.
const rows = Array.from({ length: 60 }, (_, i) => ({
  id: String(i),
  city: ["austin", "dallas", "boston", "salem"][i % 4],
  state: ["tx", "tx", "ma", "ma"][i % 4],
  score: String((i * 7) % 13),
}));

for (const [label, load] of [
  ["ESM", (p) => import(`${dist}/${p}.js`)],
  ["CJS", async (p) => require(`${dist}/${p}.cjs`)],
]) {
  test(`${label}: enable from the wasm subpath, then scanData from goldencheck/core uses the kernel`, async () => {
    const wasm = await load("core/goldencheckWasm");
    const core = await import(`${dist}/core/index.js`);
    globalThis[SLOT] = null;
    wasm.enableGoldencheckWasm();
    const real = globalThis[SLOT];
    assert.ok(real, "enableGoldencheckWasm() registered nothing");
    let calls = 0;
    globalThis[SLOT] = new Proxy(real, {
      get(target, prop) {
        const v = target[prop];
        return typeof v === "function" ? (...a) => { calls += 1; return v.apply(target, a); } : v;
      },
    });
    core.scanData(new core.TabularData(rows));
    assert.ok(calls > 0, "goldencheck/core never called the registered kernel");
    wasm.disableGoldencheckWasm();
    assert.equal(globalThis[SLOT] ?? null, null);
  });
}
