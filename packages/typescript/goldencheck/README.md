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
| `goldencheck` | The core API (edge-safe; same as `goldencheck/core`) |
| `goldencheck/core` | The engine: scanning, fixes, diffs, referential checks, config validation, reporters |
| `goldencheck/core/wasm` | Opt-in WebAssembly kernels from goldencheck-core (functional dependencies, composite keys, Benford, near-duplicates, freshness, sequence gaps, age vs DOB, correlation, denial-constraint evidence); `enableGoldencheckWasm()` routes the checks onto them |
| `goldencheck/node` | The core plus Node-only pieces: file and database readers, directory watcher, scan history, MCP and A2A servers, TUI |

Binaries: `goldencheck-js` (CLI) and `goldencheck-mcp` (MCP server).

## Docs

- Full docs: https://docs.bensevern.dev/docs/goldencheck
- For agents: `node_modules/goldencheck/llms.txt` ships inside the package
- Source and issues: https://github.com/benseverndev-oss/goldenmatch

Part of the Golden Suite. License: MIT.
