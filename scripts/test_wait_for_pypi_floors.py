"""wait_for_pypi_floors: the CI wait for PyPI's index to serve workspace floors."""

from __future__ import annotations

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "wait_for_pypi_floors",
    ROOT / ".github" / "actions" / "wait-for-pypi-floors" / "wait_for_pypi_floors.py",
)
w = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(w)

PYPROJECT = """[project]
name = "goldenmatch"
version = "3.26.0"
dependencies = [
    "pyarrow>=14",
    "goldenphonetic>=0.1.0",
    "goldenmatch-native>=0.4.0; sys_platform == 'darwin' or (sys_platform == 'linux')",
]

[project.optional-dependencies]
web = ["fastapi>=0.100", "goldenflow>=1.0.0"]
all = ["goldenmatch[web]>=3.0"]
"""


def _project(tmp_path):
    pkg = tmp_path / "packages" / "python" / "goldenmatch"
    pkg.mkdir(parents=True)
    (pkg / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    return tmp_path


PUBLISHED = {"goldenmatch", "goldenmatch-native", "goldenphonetic", "goldenflow"}


def test_reads_only_repo_published_floors_from_base_deps(tmp_path):
    root = _project(tmp_path)
    floors = w.project_floors(root, "packages/python/goldenmatch", PUBLISHED)
    # pyarrow is not ours; the marker on the native pin is ignored.
    assert floors == {"goldenphonetic": "0.1.0", "goldenmatch-native": "0.4.0"}


def test_named_extras_add_their_floors_and_self_references_are_skipped(tmp_path):
    root = _project(tmp_path)
    floors = w.project_floors(root, "./packages/python/goldenmatch[web,all]", PUBLISHED)
    assert floors["goldenflow"] == "1.0.0"
    assert "goldenmatch" not in floors


def test_unknown_extra_fails_loudly(tmp_path):
    root = _project(tmp_path)
    try:
        w.project_floors(root, "packages/python/goldenmatch[nope]", PUBLISHED)
    except SystemExit as exc:
        assert "nope" in str(exc)
    else:
        raise AssertionError("an unknown extra must not be silently ignored")


def test_satisfies_follows_pip_on_finals_and_prereleases():
    # The #3480 shape: the index listed up to 0.3.0 when the floor was 0.4.0.
    assert w.satisfies(["0.2.0", "0.3.0"], "0.4.0") is None
    assert w.satisfies(["0.3.0", "0.4.0"], "0.4.0") == "0.4.0"
    assert w.satisfies(["0.4.1"], "0.4.0") == "0.4.1"
    assert w.satisfies(["0.4"], "0.4.0") == "0.4"
    # pip skips a pre-release for a final floor.
    assert w.satisfies(["0.3.0", "0.4.0rc1"], "0.4.0") is None
    assert w.satisfies(["0.4.0rc1"], "0.4.0rc1") == "0.4.0rc1"
    assert w.satisfies(["0.10.0"], "0.9.0") == "0.10.0"


def test_wait_returns_once_the_index_catches_up():
    views = iter([["0.3.0"], ["0.3.0"], ["0.3.0", "0.4.0"]])
    slept = []
    missing = w.wait(
        {"goldenmatch-native": "0.4.0"},
        timeout=600,
        interval=10,
        fetch=lambda name: next(views),
        sleep=slept.append,
        clock=lambda: 0.0,
    )
    assert missing == [] and slept == [10, 10]


def test_wait_gives_up_at_the_deadline_with_the_missing_floor():
    now = [0.0]

    def sleep(s):
        now[0] += s

    missing = w.wait(
        {"goldenmatch-native": "9.0.0"},
        timeout=30,
        interval=10,
        fetch=lambda name: ["0.4.0"],
        sleep=sleep,
        clock=lambda: now[0],
    )
    assert missing == ["goldenmatch-native>=9.0.0"]
    assert now[0] == 30


def test_an_index_read_error_is_waited_through_not_fatal():
    calls = iter([OSError("reset"), ["0.4.0"]])

    def fetch(name):
        v = next(calls)
        if isinstance(v, Exception):
            raise v
        return v

    assert w.wait({"x": "0.4.0"}, 60, 1, fetch=fetch, sleep=lambda s: None, clock=lambda: 0.0) == []


def test_main_with_nothing_to_wait_for_exits_zero(tmp_path):
    assert w.main(["--root", str(tmp_path)]) == 0


def test_workspace_names_include_the_native_wheels():
    names = w.workspace_names(ROOT)
    assert {"goldenmatch", "goldenmatch-native", "goldenflow-native"} <= names


def test_headers_match_pip_so_the_cdn_serves_pips_cache_entry():
    # PyPI's CDN varies the simple page on Accept; anything but pip's exact
    # header reads a different cache entry (#3568).
    assert w.HEADERS["Accept"] == (
        "application/vnd.pypi.simple.v1+json, "
        "application/vnd.pypi.simple.v1+html; q=0.1, "
        "text/html; q=0.01"
    )
    assert w.HEADERS["Cache-Control"] == "max-age=0"


def test_parse_index_keeps_each_versions_newest_upload():
    page = {
        "versions": ["0.7.0", "0.8.0"],
        "files": [
            {
                "filename": "goldenmatch_native-0.7.0-cp311-abi3-win_amd64.whl",
                "upload-time": "2026-12-18T17:00:00Z",
            },
            {
                "filename": "goldenmatch_native-0.8.0-cp311-abi3-win_amd64.whl",
                "upload-time": "2026-12-18T20:57:59.226388Z",
            },
            {
                "filename": "goldenmatch_native-0.8.0-cp311-abi3-macosx_11_0_arm64.whl",
                "upload-time": "2026-12-18T20:58:00Z",
            },
            {"filename": "goldenmatch_native-0.8.0.tar.gz", "upload-time": "2026-12-18T20:57:00Z"},
        ],
    }
    got = w.parse_index(page)
    assert set(got) == {"0.7.0", "0.8.0"}
    assert got["0.8.0"] == w._epoch("2026-12-18T20:58:00Z")
    assert got["0.7.0"] == w._epoch("2026-12-18T17:00:00Z")


def test_a_fresh_upload_is_not_trusted_until_it_has_settled():
    # The #3579 shape: 0.9.0 served on every look from 126 s after its upload,
    # yet pip, a moment later, read a copy that stopped at 0.8.0. Being seen
    # proves nothing until no CDN copy can predate the upload.
    up = 1_000_000.0
    t = [up + 126]
    slept = []

    def sleep(s):
        slept.append(s)
        t[0] += s

    missing = w.wait(
        {"goldenmatch-native": "0.9.0"},
        timeout=900,
        interval=10,
        fetch=lambda name: {"0.8.0": up - 9999, "0.9.0": up},
        sleep=sleep,
        clock=lambda: t[0] - up,
        now=lambda: t[0],
    )
    assert missing == []
    # One sleep straight to the settle point, not a count of looks.
    assert slept == [w.SETTLE_SECONDS - 126]


def test_a_floor_that_settles_after_the_deadline_still_fails():
    up = 1_000_000.0
    t = [up + 10]

    def sleep(s):
        t[0] += s

    missing = w.wait(
        {"goldenmatch-native": "0.9.0"},
        timeout=60,
        interval=10,
        fetch=lambda name: {"0.9.0": up},
        sleep=sleep,
        clock=lambda: t[0] - up,
        now=lambda: t[0],
    )
    assert missing == ["goldenmatch-native>=0.9.0"]


def test_a_missing_floor_is_polled_at_the_interval_even_while_another_settles():
    up = 1_000_000.0
    t = [up + 100]
    slept = []
    views = {"goldenmatch-native": {"0.9.0": up}, "goldenflow": {"2.4.4": up - 9999}}

    def sleep(s):
        slept.append(s)
        t[0] += s

    missing = w.wait(
        {"goldenmatch-native": "0.9.0", "goldenflow": "2.5.0"},
        timeout=30,
        interval=10,
        fetch=lambda name: views[name],
        sleep=sleep,
        clock=lambda: t[0] - up - 100,
        now=lambda: t[0],
    )
    assert set(missing) == {"goldenmatch-native>=0.9.0", "goldenflow>=2.5.0"}
    assert slept and all(s == 10 for s in slept)


def test_an_old_release_passes_on_one_look():
    up = 1_000_000.0
    slept = []
    missing = w.wait(
        {"goldenmatch-native": "0.7.0"},
        timeout=600,
        interval=10,
        fetch=lambda name: {"0.7.0": up},
        sleep=slept.append,
        clock=lambda: 0.0,
        now=lambda: up + w.SETTLE_SECONDS + 1,
    )
    assert missing == [] and slept == []
