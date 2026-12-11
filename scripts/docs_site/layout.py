"""Site chrome: navigation from docs.json, and the HTML page template."""
from __future__ import annotations

import html
import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .mdx import MdxError


@dataclass
class NavGroup:
    title: str
    items: list[NavGroup | str] = field(default_factory=list)  # str = page slug


@dataclass
class Site:
    name: str
    description: str
    colors: dict[str, str]
    navbar_links: list[tuple[str, str]]
    navbar_primary: tuple[str, str] | None
    tabs: list[tuple[str, list[NavGroup]]]
    order: list[str]  # every page slug, in nav order
    group_of: dict[str, list[str]]  # slug -> breadcrumb of group titles
    repo_url: str
    favicon: str  # site-relative path, e.g. "favicon.svg"


# docs.json keys the builder reads. Anything else is refused rather than
# silently ignored: a key here that does nothing is a setting someone will
# trust and be wrong about (the old host's analytics/SEO keys were exactly that).
_KNOWN_KEYS = {"name", "description", "colors", "favicon", "navbar", "navigation"}


def _walk_group(raw: dict, path: str, trail: list[str], order: list[str],
                group_of: dict[str, list[str]]) -> NavGroup:
    title = raw.get("group")
    if not isinstance(title, str) or not isinstance(raw.get("pages"), list):
        raise MdxError(path, 1, f"nav group needs `group` and `pages`: {json.dumps(raw)[:80]}")
    g = NavGroup(title)
    for item in raw["pages"]:
        if isinstance(item, str):
            if item in group_of:
                raise MdxError(path, 1, f"page {item!r} is listed in the nav twice")
            order.append(item)
            group_of[item] = [*trail, title]
            g.items.append(item)
        elif isinstance(item, dict):
            g.items.append(_walk_group(item, path, [*trail, title], order, group_of))
        else:
            raise MdxError(path, 1, f"unexpected nav entry {item!r}")
    return g


