"""Parse a docs-site page: YAML frontmatter + Markdown + a closed set of components.

The source format is the MDX subset docs-site/ actually uses, not general MDX.
There are no imports, no expressions and no arbitrary JSX: a page is Markdown with
block-level component tags from COMPONENTS, each on its own line, plus
`{/* ... */}` comments (the generated-block markers). Anything outside that set
is a hard error, which is what makes `--check` a validator and not just a
renderer: a typo'd tag or an attribute the builder would silently drop fails
the build instead of shipping a page that renders wrong.

The parser is line-based. It tracks fenced code so a `<Note>` inside a code
block stays code, and it builds a tree of Component nodes whose leaves are
Markdown chunks (lists of source lines). Rendering the tree is someone else's
job (html.py, markdown.py).
"""
from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass, field

import yaml

# name -> allowed attributes. `icon` is accepted on Card and ignored: the old
# site used Font Awesome icon names, and an icon font is not worth its weight.
COMPONENTS: dict[str, frozenset[str]] = {
    "Note": frozenset(),
    "Info": frozenset(),
    "Tip": frozenset(),
    "Warning": frozenset(),
    "Card": frozenset({"title", "href", "icon"}),
    "CardGroup": frozenset({"cols"}),
    "Steps": frozenset(),
    "Step": frozenset({"title"}),
    "CodeGroup": frozenset(),
    "Accordion": frozenset({"title"}),
    "AccordionGroup": frozenset(),
}
CALLOUTS = ("Note", "Info", "Tip", "Warning")

# Which components may appear directly inside which. None = anywhere.
_PARENT: dict[str, frozenset[str] | None] = {
    "Card": None,
    "Step": frozenset({"Steps"}),
    "Accordion": None,
}
_ONLY_CHILD: dict[str, str] = {"Steps": "Step", "CardGroup": "Card", "AccordionGroup": "Accordion"}

_FENCE_OPEN = re.compile(r"^(\s*)(`{3,}|~{3,})(.*)$")
_ATTR = r"""[A-Za-z]+=(?:"[^"]*"|\{[^}]*\})"""
_TAG_LINE = re.compile(rf"^<(/?)([A-Z][A-Za-z]*)((?:\s+{_ATTR})*)\s*(/?)>$")
_ATTR_ITEM = re.compile(r"""([A-Za-z]+)=(?:"([^"]*)"|\{([^}]*)\})""")
_STRAY_TAG = re.compile(r"</?[A-Z][A-Za-z]*[\s/>]")
_INLINE_CODE = re.compile(r"(`+).*?\1")
_COMMENT = re.compile(r"\{/\*.*?\*/\}", re.DOTALL)


class MdxError(Exception):
    """A page that cannot be built. Carries file:line for the report."""

    def __init__(self, path: str, line: int, msg: str):
        super().__init__(f"{path}:{line}: {msg}")
        self.path, self.line, self.msg = path, line, msg


@dataclass
class Chunk:
    """A run of Markdown source lines, dedented, ready for a Markdown renderer."""

    text: str
    line: int  # 1-based line of the first source line, for error reports


@dataclass
class Component:
    name: str
    attrs: dict[str, str]
    line: int
    children: list[Component | Chunk] = field(default_factory=list)


@dataclass
class Page:
    slug: str  # "goldenmatch/overview", "index"
    path: str  # repo-relative source path, for error messages
    title: str
    description: str
    keywords: list[str]
    body: list[Component | Chunk]
    source_body: str  # body after frontmatter, comments stripped (for .md output)


def split_frontmatter(text: str, path: str) -> tuple[dict, str, int]:
    """Return (frontmatter, body, body_first_line)."""
    if not text.startswith("---\n"):
        raise MdxError(path, 1, "missing frontmatter (page must start with ---)")
    end = text.find("\n---\n", 4)
    if end == -1:
        raise MdxError(path, 1, "unterminated frontmatter block")
    raw = text[4:end]
    try:
        meta = yaml.safe_load(raw) or {}
    except yaml.YAMLError as e:
        raise MdxError(path, 1, f"frontmatter is not valid YAML: {e}") from None
    if not isinstance(meta, dict):
        raise MdxError(path, 1, "frontmatter must be a mapping")
    body_line = raw.count("\n") + 3
    return meta, text[end + 5 :], body_line


def strip_comments(body: str) -> str:
    """Drop `{/* ... */}` comments outside code fences, keeping line numbers stable."""
    out: list[str] = []
    fence: str | None = None
    buf: list[str] = []

    def flush() -> None:
        if buf:
            seg = "".join(buf)
            out.append(_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), seg))
            buf.clear()

    for line in body.splitlines(keepends=True):
        m = _FENCE_OPEN.match(line.rstrip("\n"))
        if fence is None and m:
            flush()
            fence = m.group(2)[0] * len(m.group(2))
            out.append(line)
        elif fence is not None:
            out.append(line)
            if line.strip().startswith(fence) and line.strip().strip(fence[0]) == "":
                fence = None
        else:
            buf.append(line)
    flush()
    return "".join(out)


