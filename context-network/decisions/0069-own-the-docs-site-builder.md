# 0069 — Own the docs site: our builder, GitHub Pages, the same URLs

**Status:** accepted (2026-12-11, Ben) • **Supersedes:** the Mintlify hosting and the `mint validate` / `mint broken-links` gate that [0063](0063-generated-api-reference.md) assumes

> **Amended by [0070](0070-render-generated-docs-at-build-time.md) (2026-12-11):** `docs_render` merged with `docs_consistency`, `docs_regen` and `readme_callouts` into one `docs` job, and the builder now renders the generated reference tables and resolves repo-wide docs URLs.

## Context
`docs-site/` was built and hosted by Mintlify at `docs.bensevern.dev/docs/`.
That tied the site to a third-party platform and CLI:
- `docs_render` installed a pinned Mintlify CLI from npm. An unpinned install had
  already broken every docs PR once, when a release depended on a package that was
  never published (#3006).
- `mint broken-links --check-anchors` slugged headings differently from the live
  site. A link to `#…-doesnt-fit` passed the gate and 404'd in production, where the
  id was `#…-doesn’t-fit`.
- Hosting, search, `llms.txt` and the per-page `.md` copies all lived in a
  dashboard outside the repo.

The content turned out to be lightly coupled to Mintlify:
- 11 component kinds, each on its own line;
- no MDX imports or expressions;
- `docs.json` as the nav, which about 15 repo scripts already read.

## Decision
The site is built by **our own Python builder, `scripts/build_docs_site.py`**
(package `scripts/docs_site/`), and served from **GitHub Pages** at the same
domain and paths.

- **Source format stays.** `.mdx` pages and `docs.json` are unchanged apart from
  dropping the Mintlify-only keys. Every existing docs gate keeps working.
- **Strict by construction.** The supported grammar is closed. These are build
  errors, not silently dropped:
  - an unknown component or attribute;
  - raw HTML outside a small allowlist;
  - a fence language Pygments does not know;
  - an unknown `docs.json` key;
  - a broken link or `#anchor`.

  `--check` replaces `mint validate` + `mint broken-links` in `docs_render`.
- **The URL contract is kept.** That means:
  - pages under `/docs/`;
  - section roots redirecting to their first page;
  - `/docs/llms.txt`, `/docs/llms-full.txt`, `/docs/<page>.md` and `sitemap.xml`.

  Published package releases carry these URLs and cannot be edited. Heading ids
  reproduce the old site's slug rule: 921 of its 924 anchors match, and nothing
  links to the other three.
- **Dependencies are pinned and few:** markdown-it-py, Pygments, PyYAML
  (`scripts/docs_site/requirements.txt`). There is no Node in the docs path. The
  only third-party runtime asset is the pinned mermaid ES module, loaded on the two
  pages with diagrams.

## Consequences
- The theme, search and layout are ours to maintain (`scripts/docs_site/theme/`).
  They start plainer than Mintlify's.
- The hosted extras are gone: Mintlify's AI assistant, its analytics, and the
  OpenAPI page generation (which was already disabled).
- Adding a component means:
  - adding it to `mdx.COMPONENTS`;
  - adding a renderer in `render.py` and a flattening in `markdown.py`;
  - adding a test in `scripts/test_docs_site.py`.
