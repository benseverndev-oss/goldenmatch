#!/usr/bin/env node
/**
 * bench_domain_extract.mjs — whole-path cost of `extractDomainFeatures` on
 * score-core's kernel (score-wasm) against the pure-TS port.
 *
 * Each sample is a FRESH process timing one call end to end over rows (text
 * read, NUL-join, the kernel or the per-row port, split back, attach the `__`
 * columns). Rows tile the Python-emitted corpus in
 * `tests/parity/fixtures/domain-extract/domain_extract.json`. The `wasm` arm's
 * timed call includes the one-time wasm compile, as a cold first run does;
 * `--warm` runs one 1-row call first, the case in a batteries `dedupe()` where
 * scoring has already compiled score-wasm. Reports medians and checks every
 * sample produced the same digest.
 *
 *   pnpm --filter goldenmatch build
 *   node scripts/bench_domain_extract.mjs [--runs 5] [--rows 10000,100000] [--warm]
 */
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const argv = process.argv.slice(2);
const opt = (name, dflt) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 ? argv[i + 1] : dflt;
};
const PLANS = {
  electronics: { name: "product", textColumns: ["title"], subdomain: "electronics" },
  software: { name: "product", textColumns: ["title"], subdomain: "software" },
  bibliographic: { name: "bibliographic", textColumns: ["title"] },
};

if (argv[0] === "--child") {
  const [, mode, kind, n, warm] = argv;
  const dist = resolve(here, "../dist");
  const core = await import(pathToFileURL(`${dist}/core/index.js`).href);
  const sw = await import(pathToFileURL(`${dist}/core/scoreWasm.js`).href);
  if (mode === "wasm") sw.enableScoreWasm();
  else sw.disableScoreWasm();
  const V = JSON.parse(
    readFileSync(resolve(here, "../tests/parity/fixtures/domain-extract/domain_extract.json"), "utf8"),
  );
  const texts = V.texts.map((r) => r.text);
  const rows = Array.from({ length: Number(n) }, (_, i) => ({ __row_id__: i, title: texts[i % texts.length] }));
  if (warm === "1") core.extractDomainFeatures([{ __row_id__: 0, title: texts[0] }], PLANS[kind]);
  const t0 = performance.now();
  const r = core.extractDomainFeatures(rows, PLANS[kind]);
  const wall = (performance.now() - t0) / 1000;
  const h = createHash("sha256");
  for (const c of r.extractedColumns) h.update(c + JSON.stringify(r.rows.map((x) => x[c])));
  h.update(JSON.stringify(r.lowConfidenceIds));
  process.stdout.write(JSON.stringify({ wall, digest: h.digest("hex") }));
  process.exit(0);
}

const runs = Number(opt("runs", "5"));
const sizes = opt("rows", "10000,100000").split(",").map(Number);
const warm = argv.includes("--warm") ? "1" : "0";
const median = (xs) => [...xs].sort((a, b) => a - b)[Math.floor(xs.length / 2)];
for (const kind of Object.keys(PLANS)) {
  for (const n of sizes) {
    const res = { ts: [], wasm: [] };
    for (let i = 0; i < runs; i++) {
      for (const mode of ["ts", "wasm"]) {
        const out = execFileSync(process.execPath, [fileURLToPath(import.meta.url), "--child", mode, kind, String(n), warm]);
        res[mode].push(JSON.parse(out.toString()));
      }
    }
    const digests = new Set([...res.ts, ...res.wasm].map((r) => r.digest));
    const ts = median(res.ts.map((r) => r.wall));
    const wasm = median(res.wasm.map((r) => r.wall));
    console.log(
      `${kind.padEnd(14)} ${warm === "1" ? "warm" : "cold"} rows=${String(n).padStart(7)} ts=${ts.toFixed(3)}s wasm=${wasm.toFixed(3)}s ` +
        `speedup=${(ts / wasm).toFixed(2)}x identical=${digests.size === 1}`,
    );
  }
}
