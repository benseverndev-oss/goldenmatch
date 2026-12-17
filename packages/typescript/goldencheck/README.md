# goldencheck (TypeScript)

Data validation that discovers rules from your data, so you don't have to write
them. This is the TypeScript port of the Python
[`goldencheck`](https://pypi.org/project/goldencheck/) library, which is the
reference implementation. Behaviour here is contract-tested against it.

```bash
npm install goldencheck
```

## Entry points

| Import | What it is |
| --- | --- |
| `goldencheck` | Batteries included: the core API, with the goldencheck-core WebAssembly kernels on by default (the same Rust code the Python package runs; output identical to the pure-TS path). The wasm is embedded and compiles on the first check that needs it. `disableGoldencheckWasm()` turns it off |
| `goldencheck/core` | The lean engine, pure TypeScript and wasm-free: scanning, fixes, diffs, referential checks, config validation, reporters. Use it on Cloudflare Workers, which ban runtime wasm compilation |
| `goldencheck/core/wasm` | The goldencheck-core WebAssembly kernels (functional dependencies, composite keys, Benford, near-duplicates, freshness, sequence gaps, age vs DOB, correlation, denial-constraint evidence); `enableGoldencheckWasm()` opts `goldencheck/core` into them |
| `goldencheck/node` | The core plus Node-only pieces: file and database readers, directory watcher, scan history, MCP and A2A servers, TUI |

Binaries: `goldencheck-js` (CLI) and `goldencheck-mcp` (MCP server).

## Docs

- Full docs: https://docs.bensevern.dev/docs/goldencheck
- For agents: `node_modules/goldencheck/llms.txt` ships inside the package
- Source and issues: https://github.com/benseverndev-oss/goldenmatch

Part of the Golden Suite. License: MIT.
