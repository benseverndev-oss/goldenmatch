#!/usr/bin/env python3
"""Compare a release.yml dry run's artifacts with what is already published.

The release manifest is seeded from the version files, which match the
registries, so a dry run builds the SAME version that is live. Any difference
in the artifact set, the files inside an artifact, Requires-Dist / npm
dependencies, exports or entry points is therefore a real packaging change
from the old pipeline, not version noise. File contents, RECORD and the
generator line are ignored (they change on every rebuild).

    python scripts/release_compare.py <component> --run <dry-run-run-id>

Downloads `dist-<component>*` from the run (gh CLI) and the published files from
PyPI, npm or crates.io (public APIs, no credentials). Exit 0 = no differences,
1 = differences listed, 2 = could not compare.

Spec: docs/superpowers/specs/2026-12-07-release-pipeline-rebuild-design.md
"""

from __future__ import annotations

import argparse
import email.parser
import json
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).parent))

from check_release_registry import REGISTRY, version_of  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
UA = {"User-Agent": "goldenmatch-release-compare/1.0"}
# Files whose presence is expected but whose content is volatile per build.
_VOLATILE = ("/RECORD", "/WHEEL", "PKG-INFO", ".cargo_vcs_info.json", "Cargo.toml.orig")
NPM_FIELDS = (
    "dependencies",
    "peerDependencies",
    "optionalDependencies",
    "exports",
    "main",
    "module",
    "types",
    "bin",
    "files",
    "engines",
)


def _wheel(path: pathlib.Path) -> dict:
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        meta_name = next(n for n in names if n.endswith(".dist-info/METADATA"))
        meta = email.parser.Parser().parsestr(z.read(meta_name).decode("utf-8"))
        ep_name = next((n for n in names if n.endswith(".dist-info/entry_points.txt")), None)
        ep = z.read(ep_name).decode("utf-8").strip() if ep_name else ""
    return {
        "files": sorted(n for n in names if not n.endswith(_VOLATILE)),
        "requires": sorted(meta.get_all("Requires-Dist") or []),
        "entry_points": ep,
    }


def _tar_members(path: pathlib.Path) -> list[tuple[str, tarfile.TarFile, tarfile.TarInfo]]:
    t = tarfile.open(path, "r:*")
    return [(m.name, t, m) for m in t.getmembers() if m.isfile()]


def _strip_top(name: str) -> str:
    return name.split("/", 1)[1] if "/" in name else name


def _tarball(path: pathlib.Path) -> dict:
    members = _tar_members(path)
    files = sorted(_strip_top(n) for n, _, _ in members if not _strip_top(n).endswith(_VOLATILE))
    out: dict = {"files": files}
    for n, t, m in members:
        if _strip_top(n) == "package.json" and n.startswith("package/"):
            f = t.extractfile(m)
            pj = json.loads(f.read()) if f else {}
            out["npm"] = {k: pj.get(k) for k in NPM_FIELDS if k in pj}
    return out


def summarize(path: pathlib.Path) -> dict:
    """A comparable summary of one artifact (wheel, sdist, npm tarball or .crate)."""
    if path.suffix == ".whl":
        return _wheel(path)
    return _tarball(path)


def _list_diff(label: str, built: list, pub: list) -> list[str]:
    out = []
    missing = sorted(set(pub) - set(built))
    extra = sorted(set(built) - set(pub))
    if missing:
        out.append(
            f"{label}: missing from the new build: {', '.join(missing[:20])}"
            + (f" (+{len(missing) - 20} more)" if len(missing) > 20 else "")
        )
    if extra:
        out.append(
            f"{label}: only in the new build: {', '.join(extra[:20])}"
            + (f" (+{len(extra) - 20} more)" if len(extra) > 20 else "")
        )
    return out


