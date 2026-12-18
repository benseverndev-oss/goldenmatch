// kernel-routing.built.mjs — does an opt-in kernel actually reach the code that
// uses it, in the BUILT package?
//
// Run with `pnpm --filter goldenmatch run test:dist` AFTER `pnpm build`. It is
// deliberately not a vitest `*.test.ts`: vitest runs against `src/` (one module
// graph), where every registry is a single object and this bug cannot exist.
//
// The bug it guards (fixed via src/core/kernelSlot.ts): tsup builds each entry
// as its own bundle (`splitting: false`), so a module-level registry was copied
// into every bundle. `enableClusterWasm()` from `goldenmatch/core/cluster-wasm`
// wrote its bundle's copy (and tsup tree-shook even that write away), while
// `goldenmatch/core` read its own null copy. Every opt-in kernel was a silent
// no-op for npm consumers while the src tests stayed green.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../../dist");
const require = createRequire(import.meta.url);

// [slot name, subpath bundle, enable export, disable export]
const KERNELS = [
  ["autoconfig", "core/autoconfigWasm", "enableAutoconfigWasm", "disableAutoconfigWasm"],
  ["cluster", "core/clusterWasm", "enableClusterWasm", "disableClusterWasm"],
  // score-wasm also carries score-core's domain extraction; enableScoreWasm fills both slots.
  ["domainExtract", "core/scoreWasm", "enableScoreWasm", "disableScoreWasm"],
  ["fingerprint", "core/fingerprintWasm", "enableFingerprintWasm", "disableFingerprintWasm"],
  ["fsScore", "core/fsScore", "enableFsWasmScoring", "disableFsWasmScoring"],
  ["graph", "core/graphWasm", "enableGraphWasm", "disableGraphWasm"],
  ["identity", "core/identityWasm", "enableIdentityWasm", "disableIdentityWasm"],
  ["keyIntegrity", "core/keyIntegrityWasm", "enableKeyIntegrityWasm", "disableKeyIntegrityWasm"],
  ["scorer", "core/scoreWasm", "enableScoreWasm", "disableScoreWasm"],
  ["sketch", "core/sketchWasm", "enableSketchWasm", "disableSketchWasm"],
  ["suggest", "core/suggestWasm", "enableSuggestWasm", "disableSuggestWasm"],
  ["survivorship", "core/survivorshipWasm", "enableSurvivorshipWasm", "disableSurvivorshipWasm"],
];

// Must match KERNEL_SLOT_VERSIONS in src/core/kernelSlot.ts; the "readers" test
// below fails if a version is bumped there but not here.
const slotKey = (name) => Symbol.for(`goldenmatch.kernel.${name}.v1`);
const slot = (name) => globalThis[slotKey(name)] ?? null;

for (const [name, sub, enable, disable] of KERNELS) {
  test(`${name}: enabling via the ${sub} subpath (ESM) fills the shared slot`, async () => {
    const m = await import(`${dist}/${sub}.js`);
    m[disable]();
    assert.equal(slot(name), null);
    m[enable]();
    assert.notEqual(slot(name), null, `${enable}() registered nothing`);
    m[disable]();
    assert.equal(slot(name), null, `${disable}() left the backend registered`);
  });

  test(`${name}: enabling via the CJS subpath is visible to ESM code`, () => {
    const m = require(`${dist}/${sub}.cjs`);
    m[enable]();
    assert.notEqual(slot(name), null);
    m[disable]();
  });
}

// Run before anything else touches the slots: node:test runs top-level tests in
// file order, and the per-kernel tests above disable what they enable.
test("batteries entry: importing `goldenmatch` registers exactly the default kernels", async () => {
  for (const [name] of KERNELS) globalThis[slotKey(name)] = null;
  // A cache-busting query forces the batteries module body (the registration
  // side effect) to run again even if an earlier test imported it.
  await import(`${dist}/index.js?fresh=${Date.now()}`);
  const DEFAULT_ON = new Set(["fsScore", "cluster", "domainExtract", "scorer", "identity", "survivorship", "graph", "fingerprint", "suggest", "autoconfig"]);
  for (const [name] of KERNELS) {
    if (DEFAULT_ON.has(name)) assert.notEqual(slot(name), null, `${name} should be on by default`);
    else assert.equal(slot(name), null, `${name} should stay opt-in`);
  }
  for (const name of DEFAULT_ON) globalThis[slotKey(name)] = null;
});

