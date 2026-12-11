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

# The docs, in three recipes. Everything runs in the workspace (`uv sync
# --all-packages` first in a fresh worktree): the site build renders the
# reference tables (config matrices, api-surface, suite-matrix, native, ...)
# from the packages' code at build time, and the regen step introspects them.
#
#   just docs         after any change: regenerate what is committed, then check the site
#   just docs-check   exactly what CI's `docs` job gates on; changes nothing
#   just docs-site    build and serve the site on http://localhost:8000/docs/

docs_py := "uv run --with-requirements scripts/docs_site/requirements.txt python"

docs:
    {{docs_py}} scripts/regen_docs.py
    {{docs_py}} scripts/build_docs_site.py --check

docs-check:
    {{docs_py}} scripts/regen_docs.py --check
    {{docs_py}} scripts/build_docs_site.py --check

docs-site:
    {{docs_py}} scripts/build_docs_site.py --out _site --serve
