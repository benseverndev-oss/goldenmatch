"""The output contract on the Python surfaces (ADR 0071): the notice channel, the
API result's summary, and exact CLI transcripts.

The renderer itself is pinned by tests/test_output_contract.py against the shared
fixtures. These tests pin how the surfaces use it: what reaches stderr, what stays
off stdout, and what `result.notices` / `to_dict()` carry.
"""

from __future__ import annotations

import csv
import json
import logging
import textwrap
from pathlib import Path

import pytest
from goldenmatch.output.contract import render_summary_text
from goldenmatch.output.contract import run as run_mod
from goldenmatch.output.contract.run import (
    build_summary,
    current_run_context,
    notice,
    record_confidence,
    run_context,
    set_output,
)
from typer.testing import CliRunner

runner = CliRunner()

ROWS = [
    ("first_name", "last_name", "email"),
    ("John", "Smith", "john@ex.com"),
    ("john", "Smith", "john@ex.com"),
    ("Jane", "Doe", "jane@t.com"),
    ("JOHN", "Smyth", "john@ex.com"),
    ("Bob", "Jones", "bob@t.com"),
]


@pytest.fixture(autouse=True)
def _clean_channel(monkeypatch):
    # Deterministic: no native-kernel notice whichever wheel this env has, no
    # quiet override leaking between tests, and every warning eligible to print.
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "0")
    monkeypatch.delenv("GOLDENMATCH_QUIET", raising=False)
    monkeypatch.setenv("GOLDENMATCH_AUTOCONFIG_MEMORY", "0")
    set_output(quiet=None)
    run_mod._reset_shown_for_tests()
    yield
    set_output(quiet=None)
    run_mod._reset_shown_for_tests()


def _write_csv(path: Path, rows=ROWS) -> Path:
    with path.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(rows)
    return path


# --- the notice channel ------------------------------------------------------


def test_notice_is_recorded_once_and_printed_once(capsys):
    with run_context() as ctx:
        notice("GM-W002")
        notice("GM-W002")
    assert [n["code"] for n in ctx.notices] == ["GM-W002"]
    err = capsys.readouterr().err
    assert err.count("Warning GM-W002 (low-confidence-config):") == 1
    assert "  Fix: " in err


def test_a_warning_prints_once_per_process_across_runs(capsys):
    with run_context() as first:
        notice("GM-W002")
    with run_context() as second:
        notice("GM-W002")
    # Both runs record it; the terminal hears it once.
    assert first.notices and second.notices
    assert capsys.readouterr().err.count("GM-W002") == 1


def test_info_notices_are_recorded_but_never_printed(capsys):
    with run_context() as ctx:
        notice("GM-I001", fixes=3, fix_types="whitespace")
    assert ctx.notices[0]["message"] == "Fixed 3 data-quality issues before matching (whitespace)."
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("how", ["env", "set_output"])
def test_quiet_silences_stderr_but_keeps_notices(how, monkeypatch, capsys):
    if how == "env":
        monkeypatch.setenv("GOLDENMATCH_QUIET", "1")
    else:
        set_output(quiet=True)
    with run_context() as ctx:
        notice("GM-W002")
    assert ctx.notices
    assert capsys.readouterr().err == ""


def test_a_notice_belongs_to_the_innermost_run_and_nesting_never_prints(capsys):
    # The auto-config controller runs dedupe_df on samples inside the user's run.
    # What a sample run hit must not reach the user's result, and an outer
    # non-echoing context (the CLI) silences everything inside it.
    with run_context(echo=False) as outer:
        with run_context() as inner:
            notice("GM-W002")
    assert [n["code"] for n in inner.notices] == ["GM-W002"]
    assert outer.notices == []
    assert capsys.readouterr().err == ""


