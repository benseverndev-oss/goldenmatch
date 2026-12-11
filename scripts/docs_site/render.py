"""Render a parsed page (mdx.Page) to an HTML fragment, plus its TOC and links.

One RenderEnv per page carries the state that spans the page's Markdown chunks:
heading slugs (so a repeated heading gets `-1`, `-2`), the table of contents,
every internal link (checked by build.py once all pages exist), and whether the
page needs the mermaid runtime.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

from markdown_it import MarkdownIt
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

from .mdx import CALLOUTS, Chunk, Component, MdxError, Page

# Fence languages rendered without a lexer. Anything else must name a real
# Pygments lexer, so a typo'd language fails the build instead of quietly
# losing its highlighting.
_PLAIN_LANGS = {"", "text", "txt", "plain", "plaintext", "output", "console-output", "csv", "tsv"}

# Raw HTML a page may use (Markdown has no syntax for these). Anything else is
# refused: an unknown tag is far more often a placeholder like <path> that
# escaped its backticks than intended markup.
_ALLOWED_HTML = {"details", "summary", "br", "sup", "sub", "kbd", "abbr"}
_HTML_TAG = re.compile(r"</?([A-Za-z][A-Za-z0-9-]*)")

_EXPLICIT_ID = re.compile(r"\s*\{#([A-Za-z0-9_-]+)\}\s*$")
_FORMATTER = HtmlFormatter(nowrap=True)


@dataclass
class Link:
    page: str  # slug of the page the link is on
    line: int
    target: str  # slug it points at ("" = same page)
    anchor: str  # "" = none
    raw: str


@dataclass
class RenderEnv:
    page: Page
    base: str  # "/docs"
    slugs: dict[str, int] = field(default_factory=dict)
    toc: list[tuple[int, str, str]] = field(default_factory=list)  # (level, id, text)
    links: list[Link] = field(default_factory=list)
    assets: list[tuple[int, str]] = field(default_factory=list)  # (line, path)
    mermaid: bool = False
    line_offset: int = 0


# --------------------------------------------------------------------------- slugs

def _curl_quotes(t: str) -> str:
    """The quote curling the old site applied before slugging (smartypants-like)."""
    t = re.sub(r"(?<=\w)'(?=\w)", "’", t)
    t = re.sub(r"(?:(?<=^)|(?<=[\s(\[]))'", "‘", t).replace("'", "’")
    t = re.sub(r'(?<=[\s(\[])"', "“", t).replace('"', "”")
    return t


def _slug_segment(t: str) -> str:
    t = _curl_quotes(t.lower())
    t = re.sub(r"[^\w&+/“”‘’—–-]", "-", t)
    return re.sub(r"-{2,}", "-", t)


def heading_slug(segments: list[str]) -> str:
    """Anchor id for a heading, from its text and inline-code segments.

    Reproduces the ids the Mintlify-hosted site generated (checked against all
    924 of its anchors when the site moved; 921 match, and nothing links to the
    other three), so `page#anchor` links already out in the world keep working.
    Each segment is slugged on its own and the results concatenated, which is
    why `dedupe_df()`: DataFrame gives `dedupe_df--dataframe`.
    """
    return "".join(_slug_segment(s) for s in segments).strip("-") or "section"


# --------------------------------------------------------------------- markdown-it

def _new_md() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": True, "linkify": False, "typographer": False})
    md.enable(["table", "strikethrough"])
    md.add_render_rule("fence", _render_fence)
    md.add_render_rule("code_block", _render_code_block)
    md.add_render_rule("table_open", lambda *a: '<div class="table-wrap"><table>\n')
    md.add_render_rule("table_close", lambda *a: "</table></div>\n")
    md.core.ruler.push("docs_headings", _headings_rule)
    md.core.ruler.push("docs_links", _links_rule)
    md.core.ruler.push("docs_html", _html_rule)
    return md



def _line(env: RenderEnv, tok) -> int:
    return env.line_offset + (tok.map[0] if tok.map else 0)


def _headings_rule(state) -> None:
    env: RenderEnv = state.env["r"]
    toks = state.tokens
    for i, tok in enumerate(toks):
        if tok.type != "heading_open":
            continue
        inline = toks[i + 1]
        explicit = None
        kids = inline.children or []
        if kids and kids[-1].type == "text":
            m = _EXPLICIT_ID.search(kids[-1].content)
            if m:
                explicit = m.group(1)
                kids[-1].content = kids[-1].content[: m.start()]
                inline.content = _EXPLICIT_ID.sub("", inline.content)
        segments = [k.content for k in kids if k.type in ("text", "code_inline")]
        base = explicit or heading_slug(segments)
        n = env.slugs.get(base, 0)
        hid = base if n == 0 else f"{base}-{n}"
        env.slugs[base] = n + 1
        tok.attrSet("id", hid)
        level = int(tok.tag[1])
        text = "".join(k.content for k in kids if k.type in ("text", "code_inline"))
        if level in (2, 3):
            env.toc.append((level, hid, text.strip()))


def _html_rule(state) -> None:
    env: RenderEnv = state.env["r"]
    for tok in state.tokens:
        found = []
        if tok.type == "html_block":
            found.append((tok, tok.content))
        elif tok.type == "inline" and tok.children:
            found.extend((tok, c.content) for c in tok.children if c.type == "html_inline")
        for owner, raw in found:
            for name in _HTML_TAG.findall(raw):
                if name.lower() not in _ALLOWED_HTML:
                    raise MdxError(env.page.path, _line(env, owner),
                                   f"raw HTML <{name}> is not allowed (allowed: "
                                   f"{', '.join(sorted(_ALLOWED_HTML))}); if it is a "
                                   "placeholder, put it in backticks")


def _resolve_href(href: str, env: RenderEnv, line: int) -> str:
    """Rewrite one internal href to its served URL, and record it for checking."""
    if href.startswith("#"):
        env.links.append(Link(env.page.slug, line, "", href[1:], href))
        return href
    if not href.startswith("/") or href.startswith("//"):
        return href
    path, _, anchor = href.partition("#")
    rel = path.strip("/")
    if "." in rel.rsplit("/", 1)[-1]:  # a file: /favicon.svg, /images/x.png
        env.assets.append((line, rel))
        return f"{env.base}/{rel}"
    env.links.append(Link(env.page.slug, line, rel or "index", anchor, href))
    url = f"{env.base}/{rel}/" if rel else f"{env.base}/"
    return url + (f"#{anchor}" if anchor else "")


def _links_rule(state) -> None:
    env: RenderEnv = state.env["r"]
    for tok in state.tokens:
        if tok.type != "inline" or not tok.children:
            continue
        line = _line(env, tok)
        for child in tok.children:
            if child.type == "link_open":
                child.attrSet("href", _resolve_href(child.attrGet("href") or "", env, line))
            elif child.type == "image":
                src = child.attrGet("src") or ""
                if src.startswith("/") and not src.startswith("//"):
                    env.assets.append((line, src.strip("/")))
                    child.attrSet("src", f"{env.base}/{src.strip('/')}")
                child.attrSet("loading", "lazy")


def _split_info(info: str) -> tuple[str, str]:
    parts = info.strip().split(None, 1)
    lang = parts[0].lower() if parts else ""
    title = parts[1].strip() if len(parts) > 1 else ""
    return lang, title


def highlight_code(code: str, lang: str, env: RenderEnv, line: int) -> str:
    if lang in _PLAIN_LANGS:
        return html.escape(code)
    try:
        lexer = get_lexer_by_name(lang)
    except ClassNotFound:
        raise MdxError(env.page.path, line, f"unknown code-fence language {lang!r}") from None
    return highlight(code, lexer, _FORMATTER)


def code_block_html(code: str, lang: str, title: str, env: RenderEnv, line: int) -> str:
    if lang == "mermaid":
        env.mermaid = True
        return f'<pre class="mermaid">{html.escape(code)}</pre>\n'
    body = highlight_code(code, lang, env, line)
    label = title or ("" if lang in _PLAIN_LANGS else lang)
    head = (f'<div class="code-head"><span class="code-title">{html.escape(label)}</span>'
            '<button class="copy" type="button" aria-label="Copy code">Copy</button></div>')
    return (f'<div class="code">{head}<pre><code class="language-{html.escape(lang or "text")}">'
            f"{body}</code></pre></div>\n")


def _render_fence(self, tokens, idx, options, env) -> str:
    tok = tokens[idx]
    lang, title = _split_info(tok.info)
    r = env["r"]
    return code_block_html(tok.content, lang, title, r, _line(r, tok))


def _render_code_block(self, tokens, idx, options, env) -> str:
    tok = tokens[idx]
    r = env["r"]
    return code_block_html(tok.content, "", "", r, _line(r, tok))


# ----------------------------------------------------------------------- components

_CALLOUT_ICON = {
    "Note": '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M8 7v4M8 4.5v.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
    "Info": '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M8 7v4M8 4.5v.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
    "Tip": '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 1.5a4.5 4.5 0 0 0-2.5 8.2V11h5V9.7A4.5 4.5 0 0 0 8 1.5zM6 13h4M6.5 14.5h3" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
    "Warning": '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 1.5 15 14H1z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M8 6v4M8 12v.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
}


def render_chunk(chunk: Chunk, env: RenderEnv) -> str:
    env.line_offset = chunk.line
    return MD.render(chunk.text, {"r": env})


def render_nodes(nodes: list[Component | Chunk], env: RenderEnv) -> str:
    return "".join(render_node(n, env) for n in nodes)


def render_node(node: Component | Chunk, env: RenderEnv) -> str:
    if isinstance(node, Chunk):
        return render_chunk(node, env)
    name, attrs = node.name, node.attrs
    inner = lambda: render_nodes(node.children, env)  # noqa: E731
    if name in CALLOUTS:
        kind = name.lower()
        return (f'<div class="callout callout-{kind}" role="note">'
                f'<span class="callout-icon">{_CALLOUT_ICON[name]}</span>'
                f'<div class="callout-body">{inner()}</div></div>\n')
    if name == "CardGroup":
        return f'<div class="card-group cols-{attrs.get("cols", "2")}">{inner()}</div>\n'
    if name == "Card":
        title = html.escape(attrs["title"])
        body = f'<div class="card-title">{title}</div><div class="card-body">{inner()}</div>'
        if attrs.get("href"):
            href = html.escape(_resolve_href(attrs["href"], env, node.line))
            return f'<a class="card" href="{href}">{body}</a>\n'
        return f'<div class="card">{body}</div>\n'
    if name == "Steps":
        return f'<ol class="steps">{inner()}</ol>\n'
    if name == "Step":
        title = html.escape(attrs["title"])
        return (f'<li class="step"><div class="step-title">{title}</div>'
                f'<div class="step-body">{inner()}</div></li>\n')
    if name == "AccordionGroup":
        return f'<div class="accordion-group">{inner()}</div>\n'
    if name == "Accordion":
        title = html.escape(attrs["title"])
        return (f'<details class="accordion"><summary>{title}</summary>'
                f'<div class="accordion-body">{inner()}</div></details>\n')
    if name == "CodeGroup":
        return _code_group(node, env)
    raise MdxError(env.page.path, node.line, f"no renderer for <{name}>")  # pragma: no cover


def _code_group(node: Component, env: RenderEnv) -> str:
    fences = []
    for child in node.children:
        if isinstance(child, Component):
            raise MdxError(env.page.path, child.line, "<CodeGroup> may only contain code fences")
        env.line_offset = child.line
        for tok in MD.parse(child.text, {"r": env}):
            if tok.type == "fence":
                fences.append(tok)
            elif tok.type not in ("paragraph_close",) and tok.content.strip():
                raise MdxError(env.page.path, _line(env, tok),
                               "<CodeGroup> may only contain code fences")
    if not fences:
        raise MdxError(env.page.path, node.line, "<CodeGroup> has no code fences")
    tabs, panels = [], []
    for i, tok in enumerate(fences):
        lang, title = _split_info(tok.info)
        label = html.escape(title or lang or f"Tab {i + 1}")
        sel = "true" if i == 0 else "false"
        tabs.append(f'<button type="button" role="tab" aria-selected="{sel}">{label}</button>')
        body = highlight_code(tok.content, lang, env, _line(env, tok))
        hidden = "" if i == 0 else " hidden"
        panels.append(f'<div class="code-panel" role="tabpanel"{hidden}><pre><code class="language-'
                      f'{html.escape(lang or "text")}">{body}</code></pre></div>')
    return (f'<div class="code code-group"><div class="code-head"><div class="code-tabs" role="tablist">'
            f'{"".join(tabs)}</div><button class="copy" type="button" aria-label="Copy code">Copy'
            f'</button></div>{"".join(panels)}</div>\n')


def render_page(page: Page, base: str) -> tuple[str, RenderEnv]:
    env = RenderEnv(page=page, base=base)
    return render_nodes(page.body, env), env


def pygments_css() -> str:
    light = HtmlFormatter(style="default").get_style_defs(":root .code pre")
    dark = HtmlFormatter(style="github-dark").get_style_defs(":root[data-theme='dark'] .code pre")
    # The dark style paints its own background; the theme owns code backgrounds.
    dark = re.sub(r"^.*\{ background: [^}]*\}\n?", "", dark, flags=re.MULTILINE)
    light = re.sub(r"^.*\{ background: [^}]*\}\n?", "", light, flags=re.MULTILINE)
    return light + "\n" + dark + "\n"


# Built last: the render rules it registers are defined above.
MD = _new_md()