test("every consumer bundle reads the shared slots, not a private copy", () => {
  for (const bundle of ["core/index.js", "core/index.cjs"]) {
    const src = readFileSync(`${dist}/${bundle}`, "utf8");
    assert.match(src, /goldenmatch\.kernel\.\$\{name\}\.v\$\{/, `${bundle} lacks the slot helper`);
    assert.doesNotMatch(src, /let _backend\d*\s*[;=]|var _backend\d*\s*[;=]/, `${bundle} still has a module-local backend`);
  }
  const versions = readFileSync(`${dist}/core/index.js`, "utf8").match(/KERNEL_SLOT_VERSIONS = \{([^}]*)\}/);
  assert.ok(versions, "KERNEL_SLOT_VERSIONS not found in core bundle");
  for (const v of versions[1].matchAll(/:\s*(\d+)/g)) {
    assert.equal(v[1], "1", "a slot version was bumped: update slotKey() in this test");
  }
});

test("the batteries entry imports its sibling bundles instead of inlining a second copy", () => {
  // tsup.config.ts (batteries-siblings) + scripts/trim_dist.mjs. An inlined copy
  // would carry core + every default kernel's base64 a second time (~3.4 MB).
  for (const [bundle, ext, re] of [
    ["index.js", "js", /from\s*['"]\.\/core\/(\w+)\.js['"]/g],
    ["index.cjs", "cjs", /require\(['"]\.\/core\/(\w+)\.cjs['"]\)/g],
  ]) {
    const src = readFileSync(`${dist}/${bundle}`, "utf8");
    const siblings = new Set([...src.matchAll(re)].map((m) => m[1]));
    for (const name of ["index", "fsScore", "clusterWasm", "scoreWasm", "identityWasm", "survivorshipWasm", "graphWasm", "fingerprintWasm", "suggestWasm", "autoconfigWasm"]) {
      assert.ok(siblings.has(name), `${bundle} does not import ./core/${name}.${ext}`);
    }
    assert.ok(src.length < 16_384, `${bundle} is ${src.length} bytes: core got inlined again`);
    if (ext === "cjs") assert.doesNotMatch(src, /require\(['"]\.\/core\/[^'"]+\.js['"]\)/, "index.cjs requires an ESM file");
  }
});

test("behavioral: goldenmatch/core calls the cluster kernel the subpath registered", async () => {
  const sub = await import(`${dist}/core/clusterWasm.js`);
  const core = await import(`${dist}/core/index.js`);
  sub.enableClusterWasm();
  const real = slot("cluster");
  let calls = 0;
  globalThis[slotKey("cluster")] = {
    ...real,
    clusterConfidence: (...args) => {
      calls += 1;
      return real.clusterConfidence(...args);
    },
  };
  const scores = new Map([
    [core.pairKey(0, 1), 0.9],
    [core.pairKey(1, 2), 0.8],
  ]);
  const viaKernel = core.computeClusterConfidence(scores, 3);
  assert.equal(calls, 1, "core did not route computeClusterConfidence to the registered kernel");
  sub.disableClusterWasm();
  const viaPureTs = core.computeClusterConfidence(scores, 3);
  assert.deepEqual(viaKernel, viaPureTs, "kernel and pure-TS disagree");
});

test("behavioral: the autoconfig subpath registers the blocking-union kernel (5g)", async () => {
  // blockingUnion.ts asks the autoconfig slot's optional union methods; if the
  // built subpath dropped them, every enableAutoconfigWasm() caller would fall
  // back to pure TS silently.
  const sub = await import(`${dist}/core/autoconfigWasm.js`);
  sub.enableAutoconfigWasm();
  const backend = slot("autoconfig");
  assert.equal(typeof backend.assembleStrongIdUnion, "function");
  assert.equal(typeof backend.finalizeStrongIdUnion, "function");
  const passes = backend.assembleStrongIdUnion([
    { name: "member_id", colType: "identifier", nullRate: 0.5, cardinalityRatio: 0.5 },
    { name: "email", colType: "email", nullRate: 0.5, cardinalityRatio: 0.5 },
  ]);
  assert.deepEqual(passes.map((p) => p.fields), [["member_id"], ["email"]]);
  const out = backend.finalizeStrongIdUnion(passes, 0.97, [true, true], 1000);
  assert.equal(out.strategy, "multi_pass");
  sub.disableAutoconfigWasm();
});

test("behavioral: the batteries default classifies columns through the autoconfig core (M2)", async () => {
  // AC-1: `goldenmatch` registers autoconfig-core, so profileRows / auto-config
  // classify with classify_columns (Python's classifier). Count the kernel calls
  // and check the answer against the lean core's pure-TS port.
  globalThis[slotKey("autoconfig")] = null;
  await import(`${dist}/index.js?autoconfig=${Date.now()}`);
  const core = await import(`${dist}/core/index.js`);
  const real = slot("autoconfig");
  assert.notEqual(real, null, "the batteries entry did not register autoconfig");
  let calls = 0;
  globalThis[slotKey("autoconfig")] = {
    ...real,
    classifyColumns: (cols) => {
      calls += 1;
      return real.classifyColumns(cols);
    },
  };
  const rows = Array.from({ length: 40 }, (_, i) => ({
    email: `user${i}@example.com`,
    abstract: `A long free-text abstract number ${i} that runs well past fifty bytes of text.`,
    birth_year: String(1950 + (i % 40)),
  }));
  try {
    const viaKernel = core.profileRows(rows).columns.map((p) => [p.name, p.inferredType, p.confidence]);
    assert.equal(calls, 1, "profileRows did not route classification to the autoconfig core");
    assert.deepEqual(viaKernel.map((c) => c[1]), ["email", "description", "year"]);
    globalThis[slotKey("autoconfig")] = null;
    const viaPureTs = core.profileRows(rows).columns.map((p) => [p.name, p.inferredType, p.confidence]);
    assert.deepEqual(viaKernel, viaPureTs, "kernel and pure-TS port disagree");
  } finally {
    globalThis[slotKey("autoconfig")] = null;
  }
});

test("behavioral: the batteries entry and goldenmatch/core share one scorer slot", async () => {
  const batteries = await import(`${dist}/index.js`);
  const core = await import(`${dist}/core/index.js`);
  let calls = 0;
  const fake = {
    scoreMatrix(values) {
      calls += 1;
      return new Float64Array(values.length * values.length).fill(0.5);
    },
  };
  globalThis[slotKey("scorer")] = fake;
  try {
    core.scoreMatrix(["a", "b"], "jaro_winkler");
    batteries.scoreMatrix(["a", "b"], "jaro_winkler");
    assert.equal(calls, 2, "a bundle ignored the shared scorer slot");
  } finally {
    batteries.disableWasm();
  }
  assert.equal(slot("scorer"), null, "disableWasm() from one bundle did not clear the shared slot");
});

test("behavioral: the batteries default scores through the inlined kernel, same result as pure-TS", async () => {
  const sub = await import(`${dist}/core/scoreWasm.js`);
  const core = await import(`${dist}/core/index.js`);
  const values = ["Jonathan Smith", "Jonathon Smyth", "Smith, John", "William Bill"];
  globalThis[slotKey("scorer")] = null;
  const pureTs = core.scoreMatrix(values, "jaro_winkler");
  sub.enableScoreWasm();
  const real = slot("scorer");
  let calls = 0;
  globalThis[slotKey("scorer")] = {
    scoreMatrix: (...args) => {
      calls += 1;
      return real.scoreMatrix(...args);
    },
  };
  try {
    const viaKernel = core.scoreMatrix(values, "jaro_winkler");
    assert.equal(calls, 1, "core did not route scoreMatrix to the inlined kernel");
    for (let i = 0; i < values.length; i++) {
      for (let j = 0; j < values.length; j++) {
        assert.ok(
          Math.abs(viaKernel[i][j] - pureTs[i][j]) < 1e-4,
          `jaro_winkler(${values[i]}, ${values[j]}): kernel ${viaKernel[i][j]} vs pure-TS ${pureTs[i][j]}`,
        );
      }
    }
  } finally {
    sub.disableScoreWasm();
  }
});

// AC-4: the batteries entry's score-wasm backend carries transforms-core's
// refdata transforms, so legal_form_strip / address_normalize reach the kernel
// from npm, not only from src.
// (Earlier tests disable the slot, and index.js may already be cached, so
// register through the subpath the batteries entry calls.)
test("scorer: the score-wasm backend exposes refdataTransformBatch", async () => {
  const m = await import(`${dist}/core/scoreWasm.js`);
  m.enableScoreWasm();
  const b = slot("scorer");
  assert.notEqual(b, null);
  assert.equal(typeof b.refdataTransformBatch, "function");
  assert.deepEqual(b.refdataTransformBatch(["Acme Widgets, Inc."], "legal_form_strip"), ["Acme Widgets"]);
  m.disableScoreWasm();
});
