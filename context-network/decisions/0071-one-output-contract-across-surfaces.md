# 0071 — One output contract across surfaces, owned by a data catalog

**Status:** accepted (2026-12-14, Ben) • **Conforms to:** [0047](0047-one-product-two-engines-architecture.md) §3 (spec + conformance; "stable JSON shapes" and "cross-surface API manifests" are named conformance artifacts)

## Context
GoldenMatch reports a run on six surfaces: the Python API, the Python CLI, the
Python MCP server, the TypeScript API, the TypeScript CLI and the TypeScript MCP
server. Each one writes its own text, so they already disagree on the same result.
For a dedupe of 4,000 records into 312 entities, the Python CLI prints
`Dedupe complete. 4000 records -> 312 entities (312 duplicate groups).` and the
TypeScript CLI prints `Dedupe complete: 4000 records -> 312 clusters (… match rate)`.

What reaches a user is also not chosen; it happens by accident. The Python package has 246
`logger.warning` calls in 80 files, and with no logging configured Python prints
every one of them to stderr. A clean zero-config run printed 16 lines of stderr,
mostly internal state (`iter=v0, stop_reason=BUDGET_ITERATIONS,
failing_subprofile=cluster`). `--quiet` left them in place. There is no
machine-readable output, so agents scrape Rich tables.

## Decision
1. **A data catalog owns the output contract.** One file,
   `packages/python/goldenmatch/goldenmatch/output/contract/catalog.json`, holds:
   - the run-summary schema;
   - every user-facing notice and error, each with a stable code, a template and a fix;
   - the exit codes.
   Wording and structure change only there.
2. **One file, no copies.** The Python package ships it as package data, so the same
   path works from a checkout, an editable install and a wheel. The TypeScript
   package imports the same file, and tsup inlines it into the bundle, so it is edge-safe.
   No generated copy is committed (0070's rule): nothing can drift, so nothing has to be
   gated for drift.
3. **Renderers are thin, conformance-tested consumers.** Each language has a small
   renderer: summary → text and summary → JSON. Both must reproduce shared
   fixtures at the **Exact** level, excluding volatile fields (timings, absolute
   paths, version). No Rust kernel: the semantics live in the catalog's data, the
   renderers carry no decisions, and there is no performance motivation (0047 §6).
4. **What reaches the user is chosen in one place.** Only catalog notices print at the
   default level. Every other log record stays on the library's loggers, which carry
   a `NullHandler`, so it is silent unless the application configures logging or
   the CLI runs with `--verbose`.
5. **Machine output is a versioned schema** (`goldenmatch.run-summary/v1`). Adding a
   field is compatible. Removing or renaming one bumps the version.

## Consequences
- Message text changes once, in the catalog, and all six surfaces follow.
- Anyone parsing today's stderr breaks (accepted: `--json` is the supported
  machine interface from now on).
- A new user-facing message means a catalog entry. A plain `logger.warning`
  remains fine for diagnostics, but it no longer reaches users by default.
- The TypeScript build depends on a file outside its package directory, so turbo's
  inputs and the CI path filter for the TypeScript lane must list it.
