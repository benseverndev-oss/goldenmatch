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
Each takes `component`, `version`, `ref` and kind-specific inputs, builds,
smoke-tests, and uploads `dist-<component>[-<leg>]` artifacts. Builders hold only
`contents: read`; attestation moves to the publish job (a reusable workflow whose
job asks for `id-token` fails at startup unless the caller grants it, and
attesting at publish binds it to exactly what ships).

- `scripts/release_smoke.py` (test: `scripts/test_release_smoke.py`): installs the
  runner's wheel into a clean venv with `--no-index --find-links dist`, checks the
  installed version equals the plan's, imports every top-level module. No
  compatible wheel is a failure. This replaces every old "version matches tag"
  step.
- `_build-native.yml` legs: `ubuntu-latest` (x86_64), `ubuntu-24.04-arm`
  (aarch64), `windows-latest`, `macos-15` (arm64), each smoke-tested. x86_64 macOS
  runs on `macos-15-intel` when `intel_mac` is on (release.yml passes
  `vars.RELEASE_INTEL_MAC`), else cross-compiles on `macos-15` without a smoke
  test. `mac_x86_64: false` (goldenmatch-embed) drops that leg; `linux_openssl`
  installs OpenSSL headers in the manylinux container.
- `_build-python.yml`: `web_frontend` runs goldenmatch's `build_web.py` first;
  `twine check --strict` with a current twine.
- `_build-js.yml`: version check against the plan, workspace deps, optional WASM
  (with a tarball check), tsc, vitest, build, `pnpm pack`.
- `_build-crate.yml`: version check via `cargo metadata`, `cargo package`.
- Every action pinned by SHA; `permissions: {}` at the top; `timeout-minutes` on
  every job; `persist-credentials: false`; inputs reach shell via `env:` only.
  `zizmor --offline` reports no findings, and `workflow_lint` passes.

The release-plan matrix entries carry every build flag explicitly
(`BUILD_DEFAULTS` in `release_plan.py`). GitHub expressions coerce `null` and
`false` alike, so `matrix.mac_x86_64 != false` would have read an absent key as
false and silently dropped every Intel macOS wheel.

The bespoke kinds (container, pg, spark-jar, duckdb-ext, gguf) get their builders
in wave 5. Until then the planner refuses a plan containing one.

## Task 8: `release.yml` skeleton

- Triggers: `push` to main, and `workflow_dispatch` with `mode` (`dry-run` only in
  wave 1) and `component`.
- `release-please` (`googleapis/release-please-action` v5.0.0, whose only breaking
  change from v4 is the Node 24 runtime) runs only if
  `vars.RELEASE_PLEASE_ENABLED == 'true'`; unset in wave 1. Its App token is
  scoped to `contents: write` and `pull-requests: write`.
- `plan`, then `build-python` / `build-native` / `build-js` / `build-crate`, one
  job per kind because a reusable workflow's `uses:` must be static. A release
  builds its tag; a dry run builds the dispatched commit.
- `publish`, `finalize` and `post-release` exist as `if: false` jobs whose only
  step fails, so switching one on early is loud.
- `concurrency: release-<component>`, never cancelling in progress.

## Task 9: merge the skeleton, then probe `macos-15-intel`

`workflow_dispatch` only runs workflows that exist on the default branch, so the
dry runs need this skeleton merged first. That is safe: nothing in it can publish
and release-please is off.

After merge, dispatch `release.yml` dry-run for `goldenmatch-native` three times
with `RELEASE_INTEL_MAC=true`, at different times of day, and record queue wait
and result. If all three pick up a runner within 30 minutes, leave the variable
on. Otherwise unset it and update the spec's risk note with the measured waits.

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

1. The GitHub App: the three permissions (contents, pull requests, issues),
   install on this repo only, and the secret names `RELEASE_APP_ID` /
   `RELEASE_APP_PRIVATE_KEY`.
2. The five environments and their deployment-branch and tag policies.
3. A table per registry with the exact trusted-publisher fields (owner, repo,
   workflow `release.yml`, environment) and the project's settings URL.
4. The tag-ruleset bypass for the App.
5. The one manual npm first publish for `goldenmatch-wasm-runtime`.

A test asserts that every non-dispatch component appears in the checklist exactly
once, and that the committed copy is current. Publishers are registered per
component at wave-2 cutover, because npm drops an entry unused for 2 days.

## Done when

- `check_release_registry.py`, `release_plan.py`, `release_audit.py` and
  `release_smoke.py` tests pass, and the registry job is green in CI.
- `workflow_lint` and filter coverage pass.
- Every component dry-runs green, and its diff is clean or explained.
- The `RELEASE_INTEL_MAC` decision is made, with measured queue waits.
- `docs/release/prerequisites.md` exists and Ben has the list.
- Nothing publishes, and no old workflow is touched.
