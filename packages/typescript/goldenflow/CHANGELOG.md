# Changelog

## [0.21.3](https://github.com/benseverndev-oss/goldenmatch/compare/goldenflow-js-v0.21.2...goldenflow-js-v0.21.3) (2026-12-18)


### Bug fixes

* **goldenflow:** one text form for float and datetime columns on every engine ([#3550](https://github.com/benseverndev-oss/goldenmatch/issues/3550)) ([f9b0912](https://github.com/benseverndev-oss/goldenmatch/commit/f9b0912d8f6b89a819dae8086b7c5bbe91b93275))

## [0.21.2](https://github.com/benseverndev-oss/goldenmatch/compare/goldenflow-js-v0.21.1...goldenflow-js-v0.21.2) (2026-12-18)


### Bug fixes

* **goldenflow:** date paths agree with goldenflow-core; transform() records failed ops ([#3533](https://github.com/benseverndev-oss/goldenmatch/issues/3533)) ([c5aade2](https://github.com/benseverndev-oss/goldenmatch/commit/c5aade25ee1d4f4b05f735f1f3375556c6c5e639))


### Performance

* **goldenflow-js:** slice phone_digits output by kernel offsets instead of split ([#3531](https://github.com/benseverndev-oss/goldenmatch/issues/3531)) ([bb8fa2b](https://github.com/benseverndev-oss/goldenmatch/commit/bb8fa2bf35680ca819bb17e2b0c24b8c4b6eb0e8))

## [0.21.1](https://github.com/benseverndev-oss/goldenmatch/compare/goldenflow-js-v0.21.0...goldenflow-js-v0.21.1) (2026-12-17)


### Performance

* **ts:** goldenflow null_standardize and strip_titles cross wasm once per column ([#3506](https://github.com/benseverndev-oss/goldenmatch/issues/3506)) ([570411b](https://github.com/benseverndev-oss/goldenmatch/commit/570411b5976fccc58d5b4701e199e7f5f51d895a))

## [0.21.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldenflow-js-v0.20.2...goldenflow-js-v0.21.0) (2026-12-17)


### Features

* **goldenflow:** route dates, phone_digits and phonetic to goldenflow-core by default ([#3462](https://github.com/benseverndev-oss/goldenmatch/issues/3462)) ([c0a82fb](https://github.com/benseverndev-oss/goldenmatch/commit/c0a82fb218f41119e96c15a323698138a911d0ca))


### Bug fixes

* **goldenflow:** TS date_shift fails out of range like Python, no 10000-01-01 ([#3505](https://github.com/benseverndev-oss/goldenmatch/issues/3505)) ([4fe2970](https://github.com/benseverndev-oss/goldenmatch/commit/4fe29702a6f2c667c731d80d05623d15cb690dbb))

## [0.20.2](https://github.com/benseverndev-oss/goldenmatch/compare/goldenflow-js-v0.20.1...goldenflow-js-v0.20.2) (2026-12-14)


### Bug fixes

* **ts:** goldengraph/goldenprofile/goldencheck wasm enable never reached the main entry ([#3358](https://github.com/benseverndev-oss/goldenmatch/issues/3358)) ([56888cc](https://github.com/benseverndev-oss/goldenmatch/commit/56888cc416b399e8fd798a3f7b809603cf0901dd))

## [0.20.1](https://github.com/benseverndev-oss/goldenmatch/compare/goldenflow-js-v0.20.0...goldenflow-js-v0.20.1) (2026-12-08)


### Bug fixes

* **npm:** ship LICENSE, README and CHANGELOG in every package tarball ([#3310](https://github.com/benseverndev-oss/goldenmatch/issues/3310)) ([28845f9](https://github.com/benseverndev-oss/goldenmatch/commit/28845f92a6a05ce805c85abe944131ad95cc06dc))
