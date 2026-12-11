#!/usr/bin/env python3
"""Render the component table on each per-package native-acceleration page.

  python scripts/gen_native_docs.py               # print every package's table
  python scripts/gen_native_docs.py -p infermap   # one package

The table on ``docs-site/<pkg>/native.mdx`` comes from that package's
``_native_loader.py``: the ``_COMPONENT_SYMBOLS`` map (component -> kernel
symbol(s)), the ``_GATED_ON`` byte-exact sign-off set, and the ``_FALLBACK_ONLY``
known-divergent set. The page holds the hand-written prose and a
``{/* generated: native:<pkg> */}`` placeholder that the docs-site builder fills at
build time, so the reference-mode gate and the page cannot drift.

Parsing is static (``ast`` only, stdlib) so the generator runs in the docs job
without importing the packages or building any wheel.
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs-site"

# --- per-package metadata (source of truth: the loaders + pyproject extras) ---
PACKAGES: dict[str, dict[str, str]] = {
    "goldenmatch": {
        "product": "GoldenMatch",
        "loader": "packages/python/goldenmatch/goldenmatch/core/_native_loader.py",
        "env": "GOLDENMATCH_NATIVE",
        "pip_extra": "goldenmatch[native]",
        "wheel": "goldenmatch-native",
        "in_tree_mod": "goldenmatch._native",
        "wheel_mod": "goldenmatch_native._native",
        "crate": "packages/rust/extensions/native",
        "extra_note": (
            "The Fellegi-Sunter block-scoring path has its own gate, "
            "`GOLDENMATCH_FS_NATIVE` (default-on; the Rust rapidfuzz path is the "
            "reference, `=0` forces the pure-Python fallback)."
        ),
    },
    "goldenflow": {
        "product": "GoldenFlow",
        "loader": "packages/python/goldenflow/goldenflow/core/_native_loader.py",
        "env": "GOLDENFLOW_NATIVE",
        "pip_extra": "goldenflow[native]",
        "wheel": "goldenflow-native",
        "in_tree_mod": "goldenflow._native",
        "wheel_mod": "goldenflow_native._native",
        "crate": "packages/rust/extensions/native-flow",
        "extra_note": "",
    },
    "infermap": {
        "product": "InferMap",
        "loader": "packages/python/infermap/infermap/_native_loader.py",
        "env": "INFERMAP_NATIVE",
        "pip_extra": "infermap[native]",
        "wheel": "infermap-native",
        "in_tree_mod": "infermap._native",
        "wheel_mod": "infermap_native._native",
        "crate": "packages/rust/extensions/infermap-native",
        "extra_note": "",
    },
}


# --- static extraction ------------------------------------------------------
def _lit(node: ast.AST):
    """Evaluate a literal-ish node, including ``frozenset({...})`` / ``set({...})``
    wrappers the loaders use (which ``ast.literal_eval`` rejects)."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Set):
        return {_lit(e) for e in node.elts}
    if isinstance(node, ast.Tuple):
        return tuple(_lit(e) for e in node.elts)
    if isinstance(node, ast.List):
        return [_lit(e) for e in node.elts]
    if isinstance(node, ast.Dict):
        return {_lit(k): _lit(v) for k, v in zip(node.keys, node.values)}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("frozenset", "set"):
        return set(_lit(node.args[0])) if node.args else set()
    raise ValueError(f"unsupported node {ast.dump(node)}")


def _extract(loader_path: Path, required: set[str], optional: set[str]) -> dict:
    names = required | optional
    tree = ast.parse(loader_path.read_text(encoding="utf-8"))
    out: dict = {}
    for node in tree.body:  # module-level assignments only
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id in names:
                    out[tgt.id] = _lit(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id in names and node.value is not None:
                out[node.target.id] = _lit(node.value)
    missing = required - out.keys()
    if missing:
        raise SystemExit(f"::error::{loader_path}: could not extract {sorted(missing)}")
    return out


def _symbols_str(sym) -> str:
    """Render a component's symbol(s) as inline code (str or tuple/list)."""
    if isinstance(sym, (tuple, list)):
        return ", ".join(f"`{s}`" for s in sym)
    return f"`{sym}`"


# --- rendering --------------------------------------------------------------
def render_components(pkg: str) -> str:
    """The component table (and any fallback-only note) for one package's native page."""
    meta = PACKAGES[pkg]
    data = _extract(
        ROOT / meta["loader"],
        required={"_COMPONENT_SYMBOLS", "_GATED_ON"},
        optional={"_FALLBACK_ONLY"},
    )
    components: dict = data["_COMPONENT_SYMBOLS"]
    gated: set = data["_GATED_ON"]
    fallback: set = data.get("_FALLBACK_ONLY", set())
    env = meta["env"]

    body: list[str] = [
        "Each component maps to the native kernel symbol(s) its `auto` call site "
        "invokes (the *floor* symbol first — a component is native-capable when "
        "**any** listed symbol is present, so an older wheel stays wheel-skew "
        "safe). A ✓ in **Parity-signed** marks a component that cleared the "
        "byte-exact sign-off recorded in `_GATED_ON`.\n",
        "| Component | Kernel symbol(s) | Parity-signed |",
        "|---|---|---|",
    ]
    for comp, sym in components.items():
        mark = "✓" if comp in gated else ""
        body.append(f"| `{comp}` | {_symbols_str(sym)} | {mark} |")
    body.append("")

    if fallback:
        listed = ", ".join(f"`{c}`" for c in sorted(fallback))
        body.append(
            f"**Kept pure-Python under `auto` ({env} reference-mode):** {listed}. "
            "These carry (or could bind) a native symbol that is known to diverge "
            "from the pure-Python reference, so they stay on the fallback path "
            f"until their parity battery is green — reachable only via `{env}=1`.\n"
        )
    return "\n".join(body).rstrip() + "\n"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-p", "--package", choices=[*PACKAGES, "all"], default="all")
    args = ap.parse_args(argv)
    for pkg in list(PACKAGES) if args.package == "all" else [args.package]:
        print(f"## {pkg}\n\n{render_components(pkg)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
