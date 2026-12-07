# Release pipeline rebuild: wave 1 (skeleton)

Spec: `docs/superpowers/specs/2026-12-07-release-pipeline-rebuild-design.md`
Branch: `ci/release-pipeline-rebuild` (in the main checkout, no worktree)

Wave 1 adds the new machinery **with no component enabled**. Nothing publishes,
nothing old is deleted, and release-please does not open PRs yet. The exit
criterion is a dry run of every component whose artifacts match the last
published release.

Each task is test-first where there's logic: failing test, minimal
implementation, commit.

## Task 1: `scripts/release_audit.py`

Turns the 2026-12-07 seeding audit into a reusable script.

- `--local` (default, offline) prints each component's version file, version and
  newest tag from `.github/release/artifacts.json`.
- `--registries` adds the live PyPI, npm and crates.io version with a mismatch
  column. This needs the network, so it's never run in CI.
- Test (`scripts/test_release_audit.py`): with a temp-dir fixture of
  pyproject, Cargo, package.json and version.txt files, it reads the right
  version per kind. Tag lookup ignores tags owned by a longer registered prefix:
  `goldencheck-types-v0.3.0` must not count as a `goldencheck-v` release.

## Task 2: version-file fixes

- `packages/jvm/goldenmatch-spark/version.txt` containing `0.2.1`.
- `packages/rust/extensions/goldenflow-duckdb/Cargo.toml` from 0.1.0 to 0.1.1, plus
  its `Cargo.lock` entry.
- Neither changes a published artifact. Spark and the DuckDB extension still take
  their version from the tag until wave 5.

## Task 3: `.github/release/artifacts.json`

All 39 components from the audit plus `er-matcher` (`dispatch_only`). Fields per
the spec: `path`, `tag_prefix`, `kinds`, and optional `mcp`, `floor_dependents`,
`build` (kind-specific inputs: `manifest`, `build_deps`, `build_wasm`,
`expected_assets`), and `dispatch_only`.

`floor_dependents` at seed time:
- golden-suite members: goldenmatch, goldencheck, goldenflow, goldenpipe,
  infermap, goldenanalysis.
- natives to their Python host, read from each host's pyproject floor pins (the
  test in task 5 asserts every `*-native>=` pin in a Python package is covered).

## Task 4: release-please config and manifest

- `release-please-config.json`:
  - top level: `separate-pull-requests: true`, `draft: true`,
    `force-tag-creation: true`, and the `changelog-sections` type map from the
    spec. `bootstrap-sha` is left out, not stubbed: a placeholder would be a trap
    if release-please were switched on early. A one-line follow-up PR adds it
    with the wave-1 merge commit, before `RELEASE_PLEASE_ENABLED` is ever set.
  - plugins: `node-workspace`.
  - per package: `release-type`, `component`, `include-component-in-tag`
    (false only for goldenmatch), `extra-files` (`__init__.py`, `server.json`
    with `$.version` and `$.packages[0].version`, `Cargo.toml`
    `$.package.version`).
- `.release-please-manifest.json`: path to version, from the version files.
- Excluded on purpose: `er-matcher` (dispatch-only).

## Task 5: `scripts/check_release_registry.py`

Test first (`scripts/test_check_release_registry.py`), each case a small
fixture registry and config:

1. Component in one file but not the other: fails, naming it.
2. `dispatch_only` component present in the release-please config: fails.
3. Tag prefix that is a prefix of another's (`golden-suite-v` vs
   `golden-suite-v2-v`, or the real hazard `goldencheck-v` vs
   `goldencheck-types-v`): fails unless the longer one is also registered and the
   tag router resolves longest-first. The check asserts the router's resolution
   order, not just the prefixes.
4. Manifest version differs from the version file: fails.
5. `floor_dependents` names an unknown component: fails.
6. A Python package pins `<x>-native>=` but `<x>-native` doesn't list it as a
   floor dependent: fails.
7. Fewer than 30 components scanned: exit 2 (scan broken, not clean).
8. The real repo files: passes.

