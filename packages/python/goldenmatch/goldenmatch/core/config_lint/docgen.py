"""Render the config-linter rules section FROM the rule registry.

The registry is the single source of truth: `docs-site/goldenmatch/config-linter.mdx`
holds the hand-written intro and a `{/* generated: config-linter */}` placeholder,
which the docs-site builder fills with `render_lint_docs()` at build time. A
finding's `rationale` and the doc body are the SAME string, so they cannot drift,
and the rendered rules are never committed.
"""
from __future__ import annotations

import goldenmatch.core.config_lint.rules  # noqa: F401 - populates the registry
from goldenmatch.core.config_lint.registry import all_rules

_CATEGORY_TITLES = {
    "blocking": "Blocking",
    "scoring": "Scoring",
    "scale": "Scale & backend",
}


def render_lint_docs() -> str:
    lines: list[str] = []
    current = None
    for rule in all_rules():
        if rule.category != current:
            current = rule.category
            lines.append(f"\n## {_CATEGORY_TITLES.get(current, current.title())}\n")
        lines.append(f"### {rule.title}\n")
        lines.append(f"**`{rule.id}`** · severity **{rule.severity.value}** · fires when {rule.fires_when}.\n")
        lines.append(f"{rule.rationale}\n")
    return "\n".join(lines).rstrip() + "\n"
