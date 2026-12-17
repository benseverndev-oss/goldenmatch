// default-routing.built.mjs — run against the BUILT package (`pnpm run test:dist`
// after `pnpm build`). The batteries `goldencheck` entry imports core/index and
// the embedded kernel as sibling bundles (tsup batteries-siblings plugin +
// scripts/trim_dist.mjs), so the default routing only exists in dist: vitest runs
// src/ and cannot see a broken sibling require or a registry copied per bundle.
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../../dist");
// Must match the key in src/core/goldencheckWasmBackend.ts.
const SLOT = "goldenmatch-wasm-runtime:goldencheck.profiling.v2";

// Each case runs in a FRESH process so "registered at import" is not polluted by
// another bundle's registration. Prints the kernel calls a zero-config scan made.
const probe = (load) => `
const m = ${load};
const slot = Symbol.for(${JSON.stringify(SLOT)});
const real = globalThis[slot];
const out = { registered: real != null, compiledAtImport: m.isGoldencheckWasmInstantiated?.() ?? null, calls: {} };
if (real) {
  globalThis[slot] = new Proxy(real, { get(t, p) { const v = t[p];
    return typeof v === "function" ? (...a) => { out.calls[p] = (out.calls[p] ?? 0) + 1; return v.apply(t, a); } : v; } });
}
const rows = Array.from({ length: 60 }, (_, i) => ({
  id: i + 1, city: ["austin", "dallas", "boston", "salem"][i % 4], state: ["tx", "tx", "ma", "ma"][i % 4],
  updated_at: "2026-0" + (1 + (i % 9)) + "-15",
}));
m.scanData(new m.TabularData(rows));
process.stdout.write(JSON.stringify(out));
`;
function run(code, type) {
  const args = type === "esm" ? ["--input-type=module", "-e", code] : ["-e", code];
  const r = spawnSync(process.execPath, args, { encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  return JSON.parse(r.stdout);
}

for (const [label, type, load] of [
  ["ESM", "esm", `await import(${JSON.stringify(`${dist}/index.js`)})`],
  ["CJS", "cjs", `require(${JSON.stringify(`${dist}/index.cjs`)})`],
]) {
  test(`${label}: importing goldencheck routes scanData to goldencheck-core with no enable call`, () => {
    const out = run(probe(load), type);
    assert.ok(out.registered, "the batteries entry registered no backend");
    assert.equal(out.compiledAtImport, false, "the wasm compiled at import; it must be lazy");
    for (const fn of ["dateFreshness", "sequenceAnalysis", "discoverFunctionalDependencies", "nearDuplicateClusters"]) {
      assert.ok((out.calls[fn] ?? 0) > 0, `${fn} was not called (${JSON.stringify(out.calls)})`);
    }
  });
}

for (const [label, type, load] of [
  ["ESM", "esm", `await import(${JSON.stringify(`${dist}/core/index.js`)})`],
  ["CJS", "cjs", `require(${JSON.stringify(`${dist}/core/index.cjs`)})`],
]) {
  test(`${label}: goldencheck/core stays lean: no backend registered on import`, () => {
    const out = run(probe(load), type);
    assert.equal(out.registered, false);
  });
}
