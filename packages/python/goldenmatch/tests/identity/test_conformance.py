"""Identity conformance suite: every scenario must reproduce its committed result.

The scenarios are language-neutral JSON under the TS parity fixture tree, written
by ``scripts/emit_identity_conformance.py``. This runner replays each one against
a fresh store and compares the normalized state. SQLite always; Postgres when the
test libraries are present (the ``python_goldenmatch_postgres`` CI lane), so both
backends are held to the same observable semantics (manifesto §5, frame §8.2).

A failure here means either Python's identity behavior changed (regenerate the
fixtures on purpose and review the diff) or a backend disagrees with the others.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from goldenmatch.identity._conformance import run_scenario
from goldenmatch.identity.store import IdentityStore

from .._pg_helpers import pg_url_fixture

FIXTURES = (
    Path(__file__).resolve().parents[4]
    / "typescript" / "goldenmatch" / "tests" / "parity" / "fixtures"
    / "identity" / "conformance"
)


def _index() -> list[str]:
    return json.loads((FIXTURES / "index.json").read_text())["scenarios"]


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def test_index_matches_files() -> None:
    # A runner that loaded nothing would pass vacuously: pin the count, and keep
    # the index and the files in step so a stale or missing scenario fails.
    names = _index()
    assert len(names) >= 12
    on_disk = {p.stem for p in FIXTURES.glob("*.json")} - {"index"}
    assert on_disk == set(names)


def _check(name: str, store: IdentityStore) -> None:
    scenario = _load(name)
    actual = run_scenario(scenario, store)
    expect = scenario["expect"]
    assert actual["summaries"] == expect["summaries"], f"{name}: summaries"
    assert actual["state"] == expect["state"], f"{name}: state ({scenario['rule']})"


@pytest.mark.parametrize("name", _index())
def test_scenario_sqlite(name: str, tmp_path: Path) -> None:
    store = IdentityStore(backend="sqlite", path=str(tmp_path / "identity.db"))
    try:
        _check(name, store)
    finally:
        store.close()


@pytest.fixture
def pg_url() -> Iterator[Any]:
    # A fresh database per scenario: the CI services container when
    # GOLDENMATCH_TEST_DATABASE_URL is set, else testing.postgresql, else skip.
    yield from pg_url_fixture()


@pytest.mark.parametrize("name", _index())
def test_scenario_postgres(name: str, pg_url: Any) -> None:
    store = IdentityStore(backend="postgres", connection=pg_url.url())
    try:
        _check(name, store)
    finally:
        store.close()
