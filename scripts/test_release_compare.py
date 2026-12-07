"""release_compare: dry-run artifacts vs what's published, minus volatile bits."""

from __future__ import annotations

import io
import json
import pathlib
import sys
import tarfile
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import release_compare as rc  # noqa: E402


def wheel(
    path: pathlib.Path, files: dict[str, str], requires=(), entry_points: str = ""
) -> pathlib.Path:
    info = path.name.split("-")[0] + "-" + path.name.split("-")[1] + ".dist-info"
    meta = "Metadata-Version: 2.1\nName: x\nVersion: 1\n" + "".join(
        f"Requires-Dist: {r}\n" for r in requires
    )
    with zipfile.ZipFile(path, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
        z.writestr(f"{info}/METADATA", meta)
        z.writestr(f"{info}/RECORD", "volatile hashes\n")
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: maturin (1.9.0)\n")
        if entry_points:
            z.writestr(f"{info}/entry_points.txt", entry_points)
    return path


def tgz(path: pathlib.Path, files: dict[str, str]) -> pathlib.Path:
    with tarfile.open(path, "w:gz") as t:
        for k, v in files.items():
            data = v.encode()
            ti = tarfile.TarInfo(k)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    return path


W = "pkg-1.0.0-cp39-abi3-manylinux_2_28_x86_64.whl"


def test_identical_wheels_have_no_diff(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = wheel(tmp_path / "a" / W, {"pkg/__init__.py": "1"}, requires=["polars>=1"])
    b = wheel(tmp_path / "b" / W, {"pkg/__init__.py": "2"}, requires=["polars>=1"])
    # File CONTENTS differ (rebuild), RECORD differs: neither is a packaging change.
    assert rc.diff_sets({W: rc.summarize(a)}, {W: rc.summarize(b)}) == []


def test_missing_file_and_changed_requires_are_reported(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    built = wheel(tmp_path / "a" / W, {"pkg/__init__.py": ""}, requires=["polars>=1"])
    pub = wheel(
        tmp_path / "b" / W,
        {"pkg/__init__.py": "", "pkg/web/index.html": ""},
        requires=["polars>=1", "pyarrow>=14"],
    )
    out = rc.diff_sets({W: rc.summarize(built)}, {W: rc.summarize(pub)})
    assert any("pkg/web/index.html" in d and "missing" in d for d in out)
    assert any("pyarrow>=14" in d for d in out)


def test_entry_point_change_is_reported(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    built = wheel(tmp_path / "a" / W, {"pkg/__init__.py": ""})
    pub = wheel(
        tmp_path / "b" / W,
        {"pkg/__init__.py": ""},
        entry_points="[console_scripts]\npkg = pkg:main\n",
    )
    assert any("entry" in d for d in rc.diff_sets({W: rc.summarize(built)}, {W: rc.summarize(pub)}))


def test_artifact_set_difference_is_reported(tmp_path):
    (tmp_path / "a").mkdir()
    a = wheel(tmp_path / "a" / W, {"pkg/__init__.py": ""})
    other = "pkg-1.0.0-cp39-abi3-manylinux_2_17_x86_64.whl"
    out = rc.diff_sets({W: rc.summarize(a)}, {other: rc.summarize(a)})
    assert any(other in d and "published but not built" in d for d in out)
    assert any(W in d and "built but not published" in d for d in out)


def test_npm_tarball_compares_files_and_manifest_fields(tmp_path):
    pj = {
        "name": "goldenflow",
        "version": "0.20.0",
        "dependencies": {"goldencheck": "^0.9.0"},
        "exports": {".": "./dist/index.js"},
    }
    built = tgz(
        tmp_path / "b.tgz", {"package/dist/index.js": "", "package/package.json": json.dumps(pj)}
    )
    pub_pj = dict(pj, dependencies={"goldencheck": "workspace:*"})
    pub = tgz(
        tmp_path / "p.tgz",
        {
            "package/dist/index.js": "",
            "package/dist/core.wasm": "",
            "package/package.json": json.dumps(pub_pj),
        },
    )
    out = rc.diff_sets(
        {"goldenflow.tgz": rc.summarize(built)}, {"goldenflow.tgz": rc.summarize(pub)}
    )
    assert any("dist/core.wasm" in d for d in out)
    assert any("dependencies" in d for d in out)


def test_sdist_ignores_top_dir_and_pkg_info(tmp_path):
    a = tgz(tmp_path / "a.tar.gz", {"pkg-1.0.0/pkg/__init__.py": "", "pkg-1.0.0/PKG-INFO": "x"})
    b = tgz(tmp_path / "b.tar.gz", {"pkg-1.0.0/pkg/__init__.py": "", "pkg-1.0.0/PKG-INFO": "y"})
    assert rc.diff_sets({"s": rc.summarize(a)}, {"s": rc.summarize(b)}) == []
