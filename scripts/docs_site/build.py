"""Build docs-site/ into a static site, and validate it while doing so."""
from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .generated import GenerateError, fill
from .layout import Site, load_site, page_url, redirect_html, render_layout
from .markdown import llms_full_txt, llms_txt, page_markdown
from .mdx import MdxError, Page, parse_page
from .render import RenderEnv, pygments_css, render_page
from .repo_urls import check_repo_urls

THEME = Path(__file__).parent / "theme"
# Files in docs-site/ that are source or tooling, not site assets.
_NOT_ASSETS = {"docs.json", "README.md"}
_TAGS = re.compile(r"<[^>]+>")


@dataclass
class BuildResult:
    errors: list[str] = field(default_factory=list)
    pages: int = 0
    files: int = 0


@dataclass
class Built:
    page: Page
    html: str
    env: RenderEnv


def _text(fragment: str) -> str:
    return " ".join(html.unescape(_TAGS.sub(" ", fragment)).split())


def _search_entry(b: Built, base: str) -> dict:
    return {
        "t": b.page.title,
        "u": page_url(base, b.page.slug),
        "d": b.page.description,
        "k": " ".join(b.page.keywords),
        "h": [[hid, text] for _, hid, text in b.env.toc],
        "b": _text(b.html),
    }


def _check_links(built: dict[str, Built], root: Path) -> list[str]:
    errors = []
    anchors = {slug: _all_ids(b.html) for slug, b in built.items()}
    for b in built.values():
        for lk in b.env.links:
            target = lk.target or b.page.slug
            where = f"{b.page.path}:{lk.line}"
            if target not in built:
                errors.append(f"{where}: broken link {lk.raw!r}: no page {target!r} in the nav")
            elif lk.anchor and lk.anchor not in anchors[target]:
                errors.append(f"{where}: broken anchor {lk.raw!r}: {target!r} has no "
                              f"heading with id {lk.anchor!r}")
        for line, rel in b.env.assets:
            if not (root / rel).is_file():
                errors.append(f"{b.page.path}:{line}: missing file /{rel}")
    return errors


def _section_redirects(order: list[str]) -> dict[str, str]:
    """`goldenmatch` -> `goldenmatch/overview`: a section root lands on its first page."""
    pages = set(order)
    out: dict[str, str] = {}
    for slug in order:
        parts = slug.split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            if prefix not in pages and prefix not in out:
                out[prefix] = slug
    return out


def build(src: Path, out: Path | None, *, base: str, site_url: str,
          repo_root: Path, scan_repo: bool = False) -> BuildResult:
    """Build src (docs-site/) into out. With out=None, validate only.

    scan_repo also checks every docs URL written anywhere in the repo's tracked
    files against the site just built (see repo_urls.py).
    """
    res = BuildResult()
    try:
        dj = src / "docs.json"
        site = load_site(dj, dj.relative_to(repo_root).as_posix())
    except MdxError as e:
        res.errors.append(str(e))
        return res

    parsed: dict[str, Page] = {}
    for slug in site.order:
        f = src / f"{slug}.mdx"
        rel = f.relative_to(repo_root).as_posix()
        if not f.is_file():
            res.errors.append(f"{(src / 'docs.json').relative_to(repo_root)}: nav lists "
                              f"{slug!r} but {rel} does not exist")
            continue
        try:
            parsed[slug] = parse_page(fill(f.read_text(encoding="utf-8")), slug, rel)
        except MdxError as e:
            res.errors.append(str(e))
        except GenerateError as e:
            res.errors.append(f"{rel}: {e}")
    nav_set = set(site.order)
    for f in sorted(src.rglob("*.mdx")):
        slug = f.relative_to(src).with_suffix("").as_posix()
        if slug not in nav_set:
            res.errors.append(f"{f.relative_to(repo_root)}: page is not in the docs.json nav, "
                              "so it would never be built")

    built: dict[str, Built] = {}
    for slug, page in parsed.items():
        try:
            frag, env = render_page(page, base)
        except MdxError as e:
            res.errors.append(str(e))
            continue
        built[slug] = Built(page, frag, env)
    res.errors.extend(_check_links(built, src))
    if scan_repo and built:
        res.errors.extend(check_repo_urls(
            repo_root, site_url, base, set(built), set(_section_redirects(site.order)),
            {slug: _all_ids(b.html) for slug, b in built.items()}))
    res.pages = len(built)
    if res.errors or out is None:
        return res

    _write_site(site, built, src, out, base=base, site_url=site_url, repo_root=repo_root, res=res)
    return res