def test_a_nested_api_call_keeps_its_notices(tmp_path, capsys):
    import goldenmatch as gm

    data = str(_write_csv(tmp_path / "people.csv"))
    with run_context() as outer:
        inner = gm.dedupe(data, config=_explicit_config())
        notice("GM-W002")
    assert [n["code"] for n in outer.notices] == ["GM-W002"]
    assert all(n["code"] != "GM-W002" for n in inner.notices)


def test_cli_quiets_the_process_only_while_it_runs(tmp_path, config_yaml):
    data = _write_csv(tmp_path / "people.csv")
    _cli(["dedupe", str(data), "--config", str(config_yaml), "--output-dir", str(tmp_path / "o")])
    assert run_mod._QUIET is None


def test_unknown_code_or_missing_parameter_raises_under_pytest():
    with pytest.raises(KeyError):
        notice("GM-W999")
    with pytest.raises(KeyError):
        notice("GM-W001")  # needs reason + fix_hint


def test_record_confidence_reaches_the_open_context():
    with run_context() as ctx:
        record_confidence("red", "cluster")
        assert current_run_context() is ctx
    assert ctx.confidence == {"level": "red", "reason": "The clusters look unstable."}
    assert current_run_context() is None


def test_library_logger_has_a_null_handler():
    import goldenmatch  # noqa: F401 - the import installs it

    handlers = logging.getLogger("goldenmatch").handlers
    assert any(isinstance(h, logging.NullHandler) for h in handlers)


def test_missing_native_kernel_is_a_summary_notice(monkeypatch):
    monkeypatch.setenv("GOLDENMATCH_NATIVE", "auto")
    monkeypatch.setattr(
        run_mod, "native_state", lambda: {"loaded": False, "reason": "it is not installed"}
    )
    summary = build_summary("dedupe", records=2, entities=2, duplicate_groups=0, matched_records=0)
    assert summary["native"] == {"loaded": False, "reason": "it is not installed"}
    assert summary["notices"][0]["code"] == "GM-W001"
    assert "Reason: it is not installed." in summary["notices"][0]["message"]


def test_next_steps_need_input_files_and_follow_confidence():
    red = {"level": "red", "reason": "x"}
    kw = {"records": 2, "entities": 1, "duplicate_groups": 1, "matched_records": 2}
    assert build_summary("dedupe", confidence=red, **kw)["next_steps"] == []
    steps = build_summary("dedupe", confidence=red, input_files=["my data.csv"], **kw)["next_steps"]
    assert steps == [{
        "command": "goldenmatch review 'my data.csv'",
        "why": "check the uncertain clusters by hand",
    }]
    green = {"level": "green", "reason": ""}
    assert build_summary("dedupe", confidence=green, input_files=["a.csv"], **kw)["next_steps"] == []


# --- the API result -----------------------------------------------------------


def _explicit_config():
    from goldenmatch.config.schemas import GoldenMatchConfig

    return GoldenMatchConfig(
        matchkeys=[{
            "name": "exact_email",
            "type": "exact",
            "fields": [{"field": "email", "transforms": ["lowercase", "strip"]}],
        }]
    )


def test_api_result_summary_and_to_dict(tmp_path):
    import goldenmatch as gm

    result = gm.dedupe(str(_write_csv(tmp_path / "people.csv")), config=_explicit_config())

    d = result.to_dict()
    json.dumps(d)  # JSON-safe, unlike result.clusters (tuple keys)
    assert d["schema"] == "goldenmatch.run-summary/v1"
    assert (d["records"], d["entities"], d["duplicate_groups"], d["matched_records"]) == (5, 3, 1, 3)
    assert d["confidence"] is None  # explicit config: no auto-config verdict
    assert d["notices"] == result.notices
    assert isinstance(result.elapsed_ms, int)

    assert str(result) == result.summary() == (
        "Deduplicated 5 records into 3 entities (1 duplicate group, 60% of records matched)."
    )
    assert repr(result) == (
        "DedupeResult(records=5, entities=3, duplicate_groups=1, match_rate=60.0%)"
    )


