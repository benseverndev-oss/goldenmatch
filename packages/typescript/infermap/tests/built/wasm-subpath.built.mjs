// wasm-subpath.built.mjs — can a library user actually turn the infermap WASM
// kernels on, from the BUILT package?
//
// Run with `pnpm --filter infermap run test:dist` AFTER `pnpm build`. Deliberately
// not a vitest `*.test.ts`: vitest runs against `src/` (one module graph), where a
// missing `exports` entry or a per-bundle registry copy cannot show up.
//
// The bug it guards: the README told users to
// `import { enableInfermapWasm } from "infermap/core/wasm"`, but package.json had
// no such export (and tsup no such entry), so outside the MCP server (which
// enables wasm from inside its own bundle) nobody could reach any infermap
// kernel, the Hungarian solver included. Every import below goes through the
// package's own `exports` map (a package self-reference), the same resolution a
// consumer's `import "infermap/core/wasm"` takes.
//
// The kernel legs need the built artifact (dist/core/wasm/artifacts/). Without it
// they skip, unless INFERMAP_WASM_REQUIRED=1 (set by the `infermap_wasm` CI lane,
// which builds the artifact first), where a missing artifact is a failure.
import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const require = createRequire(import.meta.url);
const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../../dist");
const ARTIFACT = `${dist}/core/wasm/artifacts/infermap_wasm_bg.wasm`;
const HAVE_ARTIFACT = existsSync(ARTIFACT);
const REQUIRED = process.env.INFERMAP_WASM_REQUIRED === "1";

// Must match createBackendRegistry("infermap.mapping.v2") in src/core/wasm/backend.ts.
const SLOT = Symbol.for("goldenmatch-wasm-runtime:infermap.mapping.v2");
const slot = () => globalThis[SLOT] ?? null;

const SRC = { records: [{ email: "a@b.co", first_name: "Ann", zip: "12345" }] };
const TGT = { records: [{ email_address: "c@d.co", fname: "Bo", postal_code: "54321" }] };
const SCORES = [
  [0.9, 0.9, 0.1],
  [0.9, 0.9, 0.1],
  [0.1, 0.1, 0.8],
];

/** Wrap every backend method so each kernel crossing is counted. */
function counting(real) {
  const calls = {};
  const be = {};
  for (const [k, fn] of Object.entries(real)) {
    calls[k] = 0;
    be[k] = (...args) => {
      calls[k]++;
      return fn(...args);
    };
  }
  return { be, calls };
}

// Decisions + rounded confidence. The raw per-scorer breakdown is not compared:
// the Jaro-Winkler kernel and the pure port differ in the last ulp.
const decided = (r) => r.mappings.map((m) => [m.source, m.target, m.confidence]);

const kernelLeg = HAVE_ARTIFACT || REQUIRED ? test : test.skip;

test("infermap/core/wasm resolves through the exports map (ESM + CJS)", async () => {
  const esm = await import("infermap/core/wasm");
  const cjs = require("infermap/core/wasm");
  for (const m of [esm, cjs]) {
    assert.equal(typeof m.enableInfermapWasm, "function");
    assert.equal(typeof m.disableInfermapWasm, "function");
  }
});

test("disable from the subpath clears the slot infermap/core reads", async () => {
  // A fake backend proves the CROSS-BUNDLE wiring with no artifact: the core
  // bundle must route linearSumAssignment to whatever the subpath bundle's
  // registry holds. The fake returns the (optimal) diagonal.
  const { linearSumAssignment } = await import("infermap/core");
  const { disableInfermapWasm } = await import("infermap/core/wasm");
  let n = 0;
  globalThis[SLOT] = {
    linearSumAssignment(_cost, rows) {
      n++;
      return Uint32Array.from({ length: 2 * rows }, (_, i) => i >> 1);
    },
  };
  const got = linearSumAssignment([
    [0.1, 0.9],
    [0.9, 0.1],
  ]);
  assert.equal(n, 1, "infermap/core did not read the shared backend slot");
  assert.deepEqual(
    got.map((p) => [p.row, p.col]),
    [
      [0, 0],
      [1, 1],
    ],
  );
  disableInfermapWasm();
  assert.equal(slot(), null);
  linearSumAssignment([[0.5]]);
  assert.equal(n, 1, "disableInfermapWasm() left the backend registered");
  require("infermap/core/wasm").disableInfermapWasm();
});

