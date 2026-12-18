import { defineConfig } from "tsup";
import type { Plugin } from "esbuild";

// The batteries entry (src/index.ts) re-exports `core/index` and registers the
// fs / cluster / score kernels. With `splitting: false` esbuild would INLINE all
// of them, so dist/index.{js,cjs} carried a full second copy of the core bundle
// plus every default kernel's base64 (~2.5 MB) that dist/core/* already ships.
// Keep those imports as runtime imports of the sibling dist files instead: the
// kernel registries are process-wide slots (src/core/kernelSlot.ts), so state is
// shared across bundles either way. Only imports FROM src/index.ts are rewritten.
const BATTERIES_SIBLINGS = /^\.\/core\/(index|fsScore|clusterWasm|scoreWasm|identityWasm|survivorshipWasm|graphWasm|fingerprintWasm|suggestWasm|autoconfigWasm)\.js$/;
const batteriesSiblings: Plugin = {
  name: "batteries-siblings",
  setup(build) {
    build.onResolve({ filter: BATTERIES_SIBLINGS }, (args) => {
      if (!/[\\/]src[\\/]index\.ts$/.test(args.importer)) return undefined;
      // tsup runs this hook as esm for both formats, so the cjs bundle comes out
      // requiring the .js files; scripts/trim_dist.mjs points it at .cjs.
      return { path: args.path, external: true };
    });
  },
};

