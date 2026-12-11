"""Every docs-site URL written anywhere in the repo must name a real page.

These are the outward-facing pointers: `[project.urls]` rendered on PyPI,
`homepage` on npm, the `llms.txt` files shipped inside installed artifacts, module
docstrings, Rust crate docs. An agent that never clones the repo follows one of
them or reverse-engineers the package instead, so a pointer that 404s is worse than
none. Both failure modes have happened: every URL once omitted the `/docs` prefix
(all 135 of them 404'd), and one named a page that never existed.

The builder already knows every page, section root and heading id, so the URLs are
resolved against the site it just built, anchors included. Resolution is static: CI
needs no network.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

# Files the builder writes that have no page source.
_GENERATED = {"llms.txt", "llms-full.txt", "sitemap.xml"}


def _tracked_text_files(repo_root: Path) -> list[Path]:
    """Every git-tracked text file, listed rather than content-searched.

    Deliberately NOT `git grep`: `.gitattributes` marks `**/llms.txt` as `-diff`,
    which makes git treat them as binary, and `git grep -I` then skips every one.
    Those files ARE the pointers this check exists for, so a git-grep scan is green
    because it is blind. That already cost one silent miss: a URL rewrite driven by
    `git grep -lI` updated 89 files and skipped all 31 llms.txt.
    """
    out = subprocess.run(["git", "ls-files", "-z"], cwd=repo_root,
                         capture_output=True, text=True, check=False)
    if out.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {out.stderr.strip()}")
    files: list[Path] = []
    for rel in out.stdout.split("\0"):
        if not rel:
            continue
        p = repo_root / rel
        try:
            if not p.is_file() or p.stat().st_size > 2_000_000:
                continue
            if b"\0" in p.read_bytes()[:8192]:
                continue
        except OSError:
            continue
        files.append(p)
    return files


def check_repo_urls(repo_root: Path, site_url: str, base: str, pages: set[str],
                    section_roots: set[str], anchors: dict[str, set[str]]) -> list[str]:
    host = site_url.split("://", 1)[-1].rstrip("/")
    prefix = f"{site_url.rstrip('/')}{base}/"
    # A bare host (no path, or just "/") is fine: the root redirects to the docs home.
    url_re = re.compile(rf"https?://{re.escape(host)}/[A-Za-z0-9._/#-]+")
    problems: list[str] = []
    seen = llms_with_urls = 0
    for path in _tracked_text_files(repo_root):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if host not in text:
            continue
        where = path.relative_to(repo_root).as_posix()
        if path.name == "llms.txt":
            llms_with_urls += 1
        for m in url_re.finditer(text):
            url = m.group(0).rstrip(".,);:'\"")
            seen += 1
            if not url.startswith(prefix):
                problems.append(f"{where}: {url} -- the site is served under {base}, "
                                f"so this 404s (want {prefix}...)")
                continue
            rel, _, anchor = url[len(prefix):].partition("#")
            rel = rel.strip("/")
            if rel.endswith(".md"):
                rel = rel[:-3]
            slug = rel or "index"
            if rel in _GENERATED:
                continue
            if slug not in pages and slug not in section_roots:
                problems.append(f"{where}: {url} -- no such docs page")
            elif anchor and slug in anchors and anchor not in anchors[slug]:
                problems.append(f"{where}: {url} -- page {slug!r} has no heading "
                                f"with id {anchor!r}")
    if not seen:
        problems.append(f"found no {host} URLs at all -- the repo scan is broken")
    if llms_with_urls < 10:
        # ~30 shipped llms.txt files carry docs URLs. Reading almost none of them means
        # the file walk is excluding them again, not that the repo shrank.
        problems.append(f"only {llms_with_urls} llms.txt file(s) carried a docs URL -- the "
                        "scan is skipping them (last time: git grep -I treating them as binary)")
    return problems