Then the implementation, exiting 0, 1 or 2 like the other gates. The version
file is chosen by component kind: four Python package dirs also hold a tooling
`package.json` (infermap's says 0.0.0), so "first file found" reads the wrong
one. A regression test pins this.

Wire it as a `ci.yml` job (`release_registry`) feeding `ci-required`, in the three
spots the root `CLAUDE.md` names:
- a `release_registry` entry in `.github/filters.yml` covering
  `.github/release/**`, `release-please-config.json`,
  `.release-please-manifest.json`, `scripts/check_release_registry.py`, its test,
  and every version file (`packages/**/pyproject.toml`, `packages/**/package.json`,
  `packages/**/Cargo.toml`, `**/version.txt`);
- the `changes.outputs.release_registry` line;
- the job's `if:` gate.

`scripts/check_filter_coverage.py` must pass.

## Task 6: `scripts/release_plan.py`

Turns release-please's action outputs (or a dispatch input) into the build
matrix.

- Input: `paths_released` JSON plus per-path outputs, **or**
  `--component X --mode dry-run|republish`.
- Output: one matrix entry per (component, kind) with the build inputs from
  `artifacts.json`, plus `tag` and `version`.
- Test: two components released → two entries with the right kinds; a
  two-kind component → two entries; an unknown path → hard failure; dispatch
  mode with a tag that resolves to the wrong component (the
  `goldencheck-types-v` / `goldencheck-v` case) → resolves correctly.

## Task 7: reusable build workflows

`_build-python.yml`, `_build-native.yml`, `_build-js.yml`, `_build-crate.yml`.
Each takes `component`, `path`, `version`, `tag` and kind-specific inputs, and
does: check, build, smoke-test, attest (`actions/attest`, skipped in dry-run since
attestations need `id-token`), upload the artifact.

- `_build-native.yml` runners: `ubuntu-latest`, `ubuntu-24.04-arm`,
  `windows-latest`, `macos-15`, and `macos-15-intel` behind a `use_intel_mac`
  input (task 9 decides the default).
- Every action pinned by SHA, matching the pins already used in the repo where
  one exists.
- `permissions: {}` at the top, `contents: read` per job; `timeout-minutes` on
  every job.
- `workflow_lint` (`scripts/check_workflow_yaml.py`) must pass.

The bespoke kinds (container, pg, spark-jar, duckdb-ext, gguf) get their builders
in wave 5.

## Task 8: `release.yml` skeleton

- Triggers: `push` to main, and `workflow_dispatch` with `mode`
  (`dry-run` only in wave 1) and `component`.
- The `release-please` job runs only if `vars.RELEASE_PLEASE_ENABLED == 'true'`;
  the variable is unset in wave 1.
- `plan`, then `build` (matrix calling the task 7 workflows).
- The `publish`, `finalize` and `post-release` jobs exist but are gated
  `if: false` with a `# enabled in wave 2` comment, so the shape is reviewable
  now.
- `concurrency: release-${{ component }}`.

## Task 9: probe `macos-15-intel`

Dispatch `release.yml` dry-run for `goldenmatch-native` three times, with
`use_intel_mac: true`, on different days or times. Record queue wait and result
in the PR body.

If all three pick up a runner within 30 minutes, `use_intel_mac` defaults to true.
Otherwise it defaults to false (cross-build on `macos-15`), and the spec's risk
note is updated with the measured waits.

## Task 10: dry-run everything and diff

- `scripts/release_compare.py <component>` downloads the dry-run artifacts and
  compares, against the last published release on the registry: file list
  inside each wheel or tarball, wheel tags, `Requires-Dist` / `dependencies`,
  and entry points.
- Run it for every registry component with a published baseline: 24 PyPI, 9 npm
  (`goldenmatch-wasm-runtime` has none) and 2 crates, so 35. The bespoke kinds get
  the same check in wave 5, once their builders exist.
- Any difference other than the version string is either explained in the PR or
  fixed.

## Task 11: prerequisite checklist

`scripts/release_checklist.py` generates `docs/release/prerequisites.md` from
`artifacts.json`:

1. The GitHub App: name, the two permissions, install on this repo only, and the
   secret names `RELEASE_APP_ID` / `RELEASE_APP_PRIVATE_KEY`.
2. The five environments and their deployment-branch and tag policies.
3. A table per registry with the exact trusted-publisher fields (owner, repo,
   workflow `release.yml`, environment) and the project's settings URL.
4. The tag-ruleset bypass for the App.
5. The one manual npm first publish for `goldenmatch-wasm-runtime`.

A test asserts that every non-dispatch component appears in the checklist exactly
once.

## Done when

- `check_release_registry.py`, `release_plan.py` and `release_audit.py` tests pass,
  and the registry job is green in CI.
- `workflow_lint` and filter coverage pass.
- Every component dry-runs green, and its diff is clean or explained.
- The `macos-15-intel` decision is made, with numbers.
- `docs/release/prerequisites.md` exists and Ben has the list.
- Nothing publishes, and no old workflow is touched.