kernelLeg("ESM: enableInfermapWasm() makes linearSumAssignment and map() reach the kernel", async () => {
  assert.ok(HAVE_ARTIFACT, `INFERMAP_WASM_REQUIRED=1 but ${ARTIFACT} is missing`);
  const { enableInfermapWasm, disableInfermapWasm } = await import("infermap/core/wasm");
  const { linearSumAssignment, optimalAssign, map } = await import("infermap");
  disableInfermapWasm();
  const pureAssign = optimalAssign(SCORES, 0.2);
  const pureMap = map(SRC, TGT);

  assert.equal(await enableInfermapWasm({ require: true }), true);
  const { be, calls } = counting(slot());
  globalThis[SLOT] = be;
  assert.deepEqual(
    linearSumAssignment([
      [0.1, 0.9],
      [0.9, 0.1],
    ]).map((p) => [p.row, p.col]),
    [
      [0, 0],
      [1, 1],
    ],
  );
  assert.equal(calls.linearSumAssignment, 1);
  assert.deepEqual(optimalAssign(SCORES, 0.2), pureAssign);
  assert.equal(calls.linearSumAssignment, 2);
  const routed = map(SRC, TGT);
  assert.equal(calls.linearSumAssignment, 3, "map() did not reach the Hungarian kernel");
  assert.ok(calls.exactScore > 0, "map() did not reach the scorer kernels");
  assert.deepEqual(decided(routed), decided(pureMap));
  disableInfermapWasm();
  assert.equal(slot(), null);
});

kernelLeg("CJS: enableInfermapWasm() makes map() reach the kernel", async () => {
  assert.ok(HAVE_ARTIFACT, `INFERMAP_WASM_REQUIRED=1 but ${ARTIFACT} is missing`);
  const { enableInfermapWasm, disableInfermapWasm } = require("infermap/core/wasm");
  const { map } = require("infermap");
  disableInfermapWasm();
  const pure = map(SRC, TGT);
  assert.equal(await enableInfermapWasm({ require: true }), true);
  const { be, calls } = counting(slot());
  globalThis[SLOT] = be;
  const routed = map(SRC, TGT);
  assert.equal(calls.linearSumAssignment, 1, "map() did not reach the Hungarian kernel");
  assert.deepEqual(decided(routed), decided(pure));
  disableInfermapWasm();
});

kernelLeg("every bundle that loads the artifact has it beside it", () => {
  // `./artifacts/` resolves next to each bundle (one per tsup entry), so a
  // bundle with no copy beside it silently falls back to pure TS. This is how
  // the `infermap-mcp` bin ran pure TS from dist while the MCP docs said wasm.
  const readers = readdirSync(dist, { recursive: true })
    .filter((f) => /\.(c?js)$/.test(f) && !f.includes("artifacts"))
    .filter((f) => readFileSync(`${dist}/${f}`, "utf8").includes("./artifacts/infermap_wasm_bg.wasm"));
  assert.ok(readers.includes("core/wasm/index.js"), `unexpected readers: ${readers}`);
  for (const f of readers) {
    const dir = dirname(`${dist}/${f}`);
    assert.ok(existsSync(`${dir}/artifacts/infermap_wasm_bg.wasm`), `${f}: no wasm beside it`);
    assert.ok(existsSync(`${dir}/artifacts/infermap_wasm.js`), `${f}: no glue beside it`);
  }
});
