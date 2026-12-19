# Changelog

## [0.9.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldenmatch-native-v0.8.0...goldenmatch-native-v0.9.0) (2026-12-19)


### Features

* **autoconfig:** M9, the weighted threshold decision in autoconfig-core ([#3556](https://github.com/benseverndev-oss/goldenmatch/issues/3556)) ([1cc6305](https://github.com/benseverndev-oss/goldenmatch/commit/1cc630501b024173966193f7ecb2b8af439d4165))
* **domain:** one Rust owner for domain feature extraction, TS at parity ([#3553](https://github.com/benseverndev-oss/goldenmatch/issues/3553)) ([fc07a61](https://github.com/benseverndev-oss/goldenmatch/commit/fc07a618a789319a4ebcde42bb6bf707391016d6))
* **refdata:** one Rust owner for legal_form_strip and address_normalize (AC-4) ([#3551](https://github.com/benseverndev-oss/goldenmatch/issues/3551)) ([ec97991](https://github.com/benseverndev-oss/goldenmatch/commit/ec979910968a16d87987ab224b033fd6426597a4))

## [0.8.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldenmatch-native-v0.7.0...goldenmatch-native-v0.8.0) (2026-12-18)


### Features

* **autoconfig:** M6, the column-exclusion decision in autoconfig-core ([#3552](https://github.com/benseverndev-oss/goldenmatch/issues/3552)) ([2567087](https://github.com/benseverndev-oss/goldenmatch/commit/25670878ea57cdfb4153a312a9c5c0bef2d9c9fa))
* **autoconfig:** M7, the blocking builder in autoconfig-core (Python half) ([#3555](https://github.com/benseverndev-oss/goldenmatch/issues/3555)) ([0bd7f6f](https://github.com/benseverndev-oss/goldenmatch/commit/0bd7f6f51c7a01dedfb62af94883f4cda799375c))
* **autoconfig:** negative-evidence gate in autoconfig-core (M8) ([#3554](https://github.com/benseverndev-oss/goldenmatch/issues/3554)) ([eecb632](https://github.com/benseverndev-oss/goldenmatch/commit/eecb63232a415cbf90fc6f819f14d5185d553938))

## [0.7.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldenmatch-native-v0.6.1...goldenmatch-native-v0.7.0) (2026-12-18)


### Features

* **autoconfig:** composite identity matchkeys in autoconfig-core (M5) ([#3544](https://github.com/benseverndev-oss/goldenmatch/issues/3544)) ([3b0fade](https://github.com/benseverndev-oss/goldenmatch/commit/3b0fade8b58622dd02dba3ef61322de61d78241b))
* **autoconfig:** M4, the matchkey field decision in autoconfig-core ([#3541](https://github.com/benseverndev-oss/goldenmatch/issues/3541)) ([562ea87](https://github.com/benseverndev-oss/goldenmatch/commit/562ea87b3cf4f517ba543895bc82c6205bc9a957))
* **goldenmatch-js:** classify columns through autoconfig-core by default (M2, AC-1) ([#3547](https://github.com/benseverndev-oss/goldenmatch/issues/3547)) ([36d6fc1](https://github.com/benseverndev-oss/goldenmatch/commit/36d6fc1ce830e908184f6ae075d24faec2cc66d4))

## [0.6.1](https://github.com/benseverndev-oss/goldenmatch/compare/goldenmatch-native-v0.6.0...goldenmatch-native-v0.6.1) (2026-12-18)


### Performance

* **survivorship:** move value encoding off the host in Python and TS ([#3530](https://github.com/benseverndev-oss/goldenmatch/issues/3530)) ([4395d26](https://github.com/benseverndev-oss/goldenmatch/commit/4395d26a843a36a733e6c6bc5b11c073555d92ea))

## [0.6.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldenmatch-native-v0.5.0...goldenmatch-native-v0.6.0) (2026-12-17)


### Features

* **autoconfig:** refit rules, stop check, commit pick and health in autoconfig-core (M3) ([#3508](https://github.com/benseverndev-oss/goldenmatch/issues/3508)) ([8f095dc](https://github.com/benseverndev-oss/goldenmatch/commit/8f095dc6be4a4da6622bffa875016a41f8e5ac71))


### Performance

* **survivorship:** decide allocates nothing on the hot path ([#3507](https://github.com/benseverndev-oss/goldenmatch/issues/3507)) ([3ce07de](https://github.com/benseverndev-oss/goldenmatch/commit/3ce07de044e5db9612f616c83d35372e040c18b7))

## [0.5.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldenmatch-native-v0.4.0...goldenmatch-native-v0.5.0) (2026-12-17)


### Performance

* **goldenmatch:** trim the golden_fused wrapper (D3 option A) ([#3495](https://github.com/benseverndev-oss/goldenmatch/issues/3495)) ([f495fee](https://github.com/benseverndev-oss/goldenmatch/commit/f495fee44590e67902b106d82b34f4e9b59c104a))

## [0.4.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldenmatch-native-v0.3.0...goldenmatch-native-v0.4.0) (2026-12-17)


### Features

* **fs:** run the default EM iteration in the kernel ([#3441](https://github.com/benseverndev-oss/goldenmatch/issues/3441)) ([78a3f13](https://github.com/benseverndev-oss/goldenmatch/commit/78a3f1362072ca15a1716ad884e85f84666b8681))
* **survivorship:** merge_field asks survivorship-core ([#3451](https://github.com/benseverndev-oss/goldenmatch/issues/3451)) ([84e0503](https://github.com/benseverndev-oss/goldenmatch/commit/84e0503d3f9f519bdc9beea6f4b49df0c003f985))

## [0.3.0](https://github.com/benseverndev-oss/goldenmatch/compare/goldenmatch-native-v0.2.3...goldenmatch-native-v0.3.0) (2026-12-16)


### Features

* **identity:** decide resolve clusters in a shared Rust identity core ([#3415](https://github.com/benseverndev-oss/goldenmatch/issues/3415)) ([a6a2712](https://github.com/benseverndev-oss/goldenmatch/commit/a6a27127e291488b1571cc548907b3847f514087))
* **identity:** decide the manual operations in the shared Rust core ([#3421](https://github.com/benseverndev-oss/goldenmatch/issues/3421)) ([8e499b1](https://github.com/benseverndev-oss/goldenmatch/commit/8e499b199d11271b65554dfe7a1c3eb31c8df67f))
