# Changelog

All notable changes to `goldengraph` are documented here.

## [0.2.2](https://github.com/benseverndev-oss/goldenmatch/compare/goldengraph-js-v0.2.1...goldengraph-js-v0.2.2) (2026-12-12)


### Bug fixes

* **ts:** goldengraph/goldenprofile/goldencheck wasm enable never reached the main entry ([#3358](https://github.com/benseverndev-oss/goldenmatch/issues/3358)) ([56888cc](https://github.com/benseverndev-oss/goldenmatch/commit/56888cc416b399e8fd798a3f7b809603cf0901dd))

## [0.2.1](https://github.com/benseverndev-oss/goldenmatch/compare/goldengraph-js-v0.2.0...goldengraph-js-v0.2.1) (2026-12-08)


### Bug fixes

* **npm:** ship LICENSE, README and CHANGELOG in every package tarball ([#3310](https://github.com/benseverndev-oss/goldenmatch/issues/3310)) ([28845f9](https://github.com/benseverndev-oss/goldenmatch/commit/28845f92a6a05ce805c85abe944131ad95cc06dc))

## [0.2.0] - 2026-06-28

### Added
- **Bitemporal store** surface: `appendBatch(snapshot, batch)`, `asOf(snapshot,
  validT, txT)`, `history(snapshot, id)` — the kernel's `store_*` ops, over a
  portable JSON snapshot. Types: `StoreBatch` / `BatchEntity` / `BatchEdge` /
  `Snapshot` / `StoredEntity` / `StoredEdge` / `HistoryEvent`.
- `goldenprofile -> goldengraph` composition helpers (`resolutionFromClusters`,
  `mentionsFromProfiles`).

## [0.1.0] - 2026-06-28

Initial release: edge-safe TypeScript surface for the GoldenGraph knowledge-graph engine (v1 — the 4 graph + query ops).

### Added
- `buildGraph(mentions, edges, resolution)` — build a resolution-merged entity graph.
- `neighborhood(graph, seeds, hops)`, `seedsByName(graph, name)`, `communities(graph)`.
- Opt-in `goldengraph/wasm` subpath (`enableGoldengraphWasm()`) loading the same
  pyo3-free Rust kernel (`goldengraph-core`) the Python/C bindings use, via WebAssembly.
  The base import pulls zero wasm bytes and stays edge-safe.
- Refusing contract: query functions throw an actionable error until the backend is enabled.

### Not yet wired
- The kernel's bitemporal store (`store_append/as_of/history`) — a fast-follow.
