#!/usr/bin/env python3
"""Move a release-please branch onto current main, release commit on top.

release-please rebuilds a release PR from main only when the PR's own content
(changelog, version) changes. A fix that lands on main afterwards, the docs
sweep the goldenmatch release gate waits for (#3442 / #3478), never reaches the
branch, so its required check stays red until someone rebases by hand.

release.yml's `release-pr-docs` job calls this on an open release branch that
is behind main and whose `ci-required` failed. It replays the branch's own
commits onto main with cherry-pick (not a merge, and not `git rebase`):

* The commits it pushes are only the branch's own (the release commit, plus any
  hand edit), each new and none touching `.github/workflows/`. A merge commit
  would carry main's workflow edits as its diff, which a GitHub App token
  without the `workflows` permission is refused permission to push.
* The previous `docs: regenerate derived docs for the release` commit is
  dropped, not replayed: the job regenerates those files on the new base, and
  replaying stale generated output is what would conflict.
* Two files every release commit shares with main resolve by rule. The
  manifest is main's copy with the keys this release changed set to its
  values (adjacent components' lines conflict textually but never in meaning).
  uv.lock takes main's copy; the job's `uv lock` step re-derives the bumped
  member's version from its pyproject right after.

Any other conflict is a real one: the branch is restored as it was, and the
result says so; the job then refreshes the lock and docs without moving it.

Usage: release_branch_rebase.py --onto origin/main [--output $GITHUB_OUTPUT]
Writes result=rebased|current|conflict. Run inside the checked-out branch, with
full history and a committer identity configured.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

DOCS_SUBJECT = "docs: regenerate derived docs for the release"
MANIFEST = ".release-please-manifest.json"
LOCK = "uv.lock"


def git(*args: str, check: bool = True) -> str:
    out = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    if check and out.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed ({out.returncode}):\n{out.stderr}")
    return out.stdout


def _is_ancestor(a: str, b: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", a, b], check=False).returncode == 0


def _show_json(rev: str, path: str) -> dict:
    out = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True, text=True)
    return json.loads(out.stdout) if out.returncode == 0 else {}


def resolve_manifest(commit: str) -> None:
    """HEAD's manifest with the keys `commit` changed set to `commit`'s values."""
    before, after = _show_json(f"{commit}^", MANIFEST), _show_json(commit, MANIFEST)
    merged = _show_json("HEAD", MANIFEST)
    for key, value in after.items():
        if before.get(key) != value:
            merged[key] = value
    with open(MANIFEST, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(merged, indent=2) + "\n")
    git("add", MANIFEST)


def replay(commit: str) -> bool:
    """Cherry-pick one commit, resolving the shared files. False on a real conflict."""
    res = subprocess.run(
        ["git", "cherry-pick", "--empty=drop", commit], capture_output=True, text=True
    )
    if res.returncode == 0:
        return True
    conflicted = git("diff", "--name-only", "--diff-filter=U").split()
    if not conflicted:
        print(res.stdout + res.stderr)
        return False
    for path in conflicted:
        if path == MANIFEST:
            resolve_manifest(commit)
        elif path == LOCK:
            git("checkout", "--ours", "--", LOCK)
            git("add", LOCK)
        else:
            print(f"real conflict in {path} replaying {commit[:9]}")
            return False
    git("-c", "core.editor=true", "cherry-pick", "--continue")
    return True


def rebase(onto: str) -> str:
    if _is_ancestor(onto, "HEAD"):
        print(f"already on {onto}")
        return "current"
    orig = git("rev-parse", "HEAD").strip()
    base = git("merge-base", onto, "HEAD").strip()
    commits = []
    for line in git(
        "log", "--reverse", "--no-merges", "--format=%H%x00%s", f"{base}..HEAD"
    ).splitlines():
        sha, _, subject = line.partition("\0")
        if subject == DOCS_SUBJECT:
            print(f"dropping {sha[:9]} ({subject}); regenerated after the move")
            continue
        commits.append((sha, subject))
    git("reset", "--quiet", "--hard", onto)
    for sha, subject in commits:
        if not replay(sha):
            subprocess.run(["git", "cherry-pick", "--abort"], capture_output=True, check=False)
            git("reset", "--quiet", "--hard", orig)
            print(
                f"::warning::a real conflict stops the move onto {onto}; the branch is left as it was"
            )
            return "conflict"
        print(f"replayed {sha[:9]} {subject}")
    return "rebased"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--onto", default="origin/main")
    ap.add_argument("--output", help="append result=... here (GITHUB_OUTPUT)")
    args = ap.parse_args(argv)
    result = rebase(args.onto)
    print(f"result={result}")
    if args.output:
        with open(args.output, "a", encoding="utf-8") as fh:
            fh.write(f"result={result}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
