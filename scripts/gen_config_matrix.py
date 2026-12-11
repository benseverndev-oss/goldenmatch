"""Config-matrix tooling: print a package's generated matrix, gate the prose, build the manifest.

  python scripts/gen_config_matrix.py --print [pkg]         # print the generated matrix markdown
  python scripts/gen_config_matrix.py --refs  [pkg|all]     # exit 1 if a doc names a dead env knob OR omits a canonical scorer/strategy/...
  python scripts/gen_config_matrix.py --coverage [pkg|all]  # report NL-explanation coverage per package
  python scripts/gen_config_matrix.py --manifest            # regenerate the agent-navigation JSON (all packages)
  python scripts/gen_config_matrix.py --manifest-check      # exit 1 if the agent manifest is stale

The agent manifest (docs/agent-manifest.json) is a structured-JSON view of the
SAME live surface these docs render from -- so agents can look up config /
vocabularies / CLI / MCP tools / env knobs without grepping. It needs all six
packages importable, so it lives outside the per-package --check legs; its gate
home is scripts/test_config_matrix.py (the full-workspace goldenmatch leg).

Each suite package's config surface (pydantic tree / constructor kwargs / vocab
constants / <PREFIX>_* env scan) is the source of truth. The matrix itself is not
committed: docs-site/<pkg>/config-matrix.mdx holds the hand-written intro and a
`{/* generated: config-matrix:<pkg> */}` placeholder, which the docs-site builder
fills at build time. `--refs` still gates the hand-written prose pages, which can
name a knob that no longer exists or miss one that does.
"""
from __future__ import annotations

import sys

from config_matrix import REGISTRY
from config_matrix.coverage import coverage, format_report
from config_matrix.crossref import stale_env_refs, undocumented_vocab
from config_matrix.manifest import MANIFEST_PATH, manifest_is_current, write_manifest
from config_matrix.render import render_body


def _targets(argv: list[str]) -> list[str]:
    names = [a for a in argv if not a.startswith("-")]
    if not names or names == ["all"]:
        return list(REGISTRY)
    for n in names:
        if n not in REGISTRY:
            raise SystemExit(f"unknown package '{n}'; known: {', '.join(REGISTRY)}")
    return names


def main(argv: list[str]) -> int:
    if "--print" in argv:
        for name in _targets(argv):
            print(render_body(REGISTRY[name]))
        return 0
    if "--refs" in argv:
        bad = []
        for name in _targets(argv):
            env_hits = stale_env_refs(REGISTRY[name])
            doc_gaps = undocumented_vocab(REGISTRY[name])
            bad += env_hits + doc_gaps
            for h in env_hits:
                print(f"::error file={h.page},line={h.line_no}::{h.token} is documented "
                      f"in {h.page} but is not read anywhere in {name}'s source "
                      f"(removed/renamed knob?). Fix the doc or add to env_allow.",
                      file=sys.stderr)
            for h in doc_gaps:
                print(f"::error file={h.page}::{h.token} is a live {name} config value "
                      f"but is not documented in {h.page}. Add it (propagate the new knob "
                      f"to its reference doc).", file=sys.stderr)
            if not env_hits and not doc_gaps:
                print(f"OK    {name}: docs reference only live knobs + cover the canonical set")
        return 1 if bad else 0
    if "--coverage" in argv:
        for name in _targets(argv):
            print(format_report(name, coverage(REGISTRY[name])))
        return 0
    if "--manifest" in argv:
        for p in write_manifest():
            print(f"wrote {p}")
        return 0
    if "--manifest-check" in argv:
        if manifest_is_current():
            print(f"OK    agent manifest: {MANIFEST_PATH}")
            return 0
        print(f"STALE agent manifest: {MANIFEST_PATH}", file=sys.stderr)
        print("::error::agent manifest stale. Run: python scripts/gen_config_matrix.py --manifest",
              file=sys.stderr)
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