def test_api_zero_config_carries_the_verdict(tmp_path):
    import goldenmatch as gm

    result = gm.dedupe(str(_write_csv(tmp_path / "people.csv")))
    assert result.confidence is not None
    assert result.confidence["level"] in {"green", "amber", "red"}
    text = result.summary()
    assert text.splitlines()[1].startswith("Confidence: ")


# --- CLI transcripts ----------------------------------------------------------


@pytest.fixture
def config_yaml(tmp_path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent("""\
        matchkeys:
          - name: exact_email
            type: exact
            fields:
              - field: email
                transforms: [lowercase, strip]
    """))
    return path


def _cli(args):
    from goldenmatch.cli.main import app

    return runner.invoke(app, args)


def test_cli_dedupe_transcript(tmp_path, config_yaml):
    data = _write_csv(tmp_path / "people.csv")
    out = tmp_path / "out"
    result = _cli([
        "dedupe", str(data), "--config", str(config_yaml),
        "--output-deduplicated", "--output-golden",
        "--output-dir", str(out), "--run-name", "t",
    ])
    assert result.exit_code == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr.replace(str(out), "<out>") == textwrap.dedent("""\
        Deduplicated 5 records into 3 entities (1 duplicate group, 60% of records matched).
        Wrote:
          <out>/t_deduplicated.csv (one row per entity)
          <out>/t_golden.csv (golden records)
          <out>/t_lineage.json (why each pair matched)
    """)
    for line in result.stderr.splitlines()[2:]:
        assert Path(line.strip().split(" (")[0]).exists(), line


def test_cli_dedupe_quiet_prints_nothing(tmp_path, config_yaml):
    data = _write_csv(tmp_path / "people.csv")
    result = _cli([
        "dedupe", str(data), "--config", str(config_yaml), "--quiet",
        "--output-dir", str(tmp_path / "out"),
    ])
    assert result.exit_code == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""


def test_cli_dedupe_zero_config_shape(tmp_path):
    data = _write_csv(tmp_path / "people.csv")
    out = tmp_path / "out"
    result = _cli(["dedupe", str(data), "--output-dir", str(out), "--run-name", "z"])
    assert result.exit_code == 0, result.stderr
    assert result.stdout == ""
    lines = result.stderr.splitlines()
    assert lines[0].startswith("Deduplicated 5 records into ")
    assert lines[1].startswith("Confidence: ")
    assert "Wrote:" in lines
    assert f"  {out}/z_deduplicated.csv (one row per entity)" in lines
    # No internal diagnostics: log lines, controller tables, progress chatter.
    for noise in ("auto-config committed", "AutoConfig controller", "GoldenCheck:",
                  "auto-detecting", "Skipping exact matchkey", "No output flag"):
        assert noise not in result.stderr


def test_cli_dedupe_verbose_shows_the_detail(tmp_path):
    data = _write_csv(tmp_path / "people.csv")
    result = _cli(["dedupe", str(data), "--output-dir", str(tmp_path / "out"), "--verbose"])
    assert result.exit_code == 0, result.stderr
    assert "AutoConfig controller" in result.stderr
    assert "Deduplicated 5 records into " in result.stderr


def test_cli_match_transcript(tmp_path, config_yaml):
    target = _write_csv(tmp_path / "target.csv", ROWS[:4])
    ref = _write_csv(tmp_path / "ref.csv", [ROWS[0], ROWS[4], ROWS[5]])
    out = tmp_path / "out"
    result = _cli([
        "match", str(target), "--against", str(ref), "--config", str(config_yaml),
        "--output-matched", "--output-unmatched",
        "--output-dir", str(out), "--run-name", "m",
    ])
    assert result.exit_code == 0, result.stderr
    assert result.stdout == ""
    text = result.stderr.replace(str(out), "<out>")
    assert text.startswith("Matched 2 of 3 records (1 unmatched).\nWrote:\n"), text
    assert "  <out>/m_matched.csv (matched records with scores)\n" in text
    assert "  <out>/m_unmatched.csv (records with no match)\n" in text


