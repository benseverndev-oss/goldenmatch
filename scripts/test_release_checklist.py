"""release_checklist: the prerequisites doc covers every component exactly once."""

from __future__ import annotations

import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import release_checklist as cl  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _registry() -> dict:
    return json.loads((ROOT / ".github/release/artifacts.json").read_text(encoding="utf-8"))[
        "components"
    ]


def test_every_registry_component_appears_exactly_once():
    doc = cl.render(_registry(), ROOT)
    publishers = doc[doc.index("## 3. Trusted publishers"):doc.index("## 4.")]
    rows = re.findall(r"^\| `([^`]+)` \|", publishers, flags=re.M)
    published = [
        n
        for n, c in _registry().items()
        if not c.get("dispatch_only") and cl.REGISTRY_OF.get(c["kinds"][0])
    ]
    assert sorted(rows) == sorted(published)


def test_counts_match_the_spec():
    doc = cl.render(_registry(), ROOT)
    assert "PyPI (24 projects)" in doc
    assert "npm (10 packages)" in doc
    assert "crates.io (2 crates)" in doc


def test_npm_rows_use_the_npm_name_not_the_component_name():
    doc = cl.render(_registry(), ROOT)
    assert "npmjs.com/package/goldenflow/" in doc
    assert "npmjs.com/package/goldenflow-js/" not in doc


def test_unpublished_npm_package_is_flagged():
    doc = cl.render(_registry(), ROOT)
    line = next(l for l in doc.splitlines() if l.startswith("| `goldenmatch-wasm-runtime-js`"))
    assert "first publish" in line


def test_committed_doc_is_current():
    committed = (ROOT / cl.OUT).read_text(encoding="utf-8")
    assert committed == cl.render(_registry(), ROOT), (
        f"{cl.OUT} is stale; run: python scripts/release_checklist.py"
    )
