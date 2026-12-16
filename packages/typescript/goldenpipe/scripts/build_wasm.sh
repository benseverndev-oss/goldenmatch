#!/usr/bin/env bash
# Build the goldenpipe-wasm artifact INTO the TS package's
# src/core/wasm/artifacts/ so tsup's onSuccess step (scripts/copy_wasm_artifact.mjs)
# ships it in dist/ and the published npm package actually carries the opt-in
# WASM planner backend. The artifact is otherwise gitignored (CI-built), so
# without this step `enableWasm()` always returns false for npm users. Run by the
# release build (`build_wasm: true` for goldenpipe-js in
# .github/release/artifacts.json -> _build-js.yml). Mirrors the `goldenpipe_wasm`
# CI lane's build exactly (same wasm-bindgen version pinned from the crate's
# Cargo.lock), and goldenflow's scripts/build_wasm.sh.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../../.." && pwd)"
CRATE_DIR="$REPO_ROOT/packages/rust/extensions/goldenpipe-wasm"
OUT_DIR="$REPO_ROOT/packages/typescript/goldenpipe/src/core/wasm/artifacts"

cargo build --manifest-path "$CRATE_DIR/Cargo.toml" \
  --target wasm32-unknown-unknown --release

WB_VER="$(grep -A1 '^name = "wasm-bindgen"$' "$CRATE_DIR/Cargo.lock" \
  | grep '^version = ' | head -1 | sed -E 's/version = "([^"]+)"/\1/')"
if [ -z "$WB_VER" ]; then
  echo "could not resolve wasm-bindgen version from Cargo.lock" >&2
  exit 1
fi
echo "Using wasm-bindgen $WB_VER"
if ! wasm-bindgen --version 2>/dev/null | grep -q "$WB_VER"; then
  cargo install wasm-bindgen-cli --version "=$WB_VER" --locked
fi

wasm-bindgen \
  "$CRATE_DIR/target/wasm32-unknown-unknown/release/goldenpipe_wasm.wasm" \
  --target web --out-dir "$OUT_DIR" --out-name goldenpipe_wasm

echo "built goldenpipe-wasm artifact into $OUT_DIR"
ls -la "$OUT_DIR"