def parse_body(body: str, path: str, first_line: int) -> list[Component | Chunk]:
    root = Component("__root__", {}, first_line)
    stack: list[Component] = [root]
    pending: list[str] = []
    pending_line = first_line
    fence: str | None = None

    def flush(next_line: int) -> None:
        nonlocal pending, pending_line
        text = textwrap.dedent("\n".join(pending)).strip("\n")
        if text.strip():
            stack[-1].children.append(Chunk(text + "\n", pending_line))
        pending = []
        pending_line = next_line

    for i, line in enumerate(body.split("\n")):
        lineno = first_line + i
        stripped = line.strip()
        if fence is not None:
            pending.append(line)
            if stripped.startswith(fence) and stripped.strip(fence[0]) == "":
                fence = None
            continue
        m = _FENCE_OPEN.match(line)
        if m:
            fence = m.group(2)[0] * len(m.group(2))
            if not pending:
                pending_line = lineno
            pending.append(line)
            continue
        tag = _TAG_LINE.match(stripped)
        if tag:
            closing, name, attr_src, selfclose = tag.groups()
            if name not in COMPONENTS:
                raise MdxError(path, lineno, f"unknown component <{name}> "
                               f"(known: {', '.join(sorted(COMPONENTS))})")
            flush(lineno + 1)
            if closing:
                if stack[-1].name != name:
                    want = stack[-1].name if len(stack) > 1 else "nothing open"
                    raise MdxError(path, lineno, f"</{name}> closes {want}")
                stack.pop()
                continue
            attrs: dict[str, str] = {}
            for am in _ATTR_ITEM.finditer(attr_src):
                key, sval, eval_ = am.groups()
                if key not in COMPONENTS[name]:
                    raise MdxError(path, lineno, f"<{name}> has no attribute {key!r} "
                                   f"(allowed: {sorted(COMPONENTS[name]) or 'none'})")
                attrs[key] = sval if sval is not None else eval_.strip()
            node = Component(name, attrs, lineno)
            parent = stack[-1]
            only = _ONLY_CHILD.get(parent.name)
            if only and name != only:
                raise MdxError(path, lineno, f"<{parent.name}> may only contain <{only}>")
            allowed = _PARENT.get(name)
            if allowed is not None and parent.name not in allowed:
                raise MdxError(path, lineno, f"<{name}> must be inside "
                               f"{' or '.join(f'<{p}>' for p in sorted(allowed))}")
            parent.children.append(node)
            if not selfclose:
                stack.append(node)
            continue
        # Not a tag line. A component tag anywhere else (mid-line, or with
        # unparseable attributes) would be silently printed as text: refuse it.
        if _STRAY_TAG.search(_INLINE_CODE.sub("", line)):
            raise MdxError(path, lineno, "component tag must sit alone on its own line "
                           f"with well-formed attributes: {stripped[:80]!r}")
        if not pending:
            pending_line = lineno
        pending.append(line)

    if fence is not None:
        raise MdxError(path, first_line, "unterminated code fence")
    if len(stack) > 1:
        open_ = stack[-1]
        raise MdxError(path, open_.line, f"<{open_.name}> is never closed")
    flush(0)
    _check_shapes(root, path)
    return root.children


def _check_shapes(node: Component, path: str) -> None:
    for child in node.children:
        if isinstance(child, Chunk):
            if node.name in _ONLY_CHILD:
                raise MdxError(path, child.line,
                               f"<{node.name}> may only contain <{_ONLY_CHILD[node.name]}>, "
                               "not loose text")
            continue
        if child.name == "CardGroup":
            cols = child.attrs.get("cols", "2")
            if cols not in {"1", "2", "3", "4"}:
                raise MdxError(path, child.line, f"<CardGroup cols> must be 1-4, got {cols!r}")
        if child.name in ("Step", "Accordion") and not child.attrs.get("title"):
            raise MdxError(path, child.line, f"<{child.name}> needs a title")
        if child.name == "Card" and not child.attrs.get("title"):
            raise MdxError(path, child.line, "<Card> needs a title")
        _check_shapes(child, path)


def parse_page(text: str, slug: str, path: str) -> Page:
    meta, body, body_line = split_frontmatter(text, path)
    for key in meta:
        if key not in {"title", "description", "keywords"}:
            raise MdxError(path, 1, f"unknown frontmatter key {key!r}")
    title = meta.get("title")
    desc = meta.get("description")
    if not isinstance(title, str) or not title.strip():
        raise MdxError(path, 1, "frontmatter needs a non-empty `title`")
    if not isinstance(desc, str) or not desc.strip():
        raise MdxError(path, 1, "frontmatter needs a non-empty `description`")
    kw = meta.get("keywords") or []
    if isinstance(kw, str):
        kw = [kw]
    body = strip_comments(body)
    return Page(
        slug=slug,
        path=path,
        title=title.strip(),
        description=" ".join(desc.split()),
        keywords=[str(k) for k in kw],
        body=parse_body(body, path, body_line),
        source_body=body,
    )
