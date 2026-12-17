from scripts.autoconfig_quality.datasets import Dataset, effective_row_cap


def test_full_scan_defaults_false_and_uses_cli_cap():
    d = Dataset("x", "real", lambda: None)
    assert d.full_scan is False
    assert effective_row_cap(d, 20_000) == 20_000


def test_full_scan_true_disables_cap():
    d = Dataset("big", "real", lambda: None, full_scan=True)
    assert effective_row_cap(d, 20_000) is None


def test_design_corpus_selection_resolves_and_rejects_typos():
    import pytest

    from scripts.autoconfig_quality.__main__ import select_datasets

    picked = select_datasets("design", {"historical_50k", "dblp_scholar"})
    by_name = {d.name: d for d in picked}
    assert set(by_name) == {"historical_50k", "dblp_scholar"}
    # REGISTRY entry wins, so the 50k set keeps its full-scan flag
    assert by_name["historical_50k"].full_scan is True
    assert by_name["dblp_scholar"].kind == "real"
    # local-only PII never enters the design run, and typos fail loudly
    assert all(d.name != "ncvr_real" for d in select_datasets("design", None))
    with pytest.raises(SystemExit):
        select_datasets("design", {"dblp_scholr"})


def test_compare_writes_markdown_and_fails_on_python_drop(tmp_path):
    import json

    from scripts.autoconfig_quality.__main__ import main

    base = {"datasets": {"febrl3": {"kind": "real", "f1": {"f1": 0.99}}}}
    head = {"datasets": {"febrl3": {"kind": "real", "f1": {"f1": 0.90}}}}
    (tmp_path / "b.json").write_text(json.dumps(base))
    (tmp_path / "h.json").write_text(json.dumps(head))
    md = tmp_path / "t.md"
    rc = main(["compare", "--base", str(tmp_path / "b.json"),
               "--head", str(tmp_path / "h.json"), "--markdown", str(md)])
    assert rc == 1
    assert "-0.0900" in md.read_text()
    (tmp_path / "h.json").write_text(json.dumps(base))
    assert main(["compare", "--base", str(tmp_path / "b.json"),
                 "--head", str(tmp_path / "h.json")]) == 0