def diff_sets(built: dict[str, dict], published: dict[str, dict]) -> list[str]:
    """Differences between two {artifact filename: summary} maps."""
    out = []
    for name in sorted(set(published) - set(built)):
        out.append(f"{name}: published but not built")
    for name in sorted(set(built) - set(published)):
        out.append(f"{name}: built but not published")
    for name in sorted(set(built) & set(published)):
        b, p = built[name], published[name]
        out += _list_diff(f"{name} files", b["files"], p["files"])
        if b.get("requires") != p.get("requires"):
            out += _list_diff(f"{name} Requires-Dist", b.get("requires", []), p.get("requires", []))
        if b.get("entry_points", "") != p.get("entry_points", ""):
            out.append(
                f"{name}: entry points differ:\n  built: {b.get('entry_points')!r}\n"
                f"  published: {p.get('entry_points')!r}"
            )
        for k in sorted(set(b.get("npm", {})) | set(p.get("npm", {}))):
            if b.get("npm", {}).get(k) != p.get("npm", {}).get(k):
                out.append(
                    f"{name}: package.json {k} differs:\n  built: {b['npm'].get(k)!r}\n"
                    f"  published: {p['npm'].get(k)!r}"
                )
    return out


# ---- network side (not unit-tested; thin) ---------------------------------


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        return json.load(r)


def _download(url: str, dest: pathlib.Path) -> pathlib.Path:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=300) as r:
        dest.write_bytes(r.read())
    return dest


def fetch_published(
    component: str, comp: dict, version: str, into: pathlib.Path
) -> list[pathlib.Path]:
    into.mkdir(parents=True, exist_ok=True)
    kind = comp["kinds"][0]
    if kind in ("python", "native"):
        rel = _get_json(f"https://pypi.org/pypi/{component}/{version}/json")
        return [_download(u["url"], into / u["filename"]) for u in rel["urls"]]
    if kind == "js":
        npm_name = json.loads((ROOT / comp["path"] / "package.json").read_text(encoding="utf-8"))[
            "name"
        ]
        meta = _get_json(f"https://registry.npmjs.org/{npm_name}/{version}")
        return [_download(meta["dist"]["tarball"], into / f"{npm_name}.tgz")]
    if kind == "crate":
        return [
            _download(
                f"https://crates.io/api/v1/crates/{component}/{version}/download",
                into / f"{component}-{version}.crate",
            )
        ]
    raise SystemExit(f"{component}: kind {kind} has no published baseline to compare in wave 1")


def fetch_built(component: str, run_id: str, into: pathlib.Path) -> list[pathlib.Path]:
    subprocess.run(
        ["gh", "run", "download", run_id, "--pattern", f"dist-{component}*", "--dir", str(into)],
        check=True,
        cwd=ROOT,
    )
    return [p for p in into.rglob("*") if p.is_file()]


def _key(path: pathlib.Path, kind: str) -> str:
    # pnpm pack and the registry name the tarball differently; there is one per package.
    return "package.tgz" if kind == "js" else path.name


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("component")
    ap.add_argument("--run", required=True, help="release.yml dry-run run id")
    args = ap.parse_args(argv)
    reg = json.loads((ROOT / REGISTRY).read_text(encoding="utf-8"))["components"]
    if args.component not in reg:
        print(f"unknown component {args.component}", file=sys.stderr)
        return 2
    comp = reg[args.component]
    kind = comp["kinds"][0]
    version = version_of(ROOT / comp["path"], kind)
    with tempfile.TemporaryDirectory() as tmp:
        t = pathlib.Path(tmp)
        try:
            built = fetch_built(args.component, args.run, t / "built")
            pub = fetch_published(args.component, comp, version, t / "pub")
        except Exception as e:  # noqa: BLE001 -- report, exit 2: could not compare
            print(f"::error::could not compare {args.component}: {e}", file=sys.stderr)
            return 2
        if not built:
            print(
                f"::error::run {args.run} has no dist-{args.component}* artifacts", file=sys.stderr
            )
            return 2
        diffs = diff_sets(
            {_key(p, kind): summarize(p) for p in built}, {_key(p, kind): summarize(p) for p in pub}
        )
    print(f"{args.component} {version}: {len(built)} built vs {len(pub)} published artifact(s)")
    for d in diffs:
        print(f"  - {d}")
    print("  no packaging differences" if not diffs else f"\n{len(diffs)} difference(s)")
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