def load_site(docs_json: Path, display: str | None = None) -> Site:
    path = display or str(docs_json)
    try:
        cfg = json.loads(docs_json.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise MdxError(path, e.lineno, f"docs.json is not valid JSON: {e.msg}") from None
    unknown = sorted(set(cfg) - _KNOWN_KEYS)
    if unknown:
        raise MdxError(path, 1, f"docs.json keys the builder does not support: {unknown} "
                       f"(supported: {sorted(_KNOWN_KEYS)})")
    order: list[str] = []
    group_of: dict[str, list[str]] = {}
    tabs = []
    for tab in cfg.get("navigation", {}).get("tabs", []):
        groups = [_walk_group(g, path, [], order, group_of) for g in tab.get("groups", [])]
        tabs.append((tab.get("tab", ""), groups))
    if not order:
        raise MdxError(path, 1, "docs.json navigation lists no pages")
    navbar = cfg.get("navbar", {})
    links = [(lk["label"], lk["href"]) for lk in navbar.get("links", [])]
    primary = navbar.get("primary")
    # The repo link powers "Edit this page"; match on the parsed host, not a
    # substring, so e.g. https://github.com.evil.example never qualifies.
    repo = next((h.rstrip("/") for _, h in links
                 if urlparse(h).scheme == "https" and urlparse(h).hostname == "github.com"), "")
    return Site(
        name=cfg.get("name", "Docs"),
        description=cfg.get("description", ""),
        colors=cfg.get("colors", {}),
        navbar_links=links,
        navbar_primary=(primary["label"], primary["href"]) if primary else None,
        tabs=tabs,
        order=order,
        group_of=group_of,
        repo_url=repo,
        favicon=cfg.get("favicon", "/favicon.svg").strip("/"),
    )


def page_url(base: str, slug: str) -> str:
    return f"{base}/" if slug == "index" else f"{base}/{slug}/"


def _nav_html(site: Site, base: str, current: str, titles: dict[str, str]) -> str:
    def items(group: NavGroup, depth: int) -> str:
        out = []
        for it in group.items:
            if isinstance(it, str):
                cur = ' aria-current="page"' if it == current else ""
                out.append(f'<li><a href="{page_url(base, it)}"{cur}>'
                           f"{html.escape(titles.get(it, it))}</a></li>")
            else:
                inner = items(it, depth + 1)
                is_open = " open" if 'aria-current="page"' in inner else ""
                out.append(f'<li><details class="nav-sub"{is_open}><summary>'
                           f"{html.escape(it.title)}</summary><ul>{inner}</ul></details></li>")
        return "".join(out)

    parts = []
    for tab_title, groups in site.tabs:
        if len(site.tabs) > 1 and tab_title:
            parts.append(f'<div class="nav-tab">{html.escape(tab_title)}</div>')
        for g in groups:
            parts.append(f'<div class="nav-group"><div class="nav-group-title">'
                         f'{html.escape(g.title)}</div><ul>{items(g, 0)}</ul></div>')
    return "".join(parts)


def _toc_html(toc: list[tuple[int, str, str]]) -> str:
    if len(toc) < 2:
        return ""
    lis = "".join(f'<li class="toc-l{lvl}"><a href="#{hid}">{html.escape(text)}</a></li>'
                  for lvl, hid, text in toc)
    return f'<nav class="toc" aria-label="On this page"><div class="toc-title">On this page</div><ul>{lis}</ul></nav>'


def _theme_vars(colors: dict[str, str]) -> str:
    p = colors.get("primary", "#2563eb")
    light = colors.get("light", p)
    dark = colors.get("dark", p)
    return (f":root{{--brand:{p};--brand-strong:{dark};--brand-soft:{light}}}"
            f":root[data-theme='dark']{{--brand:{light};--brand-strong:{light};--brand-soft:{dark}}}")


_THEME_BOOT = ("<script>(function(){try{var t=localStorage.getItem('theme');"
               "if(!t)t=matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';"
               "document.documentElement.dataset.theme=t}catch(e){}})()</script>")

# Pinned. Loaded only on the pages that have a ```mermaid block (two, today).
MERMAID_SRC = "https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.esm.min.mjs"


def render_layout(*, site: Site, base: str, site_url: str, asset_ver: str, slug: str | None,
                  title: str, description: str, content: str, toc: list, titles: dict[str, str],
                  mermaid: bool = False, source_path: str | None = None,
                  noindex: bool = False) -> str:
    esc = html.escape
    full_title = title if title == site.name else f"{title} - {site.name}"
    canonical = f"{site_url}{page_url(base, slug)}" if slug else ""
    head_extra = []
    if canonical:
        head_extra.append(f'<link rel="canonical" href="{esc(canonical)}">')
        md_slug = slug
        head_extra.append(f'<link rel="alternate" type="text/markdown" '
                          f'href="{base}/{md_slug}.md">')
    if noindex:
        head_extra.append('<meta name="robots" content="noindex">')
    nav_links = "".join(f'<a class="nav-link" href="{esc(h)}">{esc(lbl)}</a>'
                        for lbl, h in site.navbar_links)
    if site.navbar_primary:
        lbl, h = site.navbar_primary
        nav_links += f'<a class="nav-button" href="{esc(h)}">{esc(lbl)}</a>'

    prev_next = ""
    crumbs = ""
    edit = ""
    if slug and slug in site.order:
        i = site.order.index(slug)
        prev_s = site.order[i - 1] if i > 0 else None
        next_s = site.order[i + 1] if i + 1 < len(site.order) else None
        cells = []
        if prev_s:
            cells.append(f'<a class="pn prev" href="{page_url(base, prev_s)}"><span>Previous</span>'
                         f"{esc(titles[prev_s])}</a>")
        else:
            cells.append("<span></span>")
        if next_s:
            cells.append(f'<a class="pn next" href="{page_url(base, next_s)}"><span>Next</span>'
                         f"{esc(titles[next_s])}</a>")
        prev_next = f'<nav class="prev-next" aria-label="Pages">{"".join(cells)}</nav>'
        crumbs = f'<div class="eyebrow">{esc(" / ".join(site.group_of[slug]))}</div>'
    if source_path and site.repo_url:
        edit = (f'<a class="edit" href="{esc(site.repo_url)}/edit/main/{esc(source_path)}">'
                "Edit this page on GitHub</a>")
    mermaid_js = ""
    if mermaid:
        mermaid_js = (f'<script type="module">import m from "{MERMAID_SRC}";'
                      "m.initialize({startOnLoad:true,theme:document.documentElement.dataset.theme"
                      "==='dark'?'dark':'default'});</script>")
    desc_html = f'<p class="lede">{esc(description)}</p>' if description else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(full_title)}</title>
