set shell := ["bash", "-cu"]

default:
    @just --list

install:
    uv sync
    pnpm install
    cd packages/rust/extensions && cargo fetch

test:
    uv run pytest packages/python
    pnpm turbo run test
    cd packages/rust/extensions && cargo test --workspace

lint:
    uv run ruff check packages/python
    pnpm turbo run typecheck
    cd packages/rust/extensions && cargo clippy --workspace -- -D warnings

build:
    uv build
    pnpm turbo run build
    cd packages/rust/extensions && cargo build --workspace --release

# Regenerate every derived doc (config matrices, agent manifest + codemap, api
# surface, suite matrix, thesis weaknesses, native docs). Run it, review the
# diff, commit. `uv run` is required, not stylistic: the generators import the
# config classes to introspect them, so every workspace package must be
# importable -- run `uv sync --all-packages` first in a fresh worktree.
docs:
    uv run python scripts/regen_docs.py

# What CI gates on: regenerate, then fail if the committed tree drifted. ~30s --
# nine generator processes, each importing the package tree.
docs-check:
    uv run python scripts/regen_docs.py --check

# Build the docs site (docs-site/) and serve it on http://localhost:8000/docs/.
# The same builder pages.yml publishes with.
docs-site:
    uv run --no-project --with-requirements scripts/docs_site/requirements.txt python scripts/build_docs_site.py --out _site --serve

# The strict site check CI's docs_render runs: components, fences, nav, links, anchors.
docs-site-check:
    uv run --no-project --with-requirements scripts/docs_site/requirements.txt python scripts/build_docs_site.py --check
