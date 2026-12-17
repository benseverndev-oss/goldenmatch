# Changelog

All notable changes to `infermap` are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/); versioning
follows [Semantic Versioning](https://semver.org/).

> This file was started at 0.7.0. Releases before that are not reconstructed
> here — see `git log -- packages/typescript/infermap` for the earlier history.

## [0.9.0](https://github.com/benseverndev-oss/goldenmatch/compare/infermap-js-v0.8.4...infermap-js-v0.9.0) (2026-12-17)


### Features

* **ts:** infermap batteries entry routes to infermap-core by default ([#3494](https://github.com/benseverndev-oss/goldenmatch/issues/3494)) ([fc266e7](https://github.com/benseverndev-oss/goldenmatch/commit/fc266e7a8e259e6ef01033656cdfc60a397e60dc))
* **ts:** route infermap Hungarian assignment to infermap-core via wasm ([#3454](https://github.com/benseverndev-oss/goldenmatch/issues/3454)) ([89ab85d](https://github.com/benseverndev-oss/goldenmatch/commit/89ab85dd10b0d52c2878b4353d2c400a7cb8a114))


### Bug fixes

* **ts:** ship infermap/core/wasm so library users can enable the kernels ([#3464](https://github.com/benseverndev-oss/goldenmatch/issues/3464)) ([feb93ca](https://github.com/benseverndev-oss/goldenmatch/commit/feb93ca56b95f66fa757ece77ea4b36bc96005e4))

## [0.8.4](https://github.com/benseverndev-oss/goldenmatch/compare/infermap-js-v0.8.3...infermap-js-v0.8.4) (2026-12-15)


### Dependencies

* The following workspace dependencies were updated
  * devDependencies
    * goldenmatch bumped to 1.31.1

## [0.8.3](https://github.com/benseverndev-oss/goldenmatch/compare/infermap-js-v0.8.2...infermap-js-v0.8.3) (2026-12-15)


### Dependencies

* The following workspace dependencies were updated
  * devDependencies
    * goldenmatch bumped to 1.31.0

## [0.8.2](https://github.com/benseverndev-oss/goldenmatch/compare/infermap-js-v0.8.1...infermap-js-v0.8.2) (2026-12-14)


### Bug fixes

* **ts:** goldengraph/goldenprofile/goldencheck wasm enable never reached the main entry ([#3358](https://github.com/benseverndev-oss/goldenmatch/issues/3358)) ([56888cc](https://github.com/benseverndev-oss/goldenmatch/commit/56888cc416b399e8fd798a3f7b809603cf0901dd))


### Dependencies

* The following workspace dependencies were updated
  * devDependencies
    * goldenmatch bumped to 1.30.0

## [0.8.1](https://github.com/benseverndev-oss/goldenmatch/compare/infermap-js-v0.8.0...infermap-js-v0.8.1) (2026-12-08)


### Bug fixes

* **infermap:** point the npm README at the monorepo, not the archived repo ([#3320](https://github.com/benseverndev-oss/goldenmatch/issues/3320)) ([0b709ab](https://github.com/benseverndev-oss/goldenmatch/commit/0b709ab1ca6aecd967b80ec4d2643ba4a44e7b05))

## [Unreleased]

## [0.8.0] - 2026-08-15

### Changed

- **String-distance primitives are now single-sourced from goldenmatch's
  parity-gated scorer** (single-kernel-collapse R5). `jaroSimilarity`,
  `jaroWinklerSimilarity`, and `levenshteinDistance` — exported from
  `infermap/core` and used by the `fuzzy_name` scorer — were locally vendored
  implementations; they now alias `goldenmatch/core/string-distance`, which is
  the conformance-tested pure-TS fallback for the `goldenmatch-score-core` Rust
  kernel. This also restores Python↔TS parity: infermap's Python `fuzzy_name`
  already reuses `goldenmatch-score-core::jaro_winkler_similarity`, so the TS
  port was the only surface still running its own math.

  **Scores change in three cases.** The vendored copies predated goldenmatch's
  rapidfuzz-alignment fix and carried all three of its bugs:

  | | vendored | now (rapidfuzz / score-core) |
  |---|---|---|
  | transposition count | unfloored `t / 2` | floored `⌊t/2⌋` |
  | Winkler boost threshold | `jaro >= 0.7` | strict `jaro > 0.7` |
  | character iteration | UTF-16 code units | codepoints |

  The transposition fix is the one that moves ordinary inputs — e.g.
  `jaroWinklerSimilarity("saturday", "sunday")` was `0.7475`, is now `0.7775`.
  Measured over a 75.7K-pair sweep, 57 Jaro/Jaro-Winkler and 62 Levenshtein
  results changed, all on non-BMP input; a 240K-pair ASCII-only sweep found no
  change beyond the transposition class. Column names — infermap's normal input
  — are ASCII in practice, so mapping results are expected to be stable, but a
  caller that pinned exact scores may see the values above shift.

  No runtime dependency was added: `goldenmatch` remains a devDependency and the
  (zero-import) primitives are inlined at build time.

### Removed

- **`jaroWinklerSimilarity`'s third `prefixScale` argument.** It defaulted to
  `0.1` and no caller ever passed it; a tunable prefix scale is by definition
  not the kernel-parity behaviour. Calls passing a third argument are a type
  error now — drop it to keep the previous default.