def test_summary_text_round_trips_through_json(tmp_path, config_yaml):
    """What the CLI prints is exactly the renderer applied to the summary object."""
    import goldenmatch as gm

    result = gm.dedupe(str(_write_csv(tmp_path / "p.csv")), config=_explicit_config())
    d = json.loads(json.dumps(result.to_dict()))
    assert render_summary_text(d) == result.summary()


def test_a_non_utf8_input_is_a_notice_on_the_result(tmp_path, capsys):
    import goldenmatch as gm

    path = tmp_path / "legacy.csv"
    body = "first_name,last_name,email\nJosé,Muñoz,jm@x.com\nJose,Munoz,jm@x.com\nAna,Ruiz,ar@x.com\n"
    path.write_bytes(body.encode("cp1252"))
    result = gm.dedupe(str(path), config=_explicit_config())
    w005 = [n for n in result.notices if n["code"] == "GM-W005"]
    assert w005 and w005[0]["message"] == f"{path} is not valid UTF-8, so it was read as Windows-1252."
    assert "Warning GM-W005 (input-not-utf8):" in capsys.readouterr().err
    assert "Warning GM-W005" in result.summary()


# --- --json (ADR 0071 PR 4) ------------------------------------------------------


def test_cli_dedupe_json_is_one_document_on_stdout(tmp_path, config_yaml):
    data = _write_csv(tmp_path / "people.csv")
    out = tmp_path / "out"
    result = _cli([
        "dedupe", str(data), "--config", str(config_yaml), "--json",
        "--output-golden", "--output-dir", str(out), "--run-name", "j",
    ])
    assert result.exit_code == 0, result.stderr
    assert result.stderr == ""
    doc = json.loads(result.stdout)  # the whole of stdout, nothing else
    assert doc["schema"] == "goldenmatch.run-summary/v1"
    assert (doc["command"], doc["status"]) == ("dedupe", "ok")
    assert (doc["records"], doc["entities"], doc["duplicate_groups"]) == (5, 3, 1)
    assert {o["kind"] for o in doc["outputs"]} >= {"golden", "lineage"}
    # It is the same object the text summary renders.
    assert render_summary_text(doc).startswith(
        "Deduplicated 5 records into 3 entities (1 duplicate group, 60% of records matched)."
    )


def test_cli_dedupe_json_wins_over_verbose(tmp_path, config_yaml):
    data = _write_csv(tmp_path / "people.csv")
    result = _cli([
        "dedupe", str(data), "--config", str(config_yaml), "--json", "--verbose",
        "--output-dir", str(tmp_path / "out"),
    ])
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["command"] == "dedupe"


def test_cli_match_json(tmp_path, config_yaml):
    target = _write_csv(tmp_path / "target.csv", ROWS[:4])
    ref = _write_csv(tmp_path / "ref.csv", [ROWS[0], ROWS[4], ROWS[5]])
    result = _cli([
        "match", str(target), "--against", str(ref), "--config", str(config_yaml),
        "--json", "--output-dir", str(tmp_path / "out"),
    ])
    assert result.exit_code == 0, result.stderr
    assert result.stderr == ""
    doc = json.loads(result.stdout)
    assert (doc["command"], doc["records"], doc["matched_records"], doc["unmatched_records"]) == (
        "match", 3, 2, 1,
    )


# --- MCP tool results carry the summary (ADR 0071 PR 4) ---------------------------


def test_mcp_agent_deduplicate_returns_the_run_summary(tmp_path):
    from goldenmatch.core.agent import AgentSession
    from goldenmatch.mcp.agent_tools import _dispatch

    res = _dispatch("agent_deduplicate", {"file_path": str(_write_csv(tmp_path / "p.csv"))}, AgentSession)
    s = res["summary"]
    assert (s["schema"], s["command"], s["records"]) == ("goldenmatch.run-summary/v1", "dedupe", 5)
    json.dumps(s)  # JSON-safe as returned


