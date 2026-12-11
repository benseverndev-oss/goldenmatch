#!/usr/bin/env python3
"""Every ci.yml job is either required (in `ci-required.needs`) or declared advisory.

`ci-required` is the ONLY status check the merge queue gates on. A job outside its
`needs` list can go red on a PR and on main without blocking anything, so a check
that "exists" there does not enforce what it checks. The 2026-12-11 CI audit found
15 such lanes, among them the only coverage of goldenpipe-core and every TS/WASM
conformance lane, sitting outside the gate with no stated reason and a clean record
on main (so nothing argued for leaving them advisory).

This ratchet makes the choice explicit: a job that is not required must appear in
ADVISORY below with the reason it may fail without blocking. Adding a job without
deciding fails `workflow_lint`; so does a stale ADVISORY entry (job gone, or now
required).

  python3 scripts/check_required_jobs.py           # check
  python3 scripts/check_required_jobs.py --list    # print the advisory set
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"
GATE = "ci-required"

# job -> why it may go red without blocking a merge. Keep each reason specific
# enough that someone can tell when it stops being true.
ADVISORY: dict[str, str] = {
    "rust_coverage": (
        "measurement only: an informational llvm-cov baseline with no floor; a "
        "crate that fails to instrument degrades to '(failed)' in the summary"
    ),
    "distributed_broad": (
        "continue-on-error by design: broad Ray suite awaiting green evidence under "
        "its current contents (docs/superpowers/specs/2026-08-28-ray-production-"
        "readiness-design.md); the blocking Ray gates live in `distributed`"
    ),
    "docs_staleness": (
        "continue-on-error by design: promotion to ci-required is a recorded "
        "team decision on friction (see the comment above the job)"
    ),
}


def load_jobs(path: Path = CI) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]


def check(jobs: dict, advisory: dict[str, str] = ADVISORY) -> list[str]:
    errors: list[str] = []
    if GATE not in jobs:
        return [f"no `{GATE}` job in ci.yml"]
    needs = jobs[GATE].get("needs") or []
    required = {needs} if isinstance(needs, str) else set(needs)
    for name in sorted(jobs):
        if name == GATE or name in required or name in advisory:
            continue
        errors.append(
            f"job `{name}` is neither in `{GATE}.needs` nor declared advisory: add it "
            f"to the needs list (a skipped path-filtered job still passes), or add it to "
            f"ADVISORY in scripts/check_required_jobs.py with the reason it may fail "
            f"without blocking"
        )
    for name in sorted(advisory):
        if name not in jobs:
            errors.append(f"ADVISORY lists `{name}`, which is not a ci.yml job: remove it")
        elif name in required:
            errors.append(f"ADVISORY lists `{name}`, which IS required: remove it from ADVISORY")
    for name in sorted(required):
        if name not in jobs:
            errors.append(f"`{GATE}.needs` lists `{name}`, which is not a ci.yml job")
    return errors


def main(argv: list[str]) -> int:
    jobs = load_jobs()
    if "--list" in argv:
        for name, why in ADVISORY.items():
            print(f"{name}: {why}")
        return 0
    errors = check(jobs)
    if errors:
        print("Required-job check FAILED:\n")
        for e in errors:
            print(f"  - {e}")
        return 1
    n_req = len(jobs[GATE].get("needs") or [])
    print(f"Required-job check OK: {n_req} required, {len(ADVISORY)} declared advisory, "
          f"{len(jobs) - 1} jobs total.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
