"""release_branch_rebase: move a release-please branch onto main, release commit on top."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import release_branch_rebase as rb  # noqa: E402

ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, env=ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def _write(repo, path, text):
    p = repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _manifest(**versions):
    return json.dumps({f"packages/{k}": v for k, v in versions.items()}, indent=2) + "\n"


def _commit(repo, msg, files):
    for path, text in files.items():
        _write(repo, path, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path):
    """main with two adjacent components; a release branch for `a`, with a docs commit."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(
        repo,
        "init",
        {
            ".release-please-manifest.json": _manifest(a="1.0.0", b="1.0.0"),
            "uv.lock": 'name = "a"\nversion = "1.0.0"\nname = "b"\nversion = "1.0.0"\n',
            "packages/a/CHANGELOG.md": "# Changelog\n",
            "docs/.docs-sweep.json": '{"version": "1.0.0"}\n',
            "docs/generated.md": "a 1.0.0\n",
        },
    )
    _git(repo, "switch", "-qc", "release-a")
    _commit(
        repo,
        "chore(main): release a 1.1.0",
        {
            ".release-please-manifest.json": _manifest(a="1.1.0", b="1.0.0"),
            "uv.lock": 'name = "a"\nversion = "1.1.0"\nname = "b"\nversion = "1.0.0"\n',
            "packages/a/CHANGELOG.md": "# Changelog\n\n## 1.1.0\n",
        },
    )
    _commit(repo, rb.DOCS_SUBJECT, {"docs/generated.md": "a 1.1.0\n"})
    return repo


def _advance_main(repo, files, msg="main moves"):
    _git(repo, "switch", "-q", "main")
    sha = _commit(repo, msg, files)
    _git(repo, "switch", "-q", "release-a")
    return sha


def _run(repo, monkeypatch, out=None):
    monkeypatch.chdir(repo)
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    argv = ["--onto", "main"] + (["--output", str(out)] if out else [])
    assert rb.main(argv) == 0


def test_sweep_on_main_reaches_the_branch_and_shared_files_resolve(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    # The #3442 shape: the docs sweep lands on main, alongside another
    # component's release (adjacent manifest line, and a uv.lock edit).
    main_sha = _advance_main(
        repo,
        {
            "docs/.docs-sweep.json": '{"version": "1.1.0"}\n',
            ".release-please-manifest.json": _manifest(a="1.0.0", b="2.0.0"),
            "uv.lock": 'name = "a"\nversion = "1.0.0"\nname = "b"\nversion = "2.0.0"\n',
        },
    )
    out = tmp_path / "out"
    _run(repo, monkeypatch, out)
    assert out.read_text() == "result=rebased\n"
    # Main is the parent; the release commit is on top; the stale docs commit is gone.
    assert _git(repo, "rev-parse", "HEAD^") == main_sha
    assert _git(repo, "log", "-1", "--format=%s") == "chore(main): release a 1.1.0"
    assert json.loads((repo / "docs/.docs-sweep.json").read_text())["version"] == "1.1.0"
    manifest = (repo / ".release-please-manifest.json").read_text()
    assert manifest == _manifest(a="1.1.0", b="2.0.0")
    # uv.lock is main's; the job's `uv lock` re-derives a's version next.
    assert 'version = "2.0.0"' in (repo / "uv.lock").read_text()
    assert (repo / "docs/generated.md").read_text() == "a 1.0.0\n"
    assert _git(repo, "status", "--porcelain") == ""


def test_a_branch_already_on_main_is_left_alone(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    out = tmp_path / "out"
    _run(repo, monkeypatch, out)
    assert out.read_text() == "result=current\n"
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_real_conflict_restores_the_branch(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    _advance_main(repo, {"packages/a/CHANGELOG.md": "# Changelog\n\nhand edit on main\n"})
    out = tmp_path / "out"
    _run(repo, monkeypatch, out)
    assert out.read_text() == "result=conflict\n"
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "status", "--porcelain") == ""


def test_a_hand_edit_on_the_branch_is_kept(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _commit(
        repo,
        "fix the changelog wording",
        {"packages/a/CHANGELOG.md": "# Changelog\n\n## 1.1.0 (fixed)\n"},
    )
    _advance_main(repo, {"docs/.docs-sweep.json": '{"version": "1.1.0"}\n'})
    _run(repo, monkeypatch)
    subjects = _git(repo, "log", "-2", "--format=%s").splitlines()
    assert subjects == ["fix the changelog wording", "chore(main): release a 1.1.0"]
