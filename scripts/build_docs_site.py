#!/usr/bin/env python3
"""Build the docs site (docs-site/) into static HTML, or validate it.

The site is ours end to end: scripts/docs_site/ parses the pages, renders them,
and writes everything the host serves. It replaced the Mintlify CLI and its
hosted platform (2026-12). The output is what GitHub Pages serves at
https://docs.bensevern.dev/docs/ (`.github/workflows/pages.yml`).

    just docs-site-check   # = uv run ... build_docs_site.py --check  (CI: the docs job)
    just docs-site         # = uv run ... build_docs_site.py --out _site --serve

Run it inside the workspace (`uv run --with-requirements scripts/docs_site/requirements.txt
python scripts/build_docs_site.py ...`; the just recipes do this). Some reference tables
are rendered from the packages' code at build time (scripts/docs_site/generated.py),
so the build imports them.

`--check` is the strict gate. It fails on anything that would render wrong or
not at all: an unknown or unclosed component, a component attribute the
renderer would drop, a code fence naming no known language, frontmatter that
does not parse, a nav entry with no page, a page missing from the nav, a link
to a page that does not exist, or a `#anchor` no heading on the target page
carries. It also resolves every docs URL written anywhere in the repo's tracked
files (package metadata, shipped llms.txt, docstrings) against the site it just
built, anchors included (scripts/docs_site/repo_urls.py).

Dependencies (pinned): scripts/docs_site/requirements.txt.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from docs_site.build import build  # noqa: E402

SITE_URL = "https://docs.bensevern.dev"
BASE = "/docs"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="validate only, write nothing")
    mode.add_argument("--out", type=Path, help="output directory (replaced if it exists)")
    ap.add_argument("--src", type=Path, default=ROOT / "docs-site")
    ap.add_argument("--base", default=BASE, help="URL path the docs live under (default /docs)")
    ap.add_argument("--site-url", default=SITE_URL)
    ap.add_argument("--serve", action="store_true", help="after building, serve --out on :8000")
    args = ap.parse_args(argv)

    base = "/" + args.base.strip("/") if args.base.strip("/") else ""
    res = build(args.src.resolve(), None if args.check else args.out.resolve(), base=base,
                site_url=args.site_url.rstrip("/"), repo_root=ROOT, scan_repo=args.check)
    if res.errors:
        for e in res.errors:
            print(f"::error::{e}", file=sys.stderr)
        print(f"\nDocs build FAILED: {len(res.errors)} problem(s).", file=sys.stderr)
        return 1
    if args.check:
        print(f"Docs check OK: {res.pages} pages render; every component, code fence, "
              "nav entry, link and anchor resolves, and every docs URL in the repo "
              "names a real page.")
        return 0
    print(f"Docs built: {res.pages} pages, {res.files} files -> {args.out}")
    if args.serve:
        import functools
        import http.server

        handler = functools.partial(http.server.SimpleHTTPRequestHandler,
                                    directory=str(args.out))
        print(f"Serving on http://localhost:8000{base}/  (Ctrl-C to stop)")
        http.server.ThreadingHTTPServer(("127.0.0.1", 8000), handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
