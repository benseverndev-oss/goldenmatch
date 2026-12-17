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
| `goldenflow` | The core API, with the Rust `goldenflow-core` kernels (compiled to wasm, embedded) switched on at import |
| `goldenflow/core` | The engine: transforms, profiling, diffs, streaming, config learning, schema mapping, domain packs. Pure TypeScript, no wasm unless you call `await enableWasm()` |
| `goldenflow/node` | The core plus Node-only pieces: file, S3, GCS and database connectors, run history, watcher, scheduler, MCP server |

Binaries: `goldenflow-js` (CLI) and `goldenflow-mcp` (MCP server).

## Rust kernels by default

Importing `goldenflow` routes the kernel-backed transforms (dates,
`phone_digits`, soundex and double metaphone, identifiers, names, email, URL,
address, text cleanup, numeric, categorical) and zero-config type inference to
`goldenflow-core`, the same Rust code the Python package runs. The wasm is
embedded in the package and compiles on the first transform (a few ms, once);
there is no enable call. Output is identical to the pure-TypeScript path, which
stays as the tested fallback.

- Want the smaller, wasm-free bundle (or on Cloudflare Workers, which ban
  runtime wasm compilation)? Import from `goldenflow/core`.
- On `goldenflow` but want pure TypeScript? Call `disableWasm()` once at startup.
- `goldenflow/node`, the CLI and the MCP server do not register the kernel on
  their own; import `goldenflow` as well, or `await enableWasm()`.

## Docs

- Full docs: https://docs.bensevern.dev/docs/goldenflow
- For agents: `node_modules/goldenflow/llms.txt` ships inside the package
- Source and issues: https://github.com/benseverndev-oss/goldenmatch

Part of the Golden Suite. License: MIT.
