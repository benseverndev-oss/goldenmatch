# Golden Suite docs

Documentation site for the Golden Suite monorepo, published at
https://docs.bensevern.dev/docs/.

The source is Mintlify MDX and the build uses the Mintlify CLI, but the site is
hosted on GitHub Pages, not on Mintlify's platform. `.github/workflows/pages.yml`
runs `mint export` on every `docs-site/` change to `main` and deploys the
static HTML. There is nothing to configure in a Mintlify dashboard.

## Preview locally

```bash
cd docs-site
pnpm dlx mint dev    # http://localhost:3000
```

## Validate before pushing

```bash
pnpm dlx mint validate        # strict build check (fails on warnings)
pnpm dlx mint broken-links    # check internal links and anchors
pnpm dlx mint a11y            # alt-text and contrast checks
```

## Structure

- `docs.json`: site config and navigation.
- `index.mdx`, `quickstart.mdx`: landing and 30-second quickstart.
- `concepts/`: architecture, entity resolution, scale envelope.
- `goldenmatch/`, `goldencheck/`, `goldenflow/`, `goldenpipe/`, `infermap/`: per-package docs.
- `extensions/`: Postgres and DuckDB SQL extensions.
- `reference/`: vendor comparison and other reference material.

Content is sourced from the package `README.md` files. When a package's public API
or CLI changes, update both the README and the matching page here.

## Build the static site locally

```bash
cd docs-site
pnpm dlx mint@4.3.164 export --disable-openapi --base-path /docs --output /tmp/docs.zip
```

This is the same command `pages.yml` runs. Serve the unzipped folder under
`/docs/` to check it.