<meta name="description" content="{esc(description)}">
<meta property="og:title" content="{esc(full_title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:type" content="website">
{"".join(head_extra)}
<link rel="icon" href="{base}/{esc(site.favicon)}">
<link rel="stylesheet" href="{base}/_assets/style.css?v={asset_ver}">
<style>{_theme_vars(site.colors)}</style>
{_THEME_BOOT}
</head>
<body data-base="{base}">
<a class="skip" href="#content">Skip to content</a>
<header class="topbar">
  <button class="menu" type="button" aria-label="Open navigation" aria-expanded="false" aria-controls="sidebar">
    <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3 5h14M3 10h14M3 15h14" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>
  </button>
  <a class="brand" href="{base}/"><img src="{base}/{esc(site.favicon)}" alt="" width="22" height="22"><span>{esc(site.name)}</span></a>
  <button class="search-open" type="button" aria-haspopup="dialog">
    <svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="9" cy="9" r="6" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="m14 14 4 4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>
    <span>Search</span><kbd>/</kbd>
  </button>
  <div class="top-links">{nav_links}
    <button class="theme" type="button" aria-label="Toggle dark mode">
      <svg class="sun" viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="3.5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M10 1.5v2M10 16.5v2M1.5 10h2M16.5 10h2M4 4l1.4 1.4M14.6 14.6 16 16M4 16l1.4-1.4M14.6 5.4 16 4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>
      <svg class="moon" viewBox="0 0 20 20" aria-hidden="true"><path d="M16 12.5A7 7 0 0 1 7.5 4a7 7 0 1 0 8.5 8.5z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/></svg>
    </button>
  </div>
</header>
<div class="shell">
<aside class="sidebar" id="sidebar"><nav aria-label="Documentation">{_nav_html(site, base, slug or "", titles)}</nav></aside>
<main id="content" class="content">
<article>
{crumbs}
<h1>{esc(title)}</h1>
{desc_html}
<div class="prose">
{content}
</div>
</article>
{prev_next}
<footer class="page-foot">{edit}</footer>
</main>
<aside class="toc-col">{_toc_html(toc)}</aside>
</div>
<div class="search" role="dialog" aria-modal="true" aria-label="Search the docs" hidden>
  <div class="search-box">
    <input type="search" placeholder="Search the docs" aria-label="Search the docs" autocomplete="off" spellcheck="false">
    <ul class="search-results" role="listbox"></ul>
    <div class="search-foot"><kbd>↑</kbd><kbd>↓</kbd> to move, <kbd>Enter</kbd> to open, <kbd>Esc</kbd> to close</div>
  </div>
</div>
<script src="{base}/_assets/site.js?v={asset_ver}" defer></script>
{mermaid_js}
</body>
</html>
"""


def redirect_html(target: str, canonical: str) -> str:
    t = html.escape(target)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Redirecting</title>
<meta http-equiv="refresh" content="0; url={t}">
<link rel="canonical" href="{html.escape(canonical)}">
<meta name="robots" content="noindex">
<script>location.replace({json.dumps(target)} + location.hash)</script>
</head>
<body><a href="{t}">Continue to {t}</a></body>
</html>
"""
