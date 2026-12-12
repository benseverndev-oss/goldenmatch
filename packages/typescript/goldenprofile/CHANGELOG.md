# Changelog

All notable changes to `goldenprofile` are documented here.

## [0.2.2](https://github.com/benseverndev-oss/goldenmatch/compare/goldenprofile-js-v0.2.1...goldenprofile-js-v0.2.2) (2026-12-12)


### Bug fixes

* **ts:** goldengraph/goldenprofile/goldencheck wasm enable never reached the main entry ([#3358](https://github.com/benseverndev-oss/goldenmatch/issues/3358)) ([56888cc](https://github.com/benseverndev-oss/goldenmatch/commit/56888cc416b399e8fd798a3f7b809603cf0901dd))

## [0.2.1](https://github.com/benseverndev-oss/goldenmatch/compare/goldenprofile-js-v0.2.0...goldenprofile-js-v0.2.1) (2026-12-08)


### Bug fixes

* **npm:** ship LICENSE, README and CHANGELOG in every package tarball ([#3310](https://github.com/benseverndev-oss/goldenmatch/issues/3310)) ([28845f9](https://github.com/benseverndev-oss/goldenmatch/commit/28845f92a6a05ce805c85abe944131ad95cc06dc))

## [0.2.0] - 2026-08-15

Maintenance release; version aligned with the 2026-08-15 repo-wide cut.

## [0.1.0] - 2026-06-28

Initial release: edge-safe TypeScript surface for the GoldenProfile Virtual
Fingerprint engine (cross-document entity resolution).

### Added
- `resolveProfiles(request)` — resolve profile mentions into cross-document
  entities, returning the cluster partition + scored merge edges.
- Opt-in `goldenprofile/wasm` subpath (`enableGoldenprofileWasm()`) that loads
  the same pyo3-free Rust kernel (`goldenprofile-core`) the Python and C bindings
  use, via WebAssembly. The base import pulls zero wasm bytes and stays edge-safe.
- Refusing contract: `resolveProfiles()` throws an actionable error until the
  wasm backend is enabled (never returns a silently-wrong empty resolution).
- Cross-surface parity tests (WASM vs Python-native, over one canonical fixture)
  and a scale bench (`scripts/bench_goldenprofile_wasm.mjs`).
