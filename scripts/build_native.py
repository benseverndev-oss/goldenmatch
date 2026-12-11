#!/usr/bin/env python3
"""Build the optional `goldenmatch._native` acceleration extension.

Compiles the PyO3 crate at `packages/rust/extensions/native` (abi3) against the
*current* interpreter and drops the artifact at
`packages/python/goldenmatch/goldenmatch/_native.abi3.so` (`_native.pyd` on
Windows) so `import goldenmatch._native` resolves.

Run via the project interpreter, e.g.:
    uv run python scripts/build_native.py

Best-effort: prints a clear message and exits non-zero if cargo is missing or the
build fails, but never leaves a half-written artifact. The package works fine
without the extension (pure-Python fallback); this just enables the native path.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CRATE = REPO / "packages" / "rust" / "extensions" / "native"
PKG = REPO / "packages" / "python" / "goldenmatch" / "goldenmatch"
# CPython loads `.pyd` on Windows, `.so` elsewhere (macOS included).
DEST = PKG / ("_native.pyd" if sys.platform == "win32" else "_native.abi3.so")


# macOS needs two settings maturin applies for you and a bare `cargo build` does not:
#  - `-undefined dynamic_lookup`: a Python extension must leave the interpreter's
#    symbols (`_PyBaseObject_Type`, ...) unresolved for the host python to supply
#    at load time. Without it the link fails (under thin LTO the error names
#    Rust `try_fold` symbols instead, which misleadingly looks like a cache bug).
#  - no strip: rustc's default release `strip` leaves a binary the Apple
#    toolchain (Command Line Tools 27, 2026-12) refuses to dlopen with
#    "mis-aligned LINKEDIT string pool".
MACOS_LINK_ARGS = "-C link-arg=-undefined -C link-arg=dynamic_lookup"


def build_env(environ, platform: str, executable: str) -> dict[str, str]:
    """The cargo environment for building the extension on ``platform``."""
    env = dict(environ)
    # Build against THIS interpreter so the abi3 artifact is importable here.
    env["PYO3_PYTHON"] = executable
    if platform == "darwin":
        flags = env.get("RUSTFLAGS", "").strip()
        if "dynamic_lookup" not in flags:
            env["RUSTFLAGS"] = f"{flags} {MACOS_LINK_ARGS}".strip()
        env.setdefault("CARGO_PROFILE_RELEASE_STRIP", "false")
    return env


def main() -> int:
    if shutil.which("cargo") is None:
        print("ERROR: cargo not found on PATH; cannot build the native ext.", file=sys.stderr)
        return 1
    if not CRATE.exists():
        print(f"ERROR: native crate not found at {CRATE}", file=sys.stderr)
        return 1

    env = build_env(os.environ, sys.platform, sys.executable)

    cmd = ["cargo", "build", "--release"]
    # `--offline` only when explicitly requested (e.g. a sandbox with a warm
    # cargo cache but no crates.io network). CI has network + a cold cache on
    # first run, so it must be allowed to fetch — default is online.
    if "--offline" in sys.argv:
        cmd.append("--offline")
    print(f"building: {' '.join(cmd)}  (PYO3_PYTHON={sys.executable})")
    proc = subprocess.run(cmd, cwd=CRATE, env=env)
    if proc.returncode != 0:
        print("ERROR: cargo build failed.", file=sys.stderr)
        return proc.returncode

    if sys.platform == "win32":
        # Windows produces `_native.dll` (no `lib` prefix); CPython imports `.pyd`.
        built = CRATE / "target" / "release" / "_native.dll"
        if not built.exists():
            print(f"ERROR: build artifact not found at {built}", file=sys.stderr)
            return 1
    else:
        built = CRATE / "target" / "release" / "lib_native.so"
        if not built.exists():
            # macOS produces .dylib; normalize to the .so name CPython loads.
            dylib = CRATE / "target" / "release" / "lib_native.dylib"
            if dylib.exists():
                built = dylib
            else:
                print(f"ERROR: build artifact not found at {built}", file=sys.stderr)
                return 1

    tmp = DEST.with_suffix(DEST.suffix + ".tmp")
    shutil.copy2(built, tmp)
    os.replace(tmp, DEST)  # atomic; never a half-written .so
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    print(f"installed: {DEST}  (interpreter EXT_SUFFIX={suffix})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
