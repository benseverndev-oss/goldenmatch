"""Gate: docs-site/suite-matrix.mdx is filled from gen_suite_matrix.render() at build time, so
there is no committed copy to go stale. Pin the placeholder and determinism.
"""
from __future__ import annotations

from pathlib import Path

import gen_suite_matrix as g

PAGE = Path(g.ROOT) / "docs-site" / "suite-matrix.mdx"


def test_suite_matrix_page_has_its_placeholder():
    assert "{/* generated: suite-matrix */}" in PAGE.read_text(encoding="utf-8")


def test_suite_matrix_deterministic():
    # No set-ordering / addresses may leak into the generated markdown.
    assert g.render() == g.render()
