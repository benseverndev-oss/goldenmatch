"""Gate: the inline figures in api-surface.mdx's prose must match the live surface
(MCP counts from the manifests), and the generated table must render
deterministically. The table itself is filled in by the docs-site builder at build
time, so it has no committed copy to go stale.
"""
from __future__ import annotations

from pathlib import Path

import gen_api_surface as g


def test_api_surface_inline_figures_current():
    problems = g.check()
    assert problems == [], (
        "docs-site/reference/api-surface.mdx: an inline figure disagrees with the live "
        "surface. Bump it by hand.\n  - " + "\n  - ".join(problems)
    )


def test_api_surface_page_has_its_placeholder():
    assert "{/* generated: api-surface */}" in Path(g.PAGE).read_text(encoding="utf-8")


def test_api_surface_table_deterministic():
    # No set-ordering / addresses may leak into the generated table.
    assert g.render_table() == g.render_table()
