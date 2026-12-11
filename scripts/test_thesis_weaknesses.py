"""Gate: docs-site/thesis-weaknesses.mdx is filled from gen_thesis_weaknesses.render() at build time, so
there is no committed copy to go stale. Pin the placeholder and determinism.
"""
from __future__ import annotations

from pathlib import Path

import gen_thesis_weaknesses as g

PAGE = Path(g.ROOT) / "docs-site" / "thesis-weaknesses.mdx"


def test_thesis_weaknesses_page_has_its_placeholder():
    assert "{/* generated: thesis-weaknesses */}" in PAGE.read_text(encoding="utf-8")


def test_thesis_weaknesses_deterministic():
    # No set-ordering / addresses may leak into the generated markdown.
    assert g.render() == g.render()
