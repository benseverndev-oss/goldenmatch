import { defineConfig } from "tsup";
import type { Plugin } from "esbuild";

// The batteries entry (src/index.ts) imports core/index and the embedded kernel
// as RUNTIME imports of their own dist bundles instead of inlining a second copy
// (the kernel is ~268 KB of base64). Only for imports made BY src/index.ts; every
// other entry bundles normally. scripts/trim_dist.mjs then points dist/index.cjs
// at the .cjs siblings. Same as goldenmatch's / goldenpipe's tsup config.
const BATTERIES_SIBLINGS = /^\.\/core\/(index|goldencheckWasm)\.js$/;
const batteriesSiblings: Plugin = {
  name: "batteries-siblings",
  setup(build) {
    build.onResolve({ filter: BATTERIES_SIBLINGS }, (args) => {
      if (!/[\\/]src[\\/]index\.ts$/.test(args.importer)) return undefined;
      return { path: args.path, external: true };
    });
  },
};

export default defineConfig({
  entry: {
    index: "src/index.ts",
    "core/index": "src/core/index.ts",
    // The goldencheck-core kernels compiled to wasm (~268 KB base64), a
    // separate bundle: the batteries entry imports it and registers it at
    // import; `goldencheck/core` stays wasm-free and opts in via the
    // `goldencheck/core/wasm` subpath + enableGoldencheckWasm().
    "core/goldencheckWasm": "src/core/goldencheckWasm.ts",
    "node/index": "src/node/index.ts",
    "node/mcp/server": "src/node/mcp/server.ts",
    "node/a2a/server": "src/node/a2a/server.ts",
    cli: "src/cli.ts",
  },
  format: ["esm", "cjs"],
  // Inline the private workspace runtime (it is not published): JS via
  // noExternal, types via dts.resolve.
  dts: { resolve: ["goldenmatch-wasm-runtime"] },
  noExternal: ["goldenmatch-wasm-runtime"],
  sourcemap: true,
  clean: true,
  target: "node20",
  splitting: false,
  treeshake: true,
  esbuildPlugins: [batteriesSiblings],
  onSuccess: "node scripts/trim_dist.mjs",
});
