"""Tests for the owned docs-site builder (scripts/docs_site/, scripts/build_docs_site.py).

They pin the contract the site has with the outside world (anchor ids that
existing links use, the .md / llms.txt agent surface, section-root redirects)
and the strictness that makes `--check` a gate rather than a renderer.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from docs_site import generated  # noqa: E402
from docs_site.build import build  # noqa: E402
from docs_site.markdown import flatten, md_url  # noqa: E402
from docs_site.mdx import Chunk, Component, MdxError, parse_page  # noqa: E402
from docs_site.render import heading_slug  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FM = "---\ntitle: T\ndescription: D\n---\n"


def page(body: str):
    return parse_page(FM + body, "p", "p.mdx")


# ------------------------------------------------------------------ slug contract

@pytest.mark.parametrize("segments, expected", [
    # Each case is an id the Mintlify-hosted site served, so a link to it exists
    # in the wild. Changing the rule breaks those links.
    (["Remote vs. Local"], "remote-vs-local"),
    (["1. Ingest"], "1-ingest"),
    (["MinHash/LSH blocking"], "minhash/lsh-blocking"),
    (["Analysis & operations"], "analysis-&-operations"),
    (["Distributed (Phase 5, 100M+)"], "distributed-phase-5-100m+"),
    (["How the default scan got ~3.8x faster (3.0.1 - 3.1.3)"],
     "how-the-default-scan-got-3-8x-faster-3-0-1-3-1-3"),
    (["Why it's safe"], "why-it’s-safe"),
    (["dedupe_df()", ": DataFrame deduplication"], "dedupe_df--dataframe-deduplication"),
    (["name_freq_weighted_jw", " — surname IDF-weighted Jaro-Winkler"],
     "name_freq_weighted_jw-—-surname-idf-weighted-jaro-winkler"),
    (["Multi-table / collective ER: ", "propagation_mode"],
     "multi-table-/-collective-er-propagation_mode"),
    (["analyze(...)"], "analyze"),
])
def test_heading_slug_matches_legacy_ids(segments, expected):
    assert heading_slug(segments) == expected


# ------------------------------------------------------------------ parser strictness

@pytest.mark.parametrize("body, needle", [
    ("<Notee>\nx\n</Notee>\n", "unknown component <Notee>"),
    ("<Note>\nx\n", "never closed"),
    ("<Note>\nx\n</Tip>\n", "</Tip> closes Note"),
    ('<Card title="a" colour="red">\nx\n</Card>\n', "no attribute 'colour'"),
    ("<Steps>\nloose text\n</Steps>\n", "may only contain <Step>"),
    ('<Step title="a">\nx\n</Step>\n', "must be inside <Steps>"),
    ("<CardGroup cols={9}>\n</CardGroup>\n", "must be 1-4"),
    ("text then <Note> inline\n", "alone on its own line"),
    ("```python\nunterminated\n", "unterminated code fence"),
])
def test_parser_rejects(body, needle):
    with pytest.raises(MdxError) as e:
        page(body)
    assert needle in str(e.value)


def test_frontmatter_rules():
    with pytest.raises(MdxError, match="missing frontmatter"):
        parse_page("# hi\n", "p", "p.mdx")
    with pytest.raises(MdxError, match="unknown frontmatter key"):
        parse_page("---\ntitle: T\ndescription: D\nicon: x\n---\n", "p", "p.mdx")
    with pytest.raises(MdxError, match="non-empty `description`"):
        parse_page("---\ntitle: T\n---\n", "p", "p.mdx")


def test_tags_inside_code_stay_code():
    p = page("```mdx\n<Note>\nnot a component\n</Note>\n```\n\nUse `<Note>` inline.\n")
    assert all(isinstance(n, Chunk) for n in p.body)


def test_comments_stripped_outside_code_only():
    p = page("{/* gone */}\nkept\n\n```js\n{/* kept */}\n```\n")
    assert "gone" not in p.source_body
    assert "{/* kept */}" in p.source_body


def test_indented_children_are_dedented():
    p = page('<CardGroup cols={2}>\n  <Card title="A" href="/a">\n    Body text.\n  </Card>\n'
             "</CardGroup>\n")
    group = p.body[0]
    assert isinstance(group, Component) and group.attrs == {"cols": "2"}
    card = group.children[0]
    assert card.attrs["href"] == "/a"
    assert card.children[0].text == "Body text.\n"  # not an indented code block


# ------------------------------------------------------------------ agent surface

def test_md_url():
    s, b = "https://x.dev", "/docs"
    assert md_url(s, b, "/goldenmatch/overview") == "https://x.dev/docs/goldenmatch/overview.md"
    assert md_url(s, b, "/a/b#c") == "https://x.dev/docs/a/b.md#c"
    assert md_url(s, b, "/") == "https://x.dev/docs/index.md"
    assert md_url(s, b, "/favicon.svg") == "https://x.dev/docs/favicon.svg"


def test_flatten_components_to_markdown():
    p = page('<Note>\nCareful [here](/a/b).\n</Note>\n\n<CardGroup cols={2}>\n'
             '  <Card title="A" href="/a">\n    Alpha.\n  </Card>\n</CardGroup>\n\n'
             "```bash\n[not](/rewritten)\n```\n")
    md = flatten(p.body, "https://x.dev", "/docs")
    assert "> [!NOTE]" in md
    assert "(https://x.dev/docs/a/b.md)" in md
    assert "- [A](https://x.dev/docs/a.md): Alpha." in md
    assert "[not](/rewritten)" in md  # code untouched


# ------------------------------------------------------------------ whole-site build

def _site(tmp: Path, pages: dict[str, str], nav: list) -> Path:
    src = tmp / "docs-site"
    src.mkdir()
    (src / "docs.json").write_text(json.dumps({
        "name": "S", "description": "Site.",
        "navbar": {"links": [{"label": "GitHub", "href": "https://github.com/o/r"}]},
        "navigation": {"tabs": [{"tab": "Docs", "groups": nav}]},
    }))
    for slug, body in pages.items():
        f = src / f"{slug}.mdx"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(FM + body)
    return src


def _build(tmp, pages, nav, out=True):
    src = _site(tmp, pages, nav)
    return build(src, tmp / "out" if out else None, base="/docs",
                 site_url="https://x.dev", repo_root=tmp)


def test_link_and_anchor_checking(tmp_path):
    res = _build(tmp_path, {
        "index": "[ok](/guide/a#real-heading) [bad](/guide/nope) [badanchor](/guide/a#nope)\n"
                 "[self](#missing)\n",
        "guide/a": "## Real heading\n",
    }, [{"group": "G", "pages": ["index", "guide/a"]}], out=False)
    msgs = "\n".join(res.errors)
    assert "no page 'guide/nope'" in msgs
    assert "has no heading with id 'nope'" in msgs
    assert "has no heading with id 'missing'" in msgs
    assert "real-heading" not in msgs
    assert len(res.errors) == 3


def test_nav_integrity(tmp_path):
    src = _site(tmp_path, {"index": "x\n", "orphan": "x\n"},
                [{"group": "G", "pages": ["index", "ghost"]}])
    res = build(src, None, base="/docs", site_url="https://x.dev", repo_root=tmp_path)
    msgs = "\n".join(res.errors)
    assert "ghost.mdx does not exist" in msgs
    assert "orphan.mdx: page is not in the docs.json nav" in msgs


def test_unknown_fence_language_fails(tmp_path):
    res = _build(tmp_path, {"index": "```pythn\nx\n```\n"},
                 [{"group": "G", "pages": ["index"]}], out=False)
    assert any("unknown code-fence language 'pythn'" in e for e in res.errors)


def test_explicit_heading_id(tmp_path):
    res = _build(tmp_path, {"index": "## Fancy title {#short}\n\n[x](#short)\n"},
                 [{"group": "G", "pages": ["index"]}])
    assert not res.errors
    html = (tmp_path / "out" / "docs" / "index.html").read_text()
    assert 'id="short"' in html and "{#short}" not in html


def test_full_output_layout(tmp_path):
    res = _build(tmp_path, {
        "index": "Home.\n",
        "pkg/overview": "## Install\n\n```bash pip\npip install x\n```\n",
        "pkg/cli": "CLI.\n",
    }, [{"group": "G", "pages": ["index"]},
        {"group": "Pkg", "pages": ["pkg/overview", {"group": "More", "pages": ["pkg/cli"]}]}])
    assert not res.errors, res.errors
    out = tmp_path / "out"
    docs = out / "docs"
    for rel in ["index.html", "pkg/overview/index.html", "pkg/cli/index.html", "index.md",
                "pkg/overview.md", "llms.txt", "llms-full.txt", "sitemap.xml",
                "_assets/style.css", "_assets/site.js", "_assets/search.json"]:
        assert (docs / rel).is_file(), rel
    for rel in ["index.html", "404.html", ".nojekyll", "robots.txt"]:
        assert (out / rel).is_file(), rel
    # A section root with no page of its own lands on its first page.
    assert "url=/docs/pkg/overview/" in (docs / "pkg" / "index.html").read_text()
    assert "url=/docs/" in (out / "index.html").read_text()
    llms = (docs / "llms.txt").read_text()
    assert "- [T](https://x.dev/docs/pkg/overview.md): D" in llms
    html = (docs / "pkg" / "overview" / "index.html").read_text()
    assert 'href="https://github.com/o/r/edit/main/docs-site/pkg/overview.mdx"' in html
    assert '<span class="code-title">pip</span>' in html
    search = json.loads((docs / "_assets" / "search.json").read_text())
    assert [e["u"] for e in search] == ["/docs/", "/docs/pkg/overview/", "/docs/pkg/cli/"]


def test_real_site_checks_clean():
    """The committed docs-site/ must pass the gate (what CI's `docs` job runs).

    Needs the workspace installed: the generated tables import the packages.
    """
    res = build(ROOT / "docs-site", None, base="/docs", site_url="https://docs.bensevern.dev",
                repo_root=ROOT, scan_repo=True)
    assert not res.errors, "\n".join(res.errors)
    assert res.pages >= 90


# ------------------------------------------------------------------ generated blocks

def test_placeholder_is_filled_at_build_time(tmp_path, monkeypatch):
    monkeypatch.setitem(generated.RENDERERS, "demo",
                        lambda arg: f"## Rendered {arg}\n\n| a |\n|---|\n| 1 |\n")
    res = _build(tmp_path, {"index": "Intro.\n\n{/* generated: demo:x */}\n\n## After\n"},
                 [{"group": "G", "pages": ["index"]}])
    assert not res.errors, res.errors
    html = (tmp_path / "out" / "docs" / "index.html").read_text()
    assert 'id="rendered-x"' in html and "<table>" in html and 'id="after"' in html
    # the generated text reaches the agent surface too, not just the HTML
    assert "## Rendered x" in (tmp_path / "out" / "docs" / "index.md").read_text()


def test_generated_content_is_checked_like_authored_content(tmp_path, monkeypatch):
    monkeypatch.setitem(generated.RENDERERS, "demo", lambda arg: "[dead](/nowhere)\n")
    res = _build(tmp_path, {"index": "{/* generated: demo */}\n"},
                 [{"group": "G", "pages": ["index"]}], out=False)
    assert any("no page 'nowhere'" in e for e in res.errors), res.errors


def test_unknown_or_failing_generated_block_is_an_error(tmp_path, monkeypatch):
    def boom(arg):
        raise ValueError("kaput")
    monkeypatch.setitem(generated.RENDERERS, "boom", boom)
    res = _build(tmp_path, {"index": "{/* generated: nope */}\n", "b": "{/* generated: boom */}\n"},
                 [{"group": "G", "pages": ["index", "b"]}], out=False)
    msgs = "\n".join(res.errors)
    assert "unknown generated block 'nope'" in msgs
    assert "generated block 'boom' failed: ValueError: kaput" in msgs


def test_every_placeholder_in_the_real_site_names_a_known_renderer():
    # Cheap, workspace-free: catches a typo'd placeholder before a full build.
    kinds = {m.group(1).partition(":")[0]
             for f in (ROOT / "docs-site").rglob("*.mdx")
             for m in generated.PLACEHOLDER.finditer(f.read_text(encoding="utf-8"))}
    assert kinds, "no generated placeholders found -- the scan is broken"
    assert kinds <= set(generated.RENDERERS), kinds - set(generated.RENDERERS)


def test_no_committed_generated_output():
    # The old generators committed their output between `...:generated:start` and
    # `...:generated:end` markers. Those blocks are what went stale; none may return.
    stale = [f.relative_to(ROOT).as_posix() for f in (ROOT / "docs-site").rglob("*.mdx")
             if ":generated:start" in f.read_text(encoding="utf-8")]
    assert not stale, stale


# ------------------------------------------------------------------ repo-wide docs URLs

def _git_repo(tmp: Path, files: dict[str, str]) -> None:
    import subprocess
    for rel, text in files.items():
        f = tmp / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp, check=True)


def test_repo_urls_resolve_against_the_built_site(tmp_path):
    from docs_site.repo_urls import check_repo_urls
    site = "https://docs.example.dev"
    good = f"{site}/docs/guide/a/ {site}/docs/guide/a#real {site}/docs/guide {site}/docs/llms.txt"
    llms = {f"pkg{i}/llms.txt": f"see {site}/docs/guide/a.md\n" for i in range(10)}
    _git_repo(tmp_path, {
        "README.md": f"{good}\n{site} is the home.\n",
        "pyproject.toml": f'Documentation = "{site}/guide/a"\n',        # missing /docs
        "pkg/mod.py": f"# {site}/docs/guide/nope and {site}/docs/guide/a#gone\n",
        **llms,
    })
    errs = check_repo_urls(tmp_path, site, "/docs", pages={"index", "guide/a"},
                           section_roots={"guide"}, anchors={"guide/a": {"real"}})
    msgs = "\n".join(errs)
    assert "pyproject.toml" in msgs and "served under /docs" in msgs
    assert "pkg/mod.py" in msgs and "no such docs page" in msgs
    assert "has no heading with id 'gone'" in msgs
    assert "README.md" not in msgs, msgs
    assert len(errs) == 3, errs


def test_repo_url_scan_refuses_to_pass_blind(tmp_path):
    from docs_site.repo_urls import check_repo_urls
    _git_repo(tmp_path, {"README.md": "no links here\n"})
    errs = check_repo_urls(tmp_path, "https://docs.example.dev", "/docs", pages={"index"},
                           section_roots=set(), anchors={})
    assert any("found no docs.example.dev URLs" in e for e in errs)
    assert any("llms.txt" in e for e in errs)


def test_raw_html_allowlist(tmp_path):
    (tmp_path / "a").mkdir()
    ok = _build(tmp_path / "a", {"index": "<details>\n<summary>More</summary>\n\nHidden **text**.\n\n"
                                          "</details>\n"},
                [{"group": "G", "pages": ["index"]}])
    assert not ok.errors, ok.errors
    html = (tmp_path / "a" / "out" / "docs" / "index.html").read_text()
    assert "<details>" in html and "<strong>text</strong>" in html
    (tmp_path / "b").mkdir()
    bad = _build(tmp_path / "b", {"index": "Run it on <path> now.\n"},
                 [{"group": "G", "pages": ["index"]}], out=False)
    assert any("raw HTML <path> is not allowed" in e for e in bad.errors)
    (tmp_path / "c").mkdir()
    code = _build(tmp_path / "c", {"index": "Run `it on\n<path>` now.\n"},
                  [{"group": "G", "pages": ["index"]}], out=False)
    assert not code.errors  # a code span that wraps a line is still code


def test_docs_json_rejects_unknown_keys(tmp_path):
    src = _site(tmp_path, {"index": "x\n"}, [{"group": "G", "pages": ["index"]}])
    cfg = json.loads((src / "docs.json").read_text())
    cfg["integrations"] = {"posthog": {"apiKey": "x"}}
    (src / "docs.json").write_text(json.dumps(cfg))
    res = build(src, None, base="/docs", site_url="https://x.dev", repo_root=tmp_path)
    assert any("does not support: ['integrations']" in e for e in res.errors)


def test_edit_link_needs_a_real_github_host(tmp_path):
    src = _site(tmp_path, {"index": "x\n"}, [{"group": "G", "pages": ["index"]}])
    cfg = json.loads((src / "docs.json").read_text())
    cfg["navbar"]["links"] = [{"label": "X", "href": "https://github.com.evil.example/o/r"}]
    (src / "docs.json").write_text(json.dumps(cfg))
    res = build(src, tmp_path / "out", base="/docs", site_url="https://x.dev", repo_root=tmp_path)
    assert not res.errors
    assert "Edit this page" not in (tmp_path / "out" / "docs" / "index.html").read_text()
