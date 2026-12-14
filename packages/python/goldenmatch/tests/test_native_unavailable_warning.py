"""A missing native kernel is reported, not silent.

The slow-path warning only covered "kernel loaded but a hot path fell back", so
a user without the wheel (unsupported platform, ``--no-deps``) ran the
pure-Python fallback 6-28x slower with nothing said. The dispatch gate now warns
once, with the reason and the fix, and ``result.native`` carries the reason.
"""

from __future__ import annotations

import logging
import sys

import pytest
from goldenmatch.core import _native_loader as nl

_LOGGER = "goldenmatch.core._native_loader"


@pytest.fixture
def no_kernel(monkeypatch):
    monkeypatch.setattr(nl, "_native", None)
    monkeypatch.setattr(nl, "_NATIVE_IMPORT_ERROR", None)
    monkeypatch.setattr(nl, "_unsupported_platform", lambda: None)
    monkeypatch.delenv("GOLDENMATCH_NATIVE", raising=False)
    nl.reset_slow_path_warned()
    yield
    nl.reset_slow_path_warned()


def _warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING and "WITHOUT its native" in r.getMessage()]


def test_missing_kernel_warns_once_with_reason_and_fix(no_kernel, caplog):
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        assert nl.native_enabled("pairs") is False
        assert nl.native_enabled("clustering") is False
    (w,) = _warnings(caplog)
    msg = w.getMessage()
    assert "goldenmatch-native is not installed" in msg
    assert "pip install goldenmatch-native" in msg
    assert "GOLDENMATCH_NATIVE=0" in msg


def test_forced_pure_python_stays_quiet(no_kernel, monkeypatch, caplog):
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        nl.native_enabled("pairs")
    assert _warnings(caplog) == []


def test_loaded_kernel_has_no_reason_and_no_warning(monkeypatch, caplog):
    monkeypatch.setattr(nl, "_native", object())
    nl.reset_slow_path_warned()
    assert nl.native_unavailable_reason() is None
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        nl.native_enabled("pairs")
    assert _warnings(caplog) == []


def test_reason_failed_to_load(no_kernel, monkeypatch):
    monkeypatch.setattr(nl, "_NATIVE_IMPORT_ERROR", ImportError("bad ELF header"))
    reason = nl.native_unavailable_reason()
    assert "installed but failed to load" in reason and "bad ELF header" in reason
    assert "--force-reinstall" in nl._native_fix_hint()


def test_reason_unsupported_platform(no_kernel, monkeypatch):
    monkeypatch.setattr(nl, "_unsupported_platform", lambda: "Windows on ARM64")
    assert nl.native_unavailable_reason() == "no prebuilt goldenmatch-native wheel for Windows on ARM64"
    assert "Rust toolchain" in nl._native_fix_hint()


@pytest.mark.parametrize(
    ("plat", "machine", "libc", "gil_disabled", "expect"),
    [
        ("darwin", "arm64", ("", ""), 0, None),
        ("win32", "AMD64", ("", ""), 0, None),
        ("win32", "ARM64", ("", ""), 0, "Windows on ARM64"),
        ("linux", "x86_64", ("glibc", "2.35"), 0, None),
        ("linux", "aarch64", ("glibc", "2.28"), 0, None),
        ("linux", "x86_64", ("", ""), 0, "musl"),
        ("linux", "x86_64", ("glibc", "2.17"), 0, "glibc 2.17"),
        ("linux", "armv7l", ("glibc", "2.35"), 0, "Linux on armv7l"),
        ("darwin", "arm64", ("", ""), 1, "free-threaded"),
    ],
)
def test_unsupported_platform_matches_published_wheels(monkeypatch, plat, machine, libc, gil_disabled, expect):
    import platform
    import sysconfig

    monkeypatch.setattr(sys, "platform", plat)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(platform, "libc_ver", lambda *a, **k: libc)
    real = sysconfig.get_config_var
    monkeypatch.setattr(sysconfig, "get_config_var", lambda k: gil_disabled if k == "Py_GIL_DISABLED" else real(k))
    got = nl._unsupported_platform()
    if expect is None:
        assert got is None
    else:
        assert got is not None and expect in got


def test_summary_carries_the_reason(no_kernel):
    summary = nl.summarize_native_dispatch()
    assert summary.unavailable_reason == "goldenmatch-native is not installed"
    assert "unavailable: goldenmatch-native is not installed" in str(summary)


# --- the GM-W001 notice (ADR 0071) ----------------------------------------------


def test_missing_kernel_is_one_w001_notice_per_run(no_kernel, monkeypatch):
    from goldenmatch.output.contract.run import run_context

    monkeypatch.setattr(nl, "_UNAVAILABLE_NOTICE", None)
    with run_context(echo=False) as ctx:
        nl.native_enabled("pairs")
        nl.native_enabled("clustering")
    (n,) = ctx.notices
    assert n["code"] == "GM-W001"
    assert "goldenmatch-native is not installed" in n["message"]
    assert "pip install goldenmatch-native" in n["fix"]
    # The rendered notice is cached, and every later run still gets it.
    assert nl._UNAVAILABLE_NOTICE is n
    with run_context(echo=False) as again:
        nl.native_enabled("pairs")
    assert [x["code"] for x in again.notices] == ["GM-W001"]


def test_a_failing_notice_never_breaks_a_dispatch(no_kernel, monkeypatch):
    import goldenmatch.output.contract.run as run

    def boom(*_a, **_k):
        raise RuntimeError("notice channel down")

    monkeypatch.setattr(nl, "_UNAVAILABLE_NOTICE", None)
    monkeypatch.setattr(run, "emit_notice", boom)
    assert nl.native_enabled("pairs") is False
