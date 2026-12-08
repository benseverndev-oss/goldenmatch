# goldenflow (TypeScript)

Data transformation toolkit: standardize, reshape and normalize messy data
before it reaches your pipeline. This is the TypeScript port of the Python
[`goldenflow`](https://pypi.org/project/goldenflow/) library, which is the
reference implementation. Behaviour here is contract-tested against it.

```bash
npm install goldenflow
```

## Entry points

| Import | What it is |
| --- | --- |
| `goldenflow` | The core API (edge-safe; same as `goldenflow/core`) |
| `goldenflow/core` | The engine: transforms, profiling, diffs, streaming, config learning, schema mapping, domain packs |
| `goldenflow/node` | The core plus Node-only pieces: file, S3, GCS and database connectors, run history, watcher, scheduler, MCP server |

Binaries: `goldenflow-js` (CLI) and `goldenflow-mcp` (MCP server).

## Docs

- Full docs: https://docs.bensevern.dev/docs/goldenflow
- For agents: `node_modules/goldenflow/llms.txt` ships inside the package
- Source and issues: https://github.com/benseverndev-oss/goldenmatch

Part of the Golden Suite. License: MIT.
