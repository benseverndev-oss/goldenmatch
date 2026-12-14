"""The Python renderer reproduces the shared output-contract fixtures exactly
(ADR 0071). The TypeScript renderer runs the same fixtures in
packages/typescript/goldenmatch/tests/unit/output-contract.test.ts."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from goldenmatch.output.contract import (
    FORMATTERS,
    format_error,
    format_notice,
    load_catalog,
    render_summary_text,
    render_template,
)

FIXTURES = Path(__file__).parent / "output_conformance"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


_TEMPLATES = _load("templates.json")["cases"]
_NOTICES = _load("notices.json")
_SUMMARIES = _load("summaries.json")["cases"]


@pytest.mark.parametrize("case", _TEMPLATES, ids=[c["name"] for c in _TEMPLATES])
def test_template_fixture(case):
    if case.get("raises"):
        with pytest.raises((KeyError, ValueError, TypeError)):
            render_template(case["template"], case["params"])
    else:
        assert render_template(case["template"], case["params"]) == case["expected"]


@pytest.mark.parametrize("case", _NOTICES["notices"], ids=[c["code"] for c in _NOTICES["notices"]])
def test_notice_fixture(case):
    assert format_notice(case["code"], case["params"]) == case["expected"]


@pytest.mark.parametrize("case", _NOTICES["errors"], ids=[c["code"] for c in _NOTICES["errors"]])
def test_error_fixture(case):
    assert format_error(case["code"], case["params"]) == case["expected"]


@pytest.mark.parametrize("case", _SUMMARIES, ids=[c["name"] for c in _SUMMARIES])
def test_summary_fixture(case):
    assert render_summary_text(case["summary"]) == case["text"]
    if "verbose_text" in case:
        assert render_summary_text(case["summary"], verbose=True) == case["verbose_text"]
    # the summary is plain JSON: it round-trips unchanged
    assert json.loads(json.dumps(case["summary"])) == case["summary"]


# --- the catalog itself -------------------------------------------------------

_CODE = re.compile(r"^GM-([WIE])(\d{3})$")
_PLACEHOLDER = re.compile(r"\{([a-z_][a-z0-9_]*)(?:\|([a-z]+))?\}")


def _templates(node, path=""):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _templates(v, f"{path}.{k}")


def test_catalog_codes_levels_and_slugs():
    cat = load_catalog()
    slugs = []
    for code, entry in cat["notices"].items():
        m = _CODE.match(code)
        assert m and m.group(1) in "WI", f"notice code {code} must be GM-W### or GM-I###"
        assert entry["level"] == {"W": "warning", "I": "info"}[m.group(1)], code
        slugs.append(entry["slug"])
    for code, entry in cat["errors"].items():
        m = _CODE.match(code)
        assert m and m.group(1) == "E", f"error code {code} must be GM-E###"
        assert entry["exit"] in cat["exit_codes"], f"{code}: unknown exit {entry['exit']!r}"
        slugs.append(entry["slug"])
    assert len(slugs) == len(set(slugs)), "slugs must be unique across notices and errors"
    assert all(re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", s) for s in slugs)


def test_catalog_templates_use_known_formatters():
    for path, text in _templates(load_catalog()):
        for _name, fmt in _PLACEHOLDER.findall(text):
            assert fmt == "" or fmt in FORMATTERS, f"{path}: unknown formatter |{fmt}"
        # no stray braces that are not placeholders
        assert not re.search(r"\{(?![a-z_][a-z0-9_]*(?:\|[a-z]+)?\})", text), f"{path}: malformed placeholder"


def test_every_catalog_entry_renders():
    cat = load_catalog()
    for code, entry in {**cat["notices"], **cat["errors"]}.items():
        sample = {"": "x", "int": 7, "pct": 0.5, "ms": 1500, "count": 7}
        params = {
            n: sample[f]
            for n, f in _PLACEHOLDER.findall(entry["message"] + (entry.get("fix") or ""))
        }
        out = format_notice(code, params) if code in cat["notices"] else format_error(code, params)
        assert out["message"] and "{" not in out["message"], code


# --- the summary builder -------------------------------------------------------

_BUILD = json.loads((FIXTURES / "build_summary.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", _BUILD, ids=[c["name"] for c in _BUILD])
def test_build_summary_fixture(case, monkeypatch):
    from goldenmatch.output.contract.run import build_summary, describe_outputs

    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")  # no runtime-specific notice
    args = dict(case["args"])
    command = args.pop("command")
    if "outputs" in args:
        args["outputs"] = describe_outputs([tuple(o) for o in args["outputs"]])
    got = build_summary(command, **args)
    got.pop("native")
    got.pop("version")
    assert got == case["expected"]
    assert list(got) == list(case["expected"]), "key order is part of the contract"


# --- llms.txt documents every notice code (ADR 0071 PR 4) ----------------------

_REPO = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize(
    "llms",
    [
        "packages/python/goldenmatch/goldenmatch/llms.txt",
        "packages/typescript/goldenmatch/llms.txt",
    ],
)
def test_llms_txt_lists_every_notice_and_error_code(llms):
    text = (_REPO / llms).read_text(encoding="utf-8")
    assert "goldenmatch.run-summary/v1" in text
    cat = load_catalog()
    missing = [
        code for code, n in {**cat["notices"], **cat["errors"]}.items()
        if f"`{code}` {n['slug']}" not in text
    ]
    assert not missing, f"{llms} does not document {missing}"