def test_mcp_agent_match_sources_returns_the_run_summary(tmp_path):
    from goldenmatch.core.agent import AgentSession
    from goldenmatch.mcp.agent_tools import _dispatch

    a = _write_csv(tmp_path / "a.csv", ROWS[:4])
    b = _write_csv(tmp_path / "b.csv", [ROWS[0], ROWS[4], ROWS[5]])
    res = _dispatch("agent_match_sources", {"file_a": str(a), "file_b": str(b)}, AgentSession)
    s = res["summary"]
    assert s["command"] == "match"
    assert s["matched_records"] + s["unmatched_records"] == s["records"]


def test_mcp_build_clusters_returns_the_run_summary(tmp_path, monkeypatch):
    from goldenmatch.mcp import server

    monkeypatch.chdir(tmp_path)  # the tool jails paths to the working directory
    _write_csv(tmp_path / "p.csv")
    res = server._tool_build_clusters("p.csv", ["email"], None, None, None)
    assert "error" not in res, res
    s = res["summary"]
    assert (s["command"], s["records"], s["entities"], s["duplicate_groups"]) == ("dedupe", 5, 3, 1)


def test_creating_an_mcp_server_does_not_silence_the_process(monkeypatch):
    from goldenmatch.mcp import server

    monkeypatch.delenv("GOLDENMATCH_QUIET", raising=False)
    from goldenmatch.output.contract import run

    server.create_server()
    assert run.output_quiet() is False


# --- errors and exit codes (ADR 0071 PR 5) -------------------------------------


