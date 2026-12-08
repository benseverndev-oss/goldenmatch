"""release_pypi_match: a rebuild must match PyPI byte for byte where PyPI has the file."""

import hashlib
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import release_pypi_match as m  # noqa: E402


def _dist(tmp_path, files):
    d = tmp_path / "dist"
    d.mkdir()
    for name, body in files.items():
        (d / name).write_bytes(body)
    return d


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def test_identical_files_pass(tmp_path):
    d = _dist(tmp_path, {"x-1.0-py3-none-any.whl": b"w", "x-1.0.tar.gz": b"s"})
    assert m.mismatches(d, {"x-1.0-py3-none-any.whl": _sha(b"w"), "x-1.0.tar.gz": _sha(b"s")}) == []


def test_a_different_rebuild_fails(tmp_path):
    d = _dist(tmp_path, {"x-1.0-py3-none-any.whl": b"rebuilt"})
    out = m.mismatches(d, {"x-1.0-py3-none-any.whl": _sha(b"original")})
    assert len(out) == 1 and "x-1.0-py3-none-any.whl" in out[0]


def test_files_pypi_lacks_are_allowed(tmp_path):
    d = _dist(tmp_path, {"x-1.0-cp312-win_amd64.whl": b"new"})
    assert m.mismatches(d, {"x-1.0.tar.gz": _sha(b"s")}) == []


def test_version_not_on_pypi_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "pypi_digests", lambda p, v: None)
    d = _dist(tmp_path, {"x-1.0.tar.gz": b"s"})
    assert m.main([str(d), "x", "1.0"]) == 0


def test_mismatch_exits_nonzero(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "pypi_digests", lambda p, v: {"x-1.0.tar.gz": _sha(b"old")})
    d = _dist(tmp_path, {"x-1.0.tar.gz": b"new"})
    assert m.main([str(d), "x", "1.0"]) == 1