_ID = re.compile(r'\sid="([^"]+)"')


def _all_ids(fragment: str) -> set[str]:
    return set(_ID.findall(fragment))


def _write(path: Path, text: str, res: BuildResult) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    res.files += 1


def _write_site(site: Site, built: dict[str, Built], src: Path, out: Path, *, base: str,
                site_url: str, repo_root: Path, res: BuildResult) -> None:
    if out.exists():
        shutil.rmtree(out)
    docs = out / base.strip("/") if base.strip("/") else out
    docs.mkdir(parents=True)

    css = (THEME / "style.css").read_text(encoding="utf-8") + "\n" + pygments_css()
    js = (THEME / "site.js").read_text(encoding="utf-8")
    ver = hashlib.sha256((css + js).encode()).hexdigest()[:10]
    _write(docs / "_assets" / "style.css", css, res)
    _write(docs / "_assets" / "site.js", js, res)

    titles = {s: b.page.title for s, b in built.items()}
    ordered = [built[s].page for s in site.order if s in built]
    common = dict(site=site, base=base, site_url=site_url, asset_ver=ver, titles=titles)
    for slug, b in built.items():
        page_html = render_layout(
            **common, slug=slug, title=b.page.title, description=b.page.description,
            content=b.html, toc=b.env.toc, mermaid=b.env.mermaid,
            source_path=b.page.path,
        )
        target = docs / "index.html" if slug == "index" else docs / slug / "index.html"
        _write(target, page_html, res)
        _write(docs / f"{slug}.md", page_markdown(b.page, site_url, base), res)

    for prefix, first in _section_redirects(site.order).items():
        _write(docs / prefix / "index.html",
               redirect_html(page_url(base, first), f"{site_url}{page_url(base, first)}"), res)
    if base.strip("/"):
        _write(out / "index.html", redirect_html(f"{base}/", f"{site_url}{base}/"), res)

    _write(out / "404.html", render_layout(
        **common, slug=None, title="Page not found",
        description="That page does not exist. Search the docs, or start from the overview.",
        content=f'<p><a href="{base}/">Go to the documentation home</a></p>', toc=[],
        noindex=True), res)

    index = [_search_entry(built[s], base) for s in site.order if s in built]
    _write(docs / "_assets" / "search.json",
           json.dumps(index, ensure_ascii=False, separators=(",", ":")), res)
    _write(docs / "llms.txt", llms_txt(site.name, site.description, ordered, site_url, base), res)
    _write(docs / "llms-full.txt",
           llms_full_txt(site.name, site.description, ordered, site_url, base), res)
    urls = "".join(f"<url><loc>{html.escape(site_url + page_url(base, s))}</loc></url>"
                   for s in site.order if s in built)
    _write(docs / "sitemap.xml",
           '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/'
           f'schemas/sitemap/0.9">{urls}</urlset>\n', res)
    _write(out / "robots.txt", f"User-agent: *\nAllow: /\nSitemap: {site_url}{base}/sitemap.xml\n",
           res)
    _write(out / ".nojekyll", "", res)

    for f in sorted(src.rglob("*")):
        if f.is_file() and f.suffix != ".mdx" and f.name not in _NOT_ASSETS:
            dest = docs / f.relative_to(src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
            res.files += 1
