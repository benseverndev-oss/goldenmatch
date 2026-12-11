# Golden Suite docs

Source for the documentation site at https://docs.bensevern.dev/docs/.

Pages are Markdown (`.mdx`) with YAML frontmatter and a small, fixed set of
components. `docs.json` holds the site name, colours, top-bar links and the
navigation. Our own builder, `scripts/build_docs_site.py`, turns this folder
into static HTML. `.github/workflows/pages.yml` runs it on every change to
`main` and deploys to GitHub Pages. There is no third-party docs platform or
CLI involved.

## Preview locally

```bash
just docs-site          # build into _site/ and serve http://localhost:8000/docs/
```

## Validate before pushing

```bash
just docs-site-check    # what CI's docs_render runs
```

The check fails on anything that would render wrong or not at all:

- an unknown, unclosed or misplaced component, or an attribute it does not take
- raw HTML other than `details`, `summary`, `br`, `sup`, `sub`, `kbd`, `abbr`
- a code fence naming a language Pygments does not know (`text` is fine)
- frontmatter that does not parse, or lacks `title` / `description`
- a nav entry with no page, a page missing from the nav, or a `docs.json` key
  the builder does not read
- an internal link to a page that does not exist, or to a `#anchor` no heading
  on that page carries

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
- `{/* ... */}` comments are stripped (the generated-block markers use them).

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