@pytest.mark.parametrize("command", ["dedupe", "match"])
def test_a_missing_input_is_gm_e001_even_under_quiet(tmp_path, config_yaml, command):
    missing = tmp_path / "nope.csv"
    args = [command, str(missing)]
    if command == "match":
        args += ["--against", str(_write_csv(tmp_path / "ref.csv"))]
    result = _cli([*args, "--config", str(config_yaml), "--quiet"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr.splitlines()[0] == f"Error GM-E001 (input-not-found): Input file not found: {missing}"
    assert result.stderr.splitlines()[1].startswith("  Fix: Check the path.")


def test_a_directory_input_is_gm_e002(tmp_path):
    result = _cli(["dedupe", str(tmp_path)])
    assert result.exit_code == 1
    assert result.stderr.startswith(f"Error GM-E002 (input-not-a-file): {tmp_path} is a directory")


def test_an_invalid_config_names_the_setting(tmp_path):
    data = _write_csv(tmp_path / "people.csv")
    cfg = tmp_path / "c.yaml"
    cfg.write_text("matchkeys:\n  - name: e\n    type: banana\n    fields:\n      - field: email\n")
    result = _cli(["dedupe", str(data), "--config", str(cfg)])
    assert result.exit_code == 1
    assert result.stderr.splitlines()[0] == (
        f"Error GM-E005 (config-invalid): {cfg} is not a valid config: "
        "matchkeys.0.type: Input should be 'exact', 'weighted' or 'probabilistic'"
    )


def test_bad_yaml_says_where(tmp_path):
    data = _write_csv(tmp_path / "people.csv")
    cfg = tmp_path / "c.yaml"
    cfg.write_text("matchkeys: [oops\n")
    result = _cli(["dedupe", str(data), "--config", str(cfg)])
    assert result.exit_code == 1
    assert "YAML syntax error at line 2, column 1" in result.stderr


def test_a_config_column_missing_from_the_input_is_gm_e006_not_a_crash(tmp_path):
    data = _write_csv(tmp_path / "people.csv")
    cfg = tmp_path / "c.yaml"
    cfg.write_text("matchkeys:\n  - name: e\n    type: exact\n    fields:\n      - field: phone\n")
    result = _cli(["dedupe", str(data), "--config", str(cfg), "--output-dir", str(tmp_path / "o")])
    assert result.exit_code == 1  # an input problem, not an internal error (was 3)
    lines = result.stderr.splitlines()
    assert lines[0] == "Error GM-E006 (column-not-found): The config uses columns the input does not have: phone."
    assert lines[1].startswith("  Fix: Columns in the input: first_name, last_name, email")


def test_an_unexpected_failure_is_gm_e900_exit_3(tmp_path, config_yaml, monkeypatch):
    import goldenmatch.core.pipeline as pipeline

    def boom(*_a, **_k):
        raise KeyError("x")

    monkeypatch.setattr(pipeline, "run_dedupe", boom)
    data = _write_csv(tmp_path / "people.csv")
    result = _cli(["dedupe", str(data), "--config", str(config_yaml), "--json"])
    assert result.exit_code == 3
    assert result.stderr.splitlines()[0] == "Error GM-E900 (internal-error): goldenmatch failed unexpectedly: KeyError: 'x'"
    doc = json.loads(result.stdout)
    assert (doc["status"], doc["error"]["code"], doc["error"]["exit"]) == ("error", "GM-E900", 3)
    assert render_summary_text(doc) == result.stderr.rstrip("\n")


def test_usage_errors_stay_exit_2(tmp_path):
    result = _cli(["dedupe", str(_write_csv(tmp_path / "p.csv")), "--no-such-flag"])
    assert result.exit_code == 2


def test_exceptions_map_to_catalog_errors(tmp_path):
    from goldenmatch.cli._summary import INPUT_FORMATS, CliFailure, classify_exception
    from goldenmatch.core.ingest import MissingColumnsError

    def code(exc):
        f = classify_exception(exc)
        return f.code, f.params

    assert code(IsADirectoryError(21, "Is a directory", "d"))[0] == "GM-E002"
    c, p = code(FileNotFoundError(2, "No such file", "x.csv"))
    assert (c, p["path"]) == ("GM-E001", "x.csv")
    c, p = code(PermissionError(13, "Permission denied", "y.csv"))
    assert (c, p["path"], p["reason"], p["formats"]) == ("GM-E003", "y.csv", "Permission denied", INPUT_FORMATS)
    c, p = code(MissingColumnsError(["a", "b"], ["c"]))
    assert (c, p["missing"], p["available"]) == ("GM-E006", "a, b", "c")
    assert issubclass(MissingColumnsError, ValueError)  # existing handlers still catch it
    already = CliFailure("GM-E004", path="c.yaml")
    assert classify_exception(already) is already
    c, p = code(RuntimeError("line one\n  line two"))
    assert (c, p["reason"]) == ("GM-E900", "RuntimeError: line one line two")


def test_config_error_reasons_fall_back_to_one_line():
    from goldenmatch.cli._summary import describe_config_error

    class Weird(Exception):
        def errors(self):
            raise TypeError("not pydantic after all")

    assert describe_config_error(Weird("odd\nshape")) == "odd shape"
    assert describe_config_error(ValueError("x" * 400)).endswith("...")


def test_remote_inputs_are_left_to_their_readers():
    from goldenmatch.cli._summary import check_inputs

    check_inputs(["s3://bucket/data.csv", "https://example.com/data.csv"])  # no raise


def test_an_internal_error_under_verbose_prints_the_traceback(tmp_path, config_yaml, monkeypatch):
    import goldenmatch.core.pipeline as pipeline

    def boom(*_a, **_k):
        raise KeyError("x")

    monkeypatch.setattr(pipeline, "run_dedupe", boom)
    result = _cli(["dedupe", str(_write_csv(tmp_path / "p.csv")), "--config", str(config_yaml), "--verbose"])
    assert result.exit_code == 3
    assert "Traceback (most recent call last)" in result.stderr
    assert "Error GM-E900 (internal-error)" in result.stderr
