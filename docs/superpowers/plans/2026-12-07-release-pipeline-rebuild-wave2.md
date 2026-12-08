# Release pipeline rebuild: wave 2 (goldenmatch, golden-suite, goldenmatch-native)

Spec: `docs/superpowers/specs/2026-12-07-release-pipeline-rebuild-design.md`
Branch: `ci/release-wave2` (in the main checkout, no worktree)

Wave 2 cuts three components over to `release.yml`: release-please opens their
release PRs, and merging one publishes to PyPI by trusted publishing, attests,
attaches an SBOM, seals the draft release, syncs the MCP listing and opens
floor-bump PRs. The old workflows for those three are deleted in the same PR, so
two systems never publish one component.

Wave 1's exit check passed on 2026-12-07: all 36 dry runs built, and every
difference from the live releases traced to commits merged since those releases.

## Decisions this plan makes that the spec left open

1. **release-please sees only cut-over components.** release-please has no
   per-package off switch and reads its config through the API at the target
   branch, so a runtime-filtered config isn't possible. The 36 components still on
   the old workflows move to `release-please-config.pending.json`.
   `check_release_registry.py` checks the union of the two files against the
   registry, the same way it checks the single file today. Each later wave moves
   entries from pending to live. Flipping `RELEASE_PLEASE_ENABLED` then opens 3
   release PRs, not 39.
2. **`publish-mcp.yml` is trimmed, not deleted.** It also syncs goldencheck,
   goldenflow, goldenpipe, infermap and goldenanalysis, which keep releasing
   through the old workflows until wave 3. Wave 2 removes goldenmatch from its
   tag map and dispatch list; wave 3 deletes the file.
3. **Artifact download is exact, not a prefix glob.** `dist-goldenmatch*` would
   also pull `dist-goldenmatch-native-*`. The plan emits each component's
   artifact pattern (`dist-<c>` for python, `dist-<c>-*` for native), and a test
   asserts no pattern matches another component's artifact names.

## Task 1: split the release-please config

- Move every package except goldenmatch, golden-suite and goldenmatch-native
  into `release-please-config.pending.json`, with the same shape (`packages`
  only; top-level options stay in the live file).
- `check_release_registry.py`: the live and pending package sets must be
  disjoint, their union must equal the registry minus `dispatch_only`, and a
  pending file with top-level options fails (they'd be silently ignored).
- `release_plan.py --mode release|republish` refuses a component that isn't in
  the live config: the old workflow still owns it.
- Tests first in `scripts/test_check_release_registry.py` and
  `scripts/test_release_plan.py`.

## Task 2: plan outputs for publish and finalize

`release_plan.py` adds a `components` output: one entry per released component
with `component`, `version`, `tag`, `registry` (`pypi` for python and native),
`artifact_pattern`, `mcp`, `floor_dependents`, `latest` (true only for
goldenmatch), plus `has_components`. Tests cover the pattern uniqueness rule
(decision 3) across the whole registry.

## Task 3: `release.yml` publish, finalize, post-release

- **Dispatch modes:** `dry-run` (component), `republish` (tag), `mcp-sync`
  (`goldenmatch` or `all`). `release` comes only from release-please.
- **`publish-pypi`** (environment `pypi`, `id-token: write`,
  `attestations: write`): downloads the component's artifacts, runs a current
  `twine check`, attests build provenance with `actions/attest`, then
  `pypa/gh-action-pypi-publish` with no password. Components listed in the
  `RELEASE_TOKEN_FALLBACK` variable (JSON list) pass `PYPI_TOKEN` instead.
  `skip-existing` only in `republish`. Runs only if every build job it needs
  succeeded or was skipped, and `mode` is `release` or `republish`.
- **`finalize`** (environment `github-release`, `contents: write`): SPDX SBOM
  with `anchore/sbom-action`, attested; uploads the dists, SBOM and attestation
  bundles to the draft; `gh release edit --draft=false` with `--latest` for
  goldenmatch only. Release notes are release-please's.
- **`post-release`**:
  - MCP sync for `mcp: true` components, carried over from `publish-mcp.yml`:
    PyPI visibility poll, duplicate version is success, Smithery skips quietly.
    `mcp-publisher` pinned to a version and SHA-256.
  - Floor bumps: `scripts/release_floor_bump.py <member> <version> <dependent>`
    raises every `<member>[extras]>=X` pin in the dependent's pyproject (both
    goldenmatch-native pins in goldenmatch, including the marker one), and the
    job opens or updates `release-floor/<dependent>-<member>` as
    `fix(<dependent>): require <member> >= <version>` with the App token.
    Test-first: extras and markers kept, `goldenmatch` never matches
    `goldenmatch-native`, a pin already at or above the version is left alone.
- `scripts/test_release_plan.py`'s workflow tests extend to the new jobs: every
  job has `timeout-minutes`, no job below a skippable one lacks a status check,
  and publish never runs in `dry-run`.

## Task 4: CI around release PRs

- `ci.yml` already cancels superseded PR runs per head branch, which covers `release-please--*` branches. No change needed.
- `docs_sweep` job: filter `release_manifest` (`.release-please-manifest.json`);
  the job runs `scripts/check_docs_sweep.py` only when the goldenmatch version
  in the manifest differs from the merge base, and skips when the PR carries the
  `docs-sweep: skip` label. Feeds `ci-required`.

## Task 5: delete the old workflows

Delete `publish-goldenmatch.yml`, `cut-goldenmatch-release.yml`,
`publish-golden-suite.yml`, `publish-goldenmatch-native.yml` and
`cut-native-release.yml`; trim `publish-mcp.yml` (decision 2). Before deleting,
confirm from run history whether `publish-mcp.yml` ever fired on a goldenmatch
release published by `GITHUB_TOKEN` (the spec's open question), and record the
answer in the PR. Sweep every reference (`rg` for each file name): root
`CLAUDE.md`'s release line, `release-and-registries.md`, `native-runtime.md`,
`filters.yml`, `golden-suite.yml`, `.claude/doc-surfaces.md`.

## Task 6: checklist and docs

`scripts/release_checklist.py` and `docs/release/prerequisites.md` get a wave-2
section: register the PyPI trusted publisher for goldenmatch, golden-suite and
goldenmatch-native (workflow `release.yml`, environment `pypi`); add the `pypi`
environment's deployment policy (`main`, `v*`, `golden-suite-v*`,
`goldenmatch-native-v*`); then set `RELEASE_PLEASE_ENABLED=true`.

## After merge (Ben, with me)

1. Register the three trusted publishers and the `pypi` policy.
2. Set `RELEASE_PLEASE_ENABLED=true`. Expect 3 release PRs.
3. Edit the goldenmatch release PR's changelog section, push an unrelated
   goldenmatch commit to main, and check the edit survives release-please's
   force-push (spec open item). If it doesn't, add the `RELEASE-NOTES.md`
   fragment fallback.
4. Merge the smallest release PR first (golden-suite) as the live test.