export default defineConfig({
  entry: {
    index: "src/index.ts",
    "core/index": "src/core/index.ts",
    // Opt-in entry: the shared autoconfig wasm core. Carries the inlined wasm
    // (~1.7 MB base64), so it's a separate subpath — consumers pay that cost
    // only when they import `goldenmatch/core/autoconfig-wasm`.
    "core/autoconfigWasm": "src/core/autoconfigWasm.ts",
    // The suggest-wasm healer core (~220 KB inlined base64). The batteries entry
    // registers it; this subpath (`goldenmatch/core/suggest-wasm`) is the
    // lean-core opt-in.
    "core/suggestWasm": "src/core/suggestWasm.ts",
    // Opt-in entry: the documents-core kernels (schema/parse/prompt/normalize)
    // compiled to wasm, so JS/TS shares ONE document-ingest kernel with Python.
    // Carries the inlined wasm base64; a separate subpath
    // (`goldenmatch/core/documents-wasm`), out of the default core graph.
    "core/documentsWasm": "src/core/documentsWasm.ts",
    "core/perceptualWasm": "src/core/perceptualWasm.ts",
    // Opt-in entry: the native HNSW ANN kernel (goldenhnsw) compiled to wasm.
    // Carries the inlined wasm (~62 KB base64) as a separate subpath, so the
    // default bundle stays lean; consumers pay it only when they import
    // `goldenmatch/core/hnsw-wasm`.
    "core/hnswWasm": "src/core/hnswWasm.ts",
    // Opt-in entry: the sketch (MinHash + LSH) kernel compiled to wasm, so the
    // MinHash-LSH blocker runs the shared sketch-core. ~65 KB inlined base64 as
    // a separate subpath (`goldenmatch/core/sketch-wasm`), out of the default
    // core bundle.
    "core/sketchWasm": "src/core/sketchWasm.ts",
    // The graph-core connected-components kernel compiled to wasm, so the
    // clustering step runs the shared core. ~37 KB inlined base64. The batteries
    // entry registers it; this subpath (`goldenmatch/core/graph-wasm`) is the
    // lean-core opt-in.
    "core/graphWasm": "src/core/graphWasm.ts",
    // Opt-in entry: the cluster-core MST-split + confidence kernels compiled to
    // wasm, so `splitOversizedCluster` / `computeClusterConfidence` run the
    // shared core. ~40 KB inlined base64 as a separate subpath
    // (`goldenmatch/core/cluster-wasm`), out of the default core bundle.
    "core/clusterWasm": "src/core/clusterWasm.ts",
    // The identity-core resolve-cluster decision compiled to wasm: the only
    // create / absorb / merge rule `resolveClusters` has (no TS copy). The
    // batteries entry registers it; this subpath (`goldenmatch/core/identity-wasm`)
    // is how lean-core callers enable it. ~100 KB inlined base64.
    "core/identityWasm": "src/core/identityWasm.ts",
    // survivorship-core compiled to wasm: mergeField's strategies, the same
    // decide::decide as Python merge_field and native golden_fused. The
    // batteries entry registers it; this subpath
    // (`goldenmatch/core/survivorship-wasm`) is the lean-core opt-in. ~57 KB
    // inlined base64.
    "core/survivorshipWasm": "src/core/survivorshipWasm.ts",
    // The score-core string-similarity kernel compiled to wasm (the `scoreMatrix`
    // backend). The batteries entry registers it by default; this subpath
    // (`goldenmatch/core/score-wasm`) is the lean-core opt-in. ~1.97 MB inlined
    // base64, out of the default core bundle.
    "core/scoreWasm": "src/core/scoreWasm.ts",
    // The fingerprint-core canonical record-hash kernel compiled to wasm, so
    // `recordFingerprint` runs the shared core. ~155 KB inlined base64. The
    // batteries entry registers it; this subpath
    // (`goldenmatch/core/fingerprint-wasm`) is the lean-core opt-in.
    "core/fingerprintWasm": "src/core/fingerprintWasm.ts",
    // Opt-in entry: the in-house embedder (goldenembed-core) compiled to wasm, so
    // char-n-gram featurize + the projection head run at the edge (closes P10 —
    // the `ort`-linked native runtime can't compile to wasm). ~80 KB inlined
    // base64 as a separate subpath (`goldenmatch/core/goldenembed-wasm`).
    "core/goldenembedWasm": "src/core/goldenembedWasm.ts",
    // Opt-in entry: the Fellegi-Sunter block-scoring kernel (fs-core) compiled to
    // wasm, so the FS scoring path runs the SAME kernel as the Python native
    // wheel. ~187 KB inlined base64 as a separate subpath
    // (`goldenmatch/core/fs-wasm`), out of the default core bundle.
    "core/fsWasm": "src/core/fsWasm.ts",
    // Opt-in entry: the structural key-integrity certifier (key-integrity-core)
    // compiled to wasm, so `certifyKeyIntegrity`'s group-by uniqueness + fan-out
    // reduction runs the SAME kernel as the Python reference. ~75 KB inlined
    // base64 as a separate subpath (`goldenmatch/core/key-integrity-wasm`), out of
    // the default core bundle.
    "core/keyIntegrityWasm": "src/core/keyIntegrityWasm.ts",
    // Opt-in entry: the FS block-scoring REROUTE adapter — builds the kernel
    // inputs from (rows, matchkey, EMResult) and registers the fs-wasm backend
    // (`enableFsWasmScoring()`), so the probabilistic pipeline runs the shared
    // fs-core kernel. Imports `fsWasm` (the inlined ~187 KB wasm), so it stays a
    // separate subpath (`goldenmatch/core/fs-scoring`), out of the default core
    // bundle.
    "core/fsScore": "src/core/fsScore.ts",
    // The zero-import edit-distance leaf (jaro / jaroWinkler / levenshtein* /
    // damerauLevenshtein*). Also re-exported from `core/index`, so this subpath
    // adds nothing for normal consumers — it exists so a SIBLING package can
    // single-source these primitives without pulling `core/scorer.ts`'s
    // reference-data tables and WASM registry (single-kernel-collapse R5).
    "core/stringDistance": "src/core/stringDistance.ts",
    "node/index": "src/node/index.ts",
    "node/mcp/server": "src/node/mcp/server.ts",
    "node/a2a/server": "src/node/a2a/server.ts",
    cli: "src/cli.ts",
    // Separate entry so piscina can load it at runtime from disk.
    "node/backends/score-worker": "src/node/backends/score-worker.ts",
  },
  format: ["esm", "cjs"],
  // resolve: roll the bundled goldenmatch-wasm-runtime types up INTO our .d.ts
  // (noExternal inlines the JS, but tsup keeps a bare `import ... from
  // 'goldenmatch-wasm-runtime'` in the dts otherwise — unresolvable for a
  // downstream TS consumer now that the package is a devDependency).
  dts: { resolve: ["goldenmatch-wasm-runtime"] },
  sourcemap: true,
  clean: true,
  target: "node20",
  splitting: false,
  treeshake: true,
  loader: { ".wasm": "copy" },
  onSuccess: "node scripts/copy_wasm_artifact.mjs && node scripts/trim_dist.mjs",
  esbuildPlugins: [batteriesSiblings],
  // Inline the tiny internal WASM plumbing (loader / enable-skeleton / registry)
  // so it is NOT a published runtime dep — it is not on npm and consumers never
  // import it directly. This bundles ONLY the plumbing; the wasm-bindgen glue
  // (score_wasm.js) and the .wasm artifact stay external (see `external`).
  noExternal: ["goldenmatch-wasm-runtime"],
  external: [
    // The opt-in WASM glue is loaded at RUNTIME (dynamic import inside
    // enableWasm) and is absent in a default checkout. Mark it external so
    // esbuild never tries to resolve `./artifacts/score_wasm.js` at build time
    // (that would warn on every normal build); it stays a runtime sibling load.
    /score_wasm\.js$/,
    "hnswlib-node",
    "@huggingface/transformers",
    "piscina",
    "ink",
    "ink-table",
    "ink-select-input",
    "ink-text-input",
    "ink-spinner",
    "ink-gradient",
    "react",
    "pg",
    "@duckdb/node-api",
    "snowflake-sdk",
    "@google-cloud/bigquery",
    "@databricks/sql",
    "yaml",
  ],
});
