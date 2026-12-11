# 0070 — Render generated reference tables at build time; one docs job

**Status:** accepted (2026-12-11, Ben) • **Amends:** [0058](0058-single-docs-regen-command-and-gate.md) (the docs-site pages leave the regen battery), [0069](0069-own-the-docs-site-builder.md) (`docs_render` folds into one `docs` job)

## Context
Six kinds of docs-site page carry a table derived from code: the per-package
config matrices, the api-surface capability matrix, the suite matrix, the
thesis-weaknesses board, the native component tables and the config-linter rules.
Their generators wrote the output into the committed `.mdx`, between marker
comments, and a CI gate re-ran each one and failed if the committed copy differed.

0058 named the cost: committed output means drift is possible and only caught,
never prevented. In practice any change to a config knob, MCP tool, parity
manifest or native loader went red until someone ran the right generator and
committed the result. That is the "new symbol, two red checks" pattern.

Once the site had its own builder (0069), the docs gates had sprawled to:
- four overlapping CI jobs: `docs_consistency`, `docs_render`, `docs_regen` and
  `readme_callouts`;
- nine checker and generator entry points;
- two scripts (`check_docs_links.py` and the nav half of
  `check_docs_consistency.py`) re-checking, less strictly, what the builder
  already rejects.

## Decision
1. **Generated tables are rendered by the site builder, never committed.** A page
   holds its hand-written prose and a one-line placeholder,
   `{/* generated: <kind>[:<arg>] */}`. `scripts/docs_site/generated.py` maps each
   kind to a renderer and fills it before parsing. The generated text is then
   checked like authored text: links, anchors, components. The generators keep
   their render functions and drop their `--write` / `--check` page modes.
2. **One `docs` CI job** replaces the four. It syncs the workspace once, because
   the config matrices introspect the packages, then runs in order:
   - `regen_docs.py --check`, for what is still committed: agent manifest and
     codemap, llms.txt/README counts, README callouts, Cargo.lock path versions;
   - the prose gates: `--refs`, thesis conformance, doc lockstep, sections and
     benchmark claims;
   - the strict site build;
   - the gate tests.

   Its filter is the union of the three old filters, because a code change can
   now change a page.
3. **The builder owns structural checks.** Repo-wide `docs.bensevern.dev` URL
   resolution moved from `check_docs_links.py` into the builder
   (`scripts/docs_site/repo_urls.py`), and now checks anchors too. That script and
   `check_docs_consistency`'s nav-integrity check are deleted.
4. **Three author commands:** `just docs` (fix and check), `just docs-check` (what
   CI runs), `just docs-site` (preview).
5. **Pages builds in the workspace** and redeploys when the generators' inputs
   change, not only when a page does.

## Consequences
- The regenerate-and-commit failures on those pages are gone by construction. The
  build output was confirmed identical to the committed tables it replaced.
  (The `.md` copies lost two blank lines where the markers sat.)
- Every docs build, including a local preview, needs the workspace installed.
  The `docs` job costs about what `docs_regen` did, roughly 35 s of install.
- A code change can break the docs build (for example a dead link in a generated
  row). That is intended: the docs job runs on those paths, and the pre-push hook
  runs the site check.
- Reading a generated table in the repo browser no longer shows it. Run the
  generator (each prints its output) or `just docs-site`.
- New generated reference pages (0063's API reference) use a placeholder, not
  committed output.
