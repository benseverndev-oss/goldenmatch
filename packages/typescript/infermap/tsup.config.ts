import { defineConfig } from "tsup";
import type { Plugin } from "esbuild";

// The embedded infermap-core wasm (src/core/_wasm/infermapWasmBytes.ts, ~1.5 MB
// of base64) must ship ONCE. With `splitting: false` every entry that reaches
// src/core/wasm/embedded.ts (index, core/wasm/index, the MCP server, the CLI)
// would inline its own copy, in ESM and CJS: eight copies. Instead every bundle
// imports a placeholder specifier, and scripts/trim_dist.mjs writes the bytes to
// dist/core/wasm/infermap_wasm_bytes.cjs and points each bundle at it with the
// right relative path (a CJS module, so ESM `import` and CJS `require` share it).
export const WASM_BYTES_SENTINEL = "__infermap_embedded_wasm_bytes__";
const embeddedBytesOnce: Plugin = {
  name: "embedded-wasm-bytes-once",
  setup(build) {
    build.onResolve({ filter: /[\\/]_wasm[\\/]infermapWasmBytes\.js$/ }, () => ({
      path: WASM_BYTES_SENTINEL,
      external: true,
    }));
  },
};

export default defineConfig({
  entry: {
    index: "src/index.ts",
    "core/index": "src/core/index.ts",
    // Public opt-in WASM subpath (`infermap/core/wasm`). Its backend registry is a
    // globalThis slot (goldenmatch-wasm-runtime createBackendRegistry), so the
    // copy bundled here is the one `infermap/core` reads; tests/built proves it.
    "core/wasm/index": "src/core/wasm/index.ts",
    "node/index": "src/node/index.ts",
    "node/mcp/server": "src/node/mcp/server.ts",
    cli: "src/cli.ts",
  },
  format: ["esm", "cjs"],
  // `resolve` must name the PACKAGE, not the subpath specifier — it rolls the
  // referenced .d.ts into ours so the published types don't point at
  // `goldenmatch`, which is only a devDependency here.
  dts: { resolve: ["goldenmatch-wasm-runtime", "goldenmatch"] },
  sourcemap: true,
  clean: true,
  target: "node20",
  splitting: false,
  treeshake: true,
  publicDir: false,
  onSuccess: "node scripts/trim_dist.mjs",
  esbuildPlugins: [embeddedBytesOnce],
  // Inline the tiny WASM plumbing so it's not a published runtime dep. Same for
  // the goldenmatch edit-distance leaf (`goldenmatch/core/string-distance`):
  // infermap single-sources those primitives rather than vendoring a second
  // copy, but goldenmatch stays a devDependency — the leaf has zero imports, so
  // inlining it costs ~150 lines, not the goldenmatch package.
  noExternal: ["goldenmatch-wasm-runtime", "goldenmatch"],
});
