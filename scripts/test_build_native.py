"""build_native.py must produce a loadable extension on every platform it builds
on. CI builds only on Linux, so the macOS settings are pinned here instead."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_native as b  # noqa: E402


def test_darwin_links_dynamic_lookup_and_skips_strip():
    env = b.build_env({}, "darwin", "/py")
    assert env["PYO3_PYTHON"] == "/py"
    assert "-undefined" in env["RUSTFLAGS"] and "dynamic_lookup" in env["RUSTFLAGS"]
    assert env["CARGO_PROFILE_RELEASE_STRIP"] == "false"


def test_darwin_keeps_caller_settings():
    env = b.build_env(
        {"RUSTFLAGS": "-C target-cpu=native", "CARGO_PROFILE_RELEASE_STRIP": "symbols"},
        "darwin",
        "/py",
    )
    assert env["RUSTFLAGS"].startswith("-C target-cpu=native ")
    assert "dynamic_lookup" in env["RUSTFLAGS"]
    assert env["CARGO_PROFILE_RELEASE_STRIP"] == "symbols"
    again = b.build_env(env, "darwin", "/py")
    assert again["RUSTFLAGS"].count("dynamic_lookup") == 1


def test_linux_and_windows_unchanged():
    for platform in ("linux", "win32"):
        env = b.build_env({"RUSTFLAGS": "x"}, platform, "/py")
        assert env == {"RUSTFLAGS": "x", "PYO3_PYTHON": "/py"}
