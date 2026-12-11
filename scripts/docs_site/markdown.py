"""Agent-facing outputs: per-page `.md`, llms.txt, llms-full.txt.

The old host served all three, and URLs to them are baked into published
packages (every shipped llms.txt points at `<site>/docs/llms.txt`), so they are
part of the site's contract, not extras. Components flatten to plain Markdown:
callouts become GitHub alert blockquotes, cards become link lists, and internal
links become absolute `.md` URLs so an agent can follow them without HTML.
"""
from __future__ import annotations

import re

from .mdx import CALLOUTS, Chunk, Component, Page

_LINK = re.compile(r"\]\((/[^)\s]*)\)")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_ALERT = {"Note": "NOTE", "Info": "NOTE", "Tip": "TIP", "Warning": "WARNING"}


def md_url(site_url: str, base: str, href: str) -> str:
    """`/goldenmatch/overview#x` -> `https://host/docs/goldenmatch/overview.md#x`."""
    path, _, anchor = href.partition("#")
    rel = path.strip("/")
    if not rel:
        rel = "index"
    if "." in rel.rsplit("/", 1)[-1]:
        url = f"{site_url}{base}/{rel}"
    else:
        url = f"{site_url}{base}/{rel}.md"
    return url + (f"#{anchor}" if anchor else "")


def _rewrite_links(text: str, site_url: str, base: str) -> str:
    out, in_fence = [], None
    for line in text.split("\n"):
        m = _FENCE.match(line)
        if in_fence is None and m:
            in_fence = m.group(1)[0]
        elif in_fence is not None and m and m.group(1)[0] == in_fence:
            in_fence = None
        elif in_fence is None:
            line = _LINK.sub(lambda mm: f"]({md_url(site_url, base, mm.group(1))})", line)
        out.append(line)
    return "\n".join(out)


def _quote(text: str) -> str:
    return "\n".join(f"> {ln}" if ln else ">" for ln in text.rstrip("\n").split("\n"))


def flatten(nodes: list[Component | Chunk], site_url: str, base: str) -> str:
    parts: list[str] = []
    for n in nodes:
        if isinstance(n, Chunk):
            parts.append(_rewrite_links(n.text, site_url, base).rstrip("\n"))
            continue
        inner = flatten(n.children, site_url, base)
        if n.name in CALLOUTS:
            parts.append(f"> [!{_ALERT[n.name]}]\n>\n{_quote(inner)}")
        elif n.name == "CardGroup":
            parts.append(inner)
        elif n.name == "Card":
            title = n.attrs["title"]
            body = " ".join(inner.split())
            href = n.attrs.get("href")
            head = f"[{title}]({md_url(site_url, base, href)})" if href else f"**{title}**"
            parts.append(f"- {head}: {body}" if body else f"- {head}")
        elif n.name == "Steps":
            steps = [c for c in n.children if isinstance(c, Component)]
            for i, s in enumerate(steps, 1):
                body = flatten(s.children, site_url, base)
                parts.append(f"**Step {i}: {s.attrs['title']}**\n\n{body}")
        elif n.name == "Accordion":
            parts.append(f"**{n.attrs['title']}**\n\n{inner}")
        else:  # CodeGroup, AccordionGroup: the children carry it
            parts.append(inner)
    return "\n\n".join(p for p in parts if p.strip())


def page_markdown(page: Page, site_url: str, base: str) -> str:
    body = flatten(page.body, site_url, base)
    return (f"> ## Documentation index\n> Fetch the complete documentation index at: "
            f"{site_url}{base}/llms.txt\n\n# {page.title}\n\n> {page.description}\n\n{body}\n")


def llms_txt(name: str, description: str, pages: list[Page], site_url: str, base: str) -> str:
    lines = [f"# {name}", "", f"> {description}", ""]
    for p in pages:
        lines.append(f"- [{p.title}]({site_url}{base}/{p.slug}.md): {p.description}")
    return "\n".join(lines) + "\n"


def llms_full_txt(name: str, description: str, pages: list[Page], site_url: str,
                  base: str) -> str:
    out = [f"# {name}\n\n> For an index of this content, see {site_url}{base}/llms.txt\n\n"
           f"> {description}\n"]
    for p in pages:
        src = f"{site_url}{base}/" if p.slug == "index" else f"{site_url}{base}/{p.slug}"
        out.append(f"# {p.title}\nSource: {src}\n\n{p.description}\n\n"
                   f"{flatten(p.body, site_url, base)}\n")
    return "\n\n".join(out)
