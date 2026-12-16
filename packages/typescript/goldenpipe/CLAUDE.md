# goldenpipe (TypeScript)

npm package `goldenpipe`. Port of the Python sibling at `packages/python/goldenpipe/`. Suite orchestrator: chains `goldencheck` -> `goldenflow` -> `goldenmatch` (the TS siblings under `packages/typescript/`). Currently **v0.1.0** (initial port; v1 scope = the core check->flow->dedupe chain).

## What this composes

Reads the edge-safe cores of the three siblings (confirm exported shapes in their `src/core/index.ts` before changing adapters):

- `goldencheck/core` -> `scanData(new TabularData(rows), opts)` returns `{ findings, profile }`; `profile.columns` are `ColumnProfile[]`. `Finding.severity` is **numeric** (INFO=1/WARNING=2/ERROR=3) — normalized to a string label in the check adapter.
- `goldenflow/core` -> `new TransformEngine(config).transformDf(rows)` returns `{ rows, columns, manifest }`. (NOT `.transform(rows)` / `.data` — the spec's hint was approximate; the real method is `transformDf`.)
- `goldenmatch/core` -> `await dedupe(rows, { config })` returns `{ goldenRecords, clusters, unique, dupes, stats, scoredPairs, config }`. **`dedupe` is async**, so the whole runner + public API is async. Note `goldenRecords` (not `.golden`).

## Layout

- `src/core/**` — edge-safe (NO `node:` imports): `models.ts`, `columnContext.ts`, `decisions.ts`, `engine/{registry,resolver,router,runner,reporter}.ts`, `adapters/{load,check,flow,match,index}.ts`, `pipeline.ts`.
- `src/node/**` — Node-only: `csv.ts` (hand-rolled CSV reader), `run.ts` (`run(source)` file path), `loadConfig.ts` (YAML via optional `yaml` peer dep), `mcp/server.ts` (hand-rolled JSON-RPC 2.0 stdio MCP server, `goldenpipe-mcp` bin), `a2a/server.ts` (node:http A2A agent, port 8250), `api/server.ts` (node:http REST API, port 8000).
- `src/cli.ts` — commander CLI (`run`, `stages`, `validate`, `init`, `mcp-serve`, `agent-serve`, `serve`).

## WASM ships in the npm package (from the release after 0.5.6)

The `goldenpipe-wasm` artifact is gitignored (CI-built), and the release build never
built it, so **every tarball through 0.5.6 carries zero `.wasm`**: `enableWasm()`
returns false for every npm user. Fixed the way goldenflow fixed it:
`scripts/build_wasm.sh` (also the `goldenpipe_wasm` CI lane's build step) +
`build_wasm: true` for `goldenpipe-js` in `.github/release/artifacts.json`, so
`_build-js.yml` builds it before tsup, `scripts/copy_wasm_artifact.mjs` lands it in
`dist/`, and the "WASM is in the tarball" step fails loud if it is dropped. That
artifact serves the async opt-in `enableWasm()` from `goldenpipe/core`.

## Batteries (`.`) routes to goldenpipe-core by default; `./core` stays lean

`src/index.ts` registers `enableEmbeddedWasm()` (`src/core/wasm/embedded.ts`) at
import: base64-embedded wasm, `initSync` on the first kernel call, so there is no
async window. Planner seams, `planPipeline`/`applyScaleHints`/`bandOf` and repair all
route; `disableWasm()` opts out. The bytes are committed under `src/core/_wasm/`
(rebuild: `node scripts/build_embedded_wasm.mjs`; `tests/parity/embedded-default.test.ts`
replays the core vectors through them, so stale bytes fail). The entry imports
`core/index` + `core/wasm/embedded` as sibling dist bundles (tsup
`batteries-siblings` + `scripts/trim_dist.mjs`, as goldenmatch); `test:dist` checks the
built routing. `goldenpipe/node`, the CLI and servers do not register it (goldenmatch
precedent). Wire-shape trap: goldenpipe-core's StageSpec is snake_case and serde
drops unknown keys, so TS specs must be translated (`resolveViaWasm`).

## Static registry, not entry points

Python discovers stages via importlib entry points. The TS port uses a STATIC registry: `buildDefaultRegistry()` in `adapters/index.ts` registers `load` + the three suite stages. Custom stages: `registry.register(stage(...))`.

## Deferred (document, don't silently drop)

- `identity_resolve` stage (GoldenMatch Identity Graph pipeline population) and `infer_schema` stage (InferMap) — not ported.
- MCP / A2A / REST servers: PORTED (v0.2.0). `src/node/mcp/server.ts` exposes the same 4 tools as the Python sibling (`list_stages`, `validate_pipeline`, `run_pipeline`, `explain_pipeline`) over hand-rolled JSON-RPC stdio (no MCP SDK dep), wired to a `goldenpipe-mcp` bin + `goldenpipe-js mcp-serve`. `a2a/server.ts` (4 skills, `agent-serve`) and `api/server.ts` (`/health`, `/stages`, `/validate`, `/run`, `serve`) mirror the Python `a2a/server.py` + `api/server.py`. All three delegate to the MCP tool handler. MCP Streamable-HTTP transport is not ported (stdio only).
- Textual TUI — not ported.
- `severityGate` / `piiRouter` are effectively no-ops vs current GoldenCheck-JS output (no `"critical"` severity, no `"pii_detection"` check). Ported for structural parity only. `rowCountGate` works but is not wired into the default chain.

## Sibling skew artifacts

`golden` <- `goldenRecords`; `scored_pairs` <- `scoredPairs`; `matchkey_used` derived from the built config (JS result carries no resolved matchkey list). The Python `goldencheck.scan` adapter uses `scan_file(path)` (fails the in-memory `run_df` path); the TS adapter scans rows so it succeeds in both `runDf` and `run`.

## Verify (from worktree root)

```bash
pnpm install
pnpm turbo run build --filter=goldenpipe^...   # builds the 3 sibling deps
pnpm turbo run build --filter=goldenpipe
cd packages/typescript/goldenpipe && npx tsc --noEmit && npx vitest run
```

The CLI smoke test (`tests/unit/cli.test.ts`) runs `dist/cli.cjs` via subprocess. It `describe.skipIf`s itself when the CLI isn't built, so the publish workflow (which runs vitest before `pnpm run build`) doesn't fail; it runs wherever the build precedes vitest (local dev, and the regular CI TS lane).

## Parity

`scripts/emit_ts_parity_fixtures.py` (in the Python package) runs `goldenpipe.run` on small CSVs and dumps skew-robust invariants to `tests/fixtures/pipe_parity.json`. The Python siblings must be installed in the uv venv first (`uv pip install -e packages/python/{goldencheck,goldenflow,goldenmatch}`) — they're optional deps of the Python goldenpipe. `tests/parity/pipe-parity.test.ts` asserts status / input_rows / per-stage status sequence / final golden+unique counts. Python `golden_count: null` (no golden records) is normalized to TS `0`.
