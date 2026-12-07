"""release_smoke: install a built wheel into a clean venv, check version + import."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).parent))

import release_smoke as smoke  # noqa: E402


def make_wheel(
    dist: pathlib.Path, name: str, version: str, module: str, body: str = "X = 1\n"
) -> pathlib.Path:
    """A minimal valid pure-Python wheel."""
    norm = name.replace("-", "_")
    whl = dist / f"{norm}-{version}-py3-none-any.whl"
    info = f"{norm}-{version}.dist-info"
    files = {
        f"{module}/__init__.py": body,
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = "".join(f"{p},,\n" for p in files) + f"{info}/RECORD,,\n"
    dist.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(whl, "w") as z:
        for p, t in files.items():
            z.writestr(p, t)
        z.writestr(f"{info}/RECORD", record)
    return whl


def test_top_level_modules_from_wheel(tmp_path):
    whl = make_wheel(tmp_path, "golden-thing", "1.2.3", "golden_thing")
    assert smoke.top_level_modules(whl) == ["golden_thing"]


def test_passes_on_matching_version_and_import(tmp_path):
    make_wheel(tmp_path / "dist", "golden-thing", "1.2.3", "golden_thing")
    assert smoke.run(tmp_path / "dist", "golden-thing", "1.2.3", tmp_path / "venv") == []


def test_fails_on_version_mismatch(tmp_path):
    make_wheel(tmp_path / "dist", "golden-thing", "1.2.3", "golden_thing")
    errs = smoke.run(tmp_path / "dist", "golden-thing", "1.2.4", tmp_path / "venv")
    assert errs and "1.2.4" in errs[0]


def test_fails_when_import_raises(tmp_path):
    make_wheel(
        tmp_path / "dist",
        "golden-thing",
        "1.2.3",
        "golden_thing",
        body="raise ImportError('boom')\n",
    )
    errs = smoke.run(tmp_path / "dist", "golden-thing", "1.2.3", tmp_path / "venv")
    assert any("golden_thing" in e and "boom" in e for e in errs)


def test_no_wheel_for_this_platform_is_an_error_not_a_pass(tmp_path):
    (tmp_path / "dist").mkdir()
    errs = smoke.run(tmp_path / "dist", "golden-thing", "1.2.3", tmp_path / "venv")
    assert errs and "install" in errs[0].lower()


def test_cli_exit_code(tmp_path):
    make_wheel(tmp_path / "dist", "golden-thing", "1.2.3", "golden_thing")
    rc = subprocess.run(
        [
            sys.executable,
            str(pathlib.Path(smoke.__file__)),
            str(tmp_path / "dist"),
            "golden-thing",
            "9.9.9",
        ],
        capture_output=True,
    ).returncode
    assert rc == 1
