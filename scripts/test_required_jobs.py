"""The required-job ratchet must actually catch an undecided job."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_required_jobs as m  # noqa: E402


def _jobs(needs, *names):
    jobs = {n: {"runs-on": "ubuntu-latest"} for n in names}
    jobs["ci-required"] = {"needs": needs}
    return jobs


def test_real_ci_yml_passes():
    assert m.check(m.load_jobs()) == []


def test_undecided_job_fails():
    errs = m.check(_jobs(["a"], "a", "b"), advisory={})
    assert len(errs) == 1 and "`b`" in errs[0]


def test_advisory_job_passes():
    assert m.check(_jobs(["a"], "a", "b"), advisory={"b": "reason"}) == []


def test_stale_advisory_entries_fail():
    errs = m.check(_jobs(["a"], "a"), advisory={"a": "now required", "gone": "deleted"})
    assert any("IS required" in e for e in errs)
    assert any("`gone`" in e and "not a ci.yml job" in e for e in errs)


def test_needs_naming_a_missing_job_fails():
    errs = m.check(_jobs(["a", "ghost"], "a"), advisory={})
    assert any("`ghost`" in e for e in errs)
