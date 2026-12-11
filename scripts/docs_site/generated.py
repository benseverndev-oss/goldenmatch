"""Fill `{/* generated: <name> */}` placeholders with content rendered from code.

Some reference pages are tables derived from the code itself: config knobs, the
cross-package surface, native kernels. They used to be committed, so any change to
the code they describe went red until someone re-ran a generator and committed the
output. Now the page in docs-site/ carries only its hand-written prose and a
placeholder line, and the build renders the table from the code it ships with. The
generated text never lives in git, so it cannot go stale.

A placeholder is one line on its own:

    {/* generated: config-matrix:goldenmatch */}

The config matrices introspect the packages' pydantic models, so a build of the
real site needs the workspace installed (`uv run python scripts/build_docs_site.py`).
Generators are imported only when a page asks for one, so building a site with no
placeholders needs nothing extra.
"""
from __future__ import annotations

import re
from collections.abc import Callable

PLACEHOLDER = re.compile(r"^\{/\* generated: ([a-z0-9:_-]+) \*/\}[ \t]*$", re.MULTILINE)


def _config_matrix(pkg: str) -> str:
    from config_matrix import REGISTRY
    from config_matrix.render import render_body

    if pkg not in REGISTRY:
        raise KeyError(f"no config-matrix spec for {pkg!r} (known: {', '.join(REGISTRY)})")
    return render_body(REGISTRY[pkg])


def _native(pkg: str) -> str:
    import gen_native_docs

    return gen_native_docs.render_components(pkg)


def _config_linter(_: str) -> str:
    from goldenmatch.core.config_lint.docgen import render_lint_docs

    return render_lint_docs()


def _api_surface(_: str) -> str:
    import gen_api_surface

    return gen_api_surface.render_table()


def _suite_matrix(_: str) -> str:
    import gen_suite_matrix

    return gen_suite_matrix.render()


def _thesis_weaknesses(_: str) -> str:
    import gen_thesis_weaknesses

    return gen_thesis_weaknesses.render()


# placeholder kind -> renderer(argument after the colon, "" when there is none)
RENDERERS: dict[str, Callable[[str], str]] = {
    "config-matrix": _config_matrix,
    "config-linter": _config_linter,
    "native": _native,
    "api-surface": _api_surface,
    "suite-matrix": _suite_matrix,
    "thesis-weaknesses": _thesis_weaknesses,
}


class GenerateError(Exception):
    pass


def fill(text: str) -> str:
    """Replace every placeholder in a page's source with its rendered content."""
    def sub(m: re.Match[str]) -> str:
        name = m.group(1)
        kind, _, arg = name.partition(":")
        fn = RENDERERS.get(kind)
        if fn is None:
            raise GenerateError(f"unknown generated block {name!r} "
                                f"(known kinds: {', '.join(sorted(RENDERERS))})")
        try:
            return fn(arg).strip("\n")
        except ModuleNotFoundError as e:
            raise GenerateError(
                f"generated block {name!r} needs {e.name!r}, which is not installed. "
                "Build inside the workspace: uv run python scripts/build_docs_site.py"
            ) from e
        except Exception as e:  # a broken generator must name the block it broke
            raise GenerateError(f"generated block {name!r} failed: "
                                f"{type(e).__name__}: {e}") from e

    return PLACEHOLDER.sub(sub, text)
