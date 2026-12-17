# Changelog

## Unreleased

## [0.9.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldensuite-mcp-v0.8.0...goldensuite-mcp-v0.9.0) (2026-12-17)


### Features

* **ts:** mergeField decides survivorship in survivorship-core ([#3452](https://github.com/benseverndev-oss/goldenmatch/issues/3452)) ([787d580](https://github.com/benseverndev-oss/goldenmatch/commit/787d580869cf15a9959cc3b8657ee7c42d0a334c))


### Performance

* **goldenmatch:** trim the golden_fused wrapper (D3 option A) ([#3495](https://github.com/benseverndev-oss/goldenmatch/issues/3495)) ([f495fee](https://github.com/benseverndev-oss/goldenmatch/commit/f495fee44590e67902b106d82b34f4e9b59c104a))

## [0.8.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldensuite-mcp-v0.7.0...goldensuite-mcp-v0.8.0) (2026-12-16)


### ⚠ BREAKING CHANGES

* **goldenmatch-js:** from `goldenmatch/core`, resolveClusters throws IdentityWasmRequiredError until enableIdentityWasm() from `goldenmatch/core/identity-wasm` has been called. The `goldenmatch` entry is unaffected.

### Features

* **goldenmatch-js:** decide identity resolution in the shared Rust core via identity-wasm ([#3419](https://github.com/benseverndev-oss/goldenmatch/issues/3419)) ([8d0f9c2](https://github.com/benseverndev-oss/goldenmatch/commit/8d0f9c2891bdf3e8cb6f9af89f247b87b3aba7a3))
* **identity:** decide resolve clusters in a shared Rust identity core ([#3415](https://github.com/benseverndev-oss/goldenmatch/issues/3415)) ([a6a2712](https://github.com/benseverndev-oss/goldenmatch/commit/a6a27127e291488b1571cc548907b3847f514087))

## [0.7.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldensuite-mcp-v0.6.1...goldensuite-mcp-v0.7.0) (2026-12-15)


### Features

* **goldenmatch:** --json on both CLIs, run summaries in MCP results, llms.txt (ADR 0071 PR 4) ([#3391](https://github.com/benseverndev-oss/goldenmatch/issues/3391)) ([76e05aa](https://github.com/benseverndev-oss/goldenmatch/commit/76e05aabad6cf289383062d2794defd9910883ab))
* **goldenmatch:** grouped help, examples and --help-all on both CLIs (ADR 0071 PR 6) ([#3393](https://github.com/benseverndev-oss/goldenmatch/issues/3393)) ([109d8bd](https://github.com/benseverndev-oss/goldenmatch/commit/109d8bd4d74eb2699558b69c422ab420bc978fa7))
* **goldenmatch:** run summaries and notices on the Python API and CLI (ADR 0071 PR 2) ([#3386](https://github.com/benseverndev-oss/goldenmatch/issues/3386)) ([50d2fbd](https://github.com/benseverndev-oss/goldenmatch/commit/50d2fbdf73bf2ccea02f2fde70efad1589ecc2f5))

## [0.6.1] - 2026-08-30

### Changed

- **PyPI discovery metadata.** Keywords 5 -> 15 and package URLs 4 -> 7. This
  package is the suite's MCP entry point but carried its thinnest listing, and
  the terms it did carry were all data-domain ones: someone looking for an MCP
  server searches for the protocol and the client (`mcp-server`,
  `model-context-protocol`, `claude-desktop`) at least as often. `Documentation`
  now points at the docs site rather than the GitHub README, and the
  `AI agents (llms.txt)`, `Changelog` and `Author` URLs match the sibling
  packages.

## [0.6.0] - 2026-08-15

### Changed

- **`clean_and_dedupe` now runs check→flow→dedupe in-process via GoldenPipe**
  instead of chaining `run_transforms` → `agent_deduplicate` through an
  intermediate `cleaned.csv` on disk. One `goldenpipe.run` call keeps the frame
  in memory across cleaning and dedupe, writing golden once (no `cleaned.csv`).
  The `steps[]` list carries a single `pipeline` step (was `clean` +
  `deduplicate`); `outputs` (`golden_path`/`golden_records`/`total_records`) and
  the `summary` are unchanged, and `exclude_columns` is honored (threaded via the
  same `_RUNTIME_EXCLUDE_COLUMNS` ContextVar `agent_deduplicate` uses). The
  confidence buckets in the summary are reconstructed from the pipeline's
  `scored_pairs` via `review_queue.gate_pairs`. If GoldenPipe is unavailable, the
  composite falls back to the previous tool-dispatch CSV chain. `dedupe_file`,
  `match_sources`, and `assess_file` are unchanged.

## 0.5.0 (2026-07-11)

### Added

- **Composite workflow tools** — four curated one-call tools that orchestrate the
  granular sub-package tools into a single dispatch: `dedupe_file`
  (`upload_dataset` -> `auto_configure` -> `agent_deduplicate`), `match_sources`
  (upload A + upload B -> `agent_match_sources`), `assess_file` (`upload_dataset`
  -> `analyze_data` -> `scan`, read-only), and `clean_and_dedupe`
  (`upload_dataset` -> `run_transforms` -> `agent_deduplicate`). Each returns a
  uniform `{workflow, ok, summary, steps, config?, outputs?}` envelope, short-
  circuits on the first hard step failure, and dispatches against the same
  aggregated table so the granular tools stay individually listed and callable.
  `assess_file`'s `scan` step is degraded-optional — a build without goldencheck
  still returns `ok: true` with the profile intact. Live registration lives in
  `composites.py` (`build_composites`), wired into `_aggregate` before the
  `suite_find_tools` snapshot. (README: "Composite workflows".)

## 0.4.0 (2026-07-10)

### Added

- **Curated tool listing (`GOLDENSUITE_MCP_TOOLS`)** — `list_tools` now returns a
  curated headline set (~25 tools) **by default** instead of the full ~105, so LLM
  tool-selection isn't swamped by the flat namespace. `GOLDENSUITE_MCP_TOOLS=full`
  restores the complete listing; a comma-separated value lists exactly those names.
  Filtering is **list-only** — every hidden tool stays callable by exact name via
  `dispatch`. The set lives in `CURATED_TOOLS` in `server.py`. (README: "Curated
  tool listing".)
- **`suite_find_tools` discovery meta-tool** — a curated tool that searches the
  full catalog (name + package + description + inputSchema), optionally filtered by
  `query` (keyword) or `package`, so a client can discover any of the ~80 hidden
  tools and then call it by exact name. This is the progressive-disclosure
  complement to the curated listing (small default surface + one search tool)
  rather than collapsing everything into overloaded god-tools. It does not list
  itself. (README: "Discovering hidden tools".)

## 0.3.0 (2026-06-24)

### Added

- **goldenanalysis tool surface** — the aggregator now surfaces a sixth sub-package, `goldenanalysis`. Its MCP tools (`list_analyzers`, `analyze_frame`, `get_trend`, `detect_regressions`) flow through transitively via `goldenanalysis.mcp.server.TOOLS`/`HANDLERS`, registered last in `_SUITE_ORDER` so existing tools keep first-wins precedence on name collisions. (#817)

### Changed

- **Security/hardening** — bumped the `starlette` pin and closed CodeQL findings as part of the suite-wide workflow hardening. (#738)

## 0.2.0 (2026-05-13)

First real release. The aggregator package was scaffolded as `0.1.0` but
never published. This release wires up the publish workflow, adds smoke
tests, and ships the v1.15 Identity Graph tool surface.

### Added

- **`.github/workflows/publish-goldensuite-mcp.yml`** -- tag-driven PyPI
  publish workflow. Fires on `goldensuite-mcp-v*` release tags. Mirrors
  the `publish-goldenmatch.yml` pattern.
- **`tests/test_aggregator_smoke.py`** -- 6 smoke tests covering: bare
  import, per-adapter load, Identity Graph tool surfacing via the
  goldenmatch adapter, end-to-end `create_server` composition, collision
  logging without crash, and dispatch routing for known sub-package tools.
- **MCP Registry tag routing** -- `publish-mcp.yml` now explicitly noops
  on `goldensuite-mcp-v*` tags. The aggregator isn't registered as a
  separate listing on the MCP Registry; its sub-packages each have their
  own listing, and the aggregator's value is the unified endpoint, not a
  registry presence.

### Verified

- v1.15 Identity Graph tools (`identity_resolve`, `identity_list`,
  `identity_history`, `identity_conflicts`, `identity_merge`,
  `identity_split`) flow through transitively via
  `goldenmatch.mcp.server.TOOLS`. The aggregator picks them up
  automatically without per-tool wiring -- as designed.

### Surfaced from upstream

This release picks up everything published in the suite between
2026-03 and 2026-05-13:

- **goldenmatch 1.15.0** -- Identity Graph v2.0, 6 new identity tools
- **goldenmatch 1.14.0** -- AutoConfigController surface, `controller_telemetry` tool
- **goldenmatch 1.6.0** -- Learning Memory, 5 memory tools
- **goldencheck 1.2.0** -- baseline + drift detection tools
- **goldenflow 1.1.6** -- 14 CLI commands surface area
- **goldenpipe 1.1.0** -- pipeline orchestration tools
- **infermap 0.4.0** -- schema mapping tools

## 0.1.0 (initial scaffold; never published)

Initial aggregator skeleton. Not published to PyPI.
