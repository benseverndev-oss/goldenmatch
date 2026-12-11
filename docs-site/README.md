# Golden Suite docs

Source for the documentation site at https://docs.bensevern.dev/docs/.

Pages are Markdown (`.mdx`) with YAML frontmatter and a small, fixed set of
components. `docs.json` holds the site name, colours, top-bar links and the
navigation. Our own builder, `scripts/build_docs_site.py`, turns this folder
into static HTML. `.github/workflows/pages.yml` runs it on every change to
`main` and deploys to GitHub Pages. There is no third-party docs platform or
CLI involved.

## Three commands

```bash
just docs          # after any change: regenerate committed derived docs, check the site
just docs-check    # exactly what CI's `docs` job gates on; changes nothing
just docs-site     # build into _site/ and serve http://localhost:8000/docs/
```

They run inside the workspace (`uv sync --all-packages` once in a fresh
checkout), because some reference tables are rendered from the packages' code at
build time (see below).

The site check fails on anything that would render wrong or not at all:

- an unknown, unclosed or misplaced component, or an attribute it does not take
- raw HTML other than `details`, `summary`, `br`, `sup`, `sub`, `kbd`, `abbr`
- a code fence naming a language Pygments does not know (`text` is fine)
- frontmatter that does not parse, or lacks `title` / `description`
- a nav entry with no page, a page missing from the nav, or a `docs.json` key
  the builder does not read
- an internal link to a page that does not exist, or to a `#anchor` no heading
  on that page carries
- a `docs.bensevern.dev/docs/...` URL anywhere in the repo (package metadata,
  shipped `llms.txt`, docstrings) that names a missing page or heading

## Writing pages

Frontmatter takes exactly three keys:

```yaml
---
title: Page title
description: One sentence. Shown under the title, in search and in llms.txt.
keywords: [optional, search, terms]
---
```

Components sit alone on their own lines; indent their contents freely:

| Component | Attributes | Renders as |
|---|---|---|
| `<Note>` `<Info>` `<Tip>` `<Warning>` | none | callout box |
| `<CardGroup>` / `<Card>` | `cols={1-4}` / `title`, `href`, `icon` (ignored) | grid of link cards |
| `<Steps>` / `<Step>` | none / `title` | numbered steps |
| `<CodeGroup>` | none | tabbed code blocks; each fence's title is its tab (```` ```bash pip ````) |
| `<AccordionGroup>` / `<Accordion>` | none / `title` | collapsible sections |

Other Markdown details:

- Internal links are site-relative without the `/docs` prefix:
  `[Blocking](/goldenmatch/blocking#ann-blocking)`.
- A heading's anchor is generated from its text. Pin one with
  `## Heading text {#short-id}` when the text is awkward to link to.
- A fence title shows above the code: ```` ```python example.py ````.
- ```` ```mermaid ```` blocks render as diagrams.
- `{/* ... */}` comments are stripped.

## Generated tables

Reference tables that describe the code are rendered from it when the site is
built, and never committed, so they cannot go stale. A page carries its
hand-written prose plus one placeholder line where the table goes:

```mdx
{/* generated: config-matrix:goldenmatch */}
```

| Placeholder | Rendered by |
|---|---|
| `config-matrix:<pkg>` | `scripts/config_matrix/render.py` (pydantic config trees, CLI, MCP, env knobs) |
| `api-surface` | `scripts/gen_api_surface.py` (versions and surface counts per package) |
| `suite-matrix` | `scripts/gen_suite_matrix.py` (cross-package parity and gaps) |
| `thesis-weaknesses` | `scripts/gen_thesis_weaknesses.py` (the thesis-conformance board) |
| `native:<pkg>` | `scripts/gen_native_docs.py` (the native component table) |
| `config-linter` | `goldenmatch.core.config_lint.docgen` (the linter's rules) |

The builder checks the generated text like any other: a dead link in a
generated row fails the build. To add a kind, register a renderer in
`scripts/docs_site/generated.py`. Each `gen_*.py` prints its output when run on
its own, for a quick look without a full build.

## What the build produces

Besides one HTML page per nav entry, it writes the files agents and crawlers
rely on, all under `/docs/`: a `.md` copy of every page, `llms.txt`,
`llms-full.txt`, `sitemap.xml`, a search index, and a redirect at every section
root (for example `/docs/goldenmatch/` to its first page). These URLs are
referenced from published packages, so they are part of the site's contract.

## Structure

- `docs.json`: site config and navigation.
- `index.mdx`, `quickstart.mdx`: landing and 30-second quickstart.
- `concepts/`: architecture, entity resolution, scale envelope.
- `goldenmatch/`, `goldencheck/`, `goldenflow/`, `goldenpipe/`, `infermap/`: per-package docs.
- `extensions/`: Postgres and DuckDB SQL extensions.
- `reference/`: vendor comparison and other reference material.

Content is sourced from the package `README.md` files. When a package's public API
or CLI changes, update both the README and the matching page here.
