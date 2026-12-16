// Copy the built WASM artifact from src into every dist directory whose bundle
// resolves `new URL('./artifacts/infermap_wasm_bg.wasm', import.meta.url)`.
// tsup builds each entry as its own bundle (`splitting: false`), so the loader is
// inlined into every entry that reaches enableInfermapWasm(), and `./artifacts/`
// resolves next to THAT bundle:
//   dist/core/wasm/index.{js,cjs}   the public `infermap/core/wasm` subpath
//   dist/node/mcp/server.{js,cjs}   the `infermap-mcp` bin
//   dist/cli.{js,cjs}               `infermap mcp` (the server is inlined)
// tests/built/wasm-subpath.built.mjs fails if a bundle references the artifact
// with no copy beside it. No-op (warns) when the artifact is absent.
import { cp, mkdir, access } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const src = join(here, "..", "src", "core", "wasm", "artifacts");
const files = ["infermap_wasm_bg.wasm", "infermap_wasm.js"];
const dsts = [
  join(here, "..", "dist", "core", "wasm", "artifacts"),
  join(here, "..", "dist", "node", "mcp", "artifacts"),
  join(here, "..", "dist", "artifacts"),
];

try {
  await access(join(src, files[0]));
} catch {
  console.warn("[copy_wasm_artifact] no WASM artifact in src — skipping (pure-TS default).");
  process.exit(0);
}
for (const dst of dsts) {
  await mkdir(dst, { recursive: true });
  for (const f of files) await cp(join(src, f), join(dst, f));
}
console.log("[copy_wasm_artifact] copied", files.join(", "), "to", dsts.length, "dist locations");
