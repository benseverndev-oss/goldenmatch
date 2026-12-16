#!/usr/bin/env bash
# Build the infermap-wasm artifact INTO this package's src/core/wasm/artifacts/
# so tsup's copy step (tsup.config.ts onSuccess -> scripts/copy_wasm_artifact.mjs)
# ships it in dist/ and the published npm package actually carries the opt-in
# WASM backend. The artifact is gitignored (CI-built); before this script existed
# the release flow never built it, so every infermap tarball <=0.8.4 carried ZERO
# .wasm and enableInfermapWasm() fell back to pure TS for every npm user.
#
# Entry point for `_build-js.yml` (`build_wasm: true` on `infermap-js` in
# .github/release/artifacts.json), which runs `bash <pkg>/scripts/build_wasm.sh`.
# Delegates to the crate's own build script so the release build and the
# `infermap_wasm` CI lane produce the artifact the same way (wasm-bindgen-cli
# pinned from the crate's Cargo.lock).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../../.." && pwd)"
bash "$REPO_ROOT/packages/rust/extensions/infermap-wasm/build_wasm.sh"
ls -la "$REPO_ROOT/packages/typescript/infermap/src/core/wasm/artifacts"
