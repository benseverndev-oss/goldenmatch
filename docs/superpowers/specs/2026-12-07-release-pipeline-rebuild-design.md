# Release pipeline rebuild

Date: 2026-12-07
Status: design, awaiting approval (revised after an independent review the same day)
Supersedes: `2026-08-21-structured-release-process-design.md`. Its versioning rule
and MAJOR escape hatch carry over unchanged; its "replaces nothing" stance does not.
Amends: ADR 0019 (see "What ADR 0019 keeps").

## Problem

Releasing is spread over 47 workflow files and 3,967 lines. They publish 24 PyPI
packages, 10 npm packages, 2 crates, 7 container images, 5 streams of GitHub
Release assets and 6 MCP Registry listings, with about 25 tag schemes.

The duplication is the visible cost. The defects are the real one:

- **macOS wheel legs are broken today.** `_publish-native.yml`,
  `publish-goldenmatch-embed.yml`, `goldenflow-duckdb-dist.yml` and
  `r1-kernel-wheels.yml` run on `macos-14`, which GitHub retired on 2026-11-02
  ([changelog](https://github.blog/changelog/2026-10-01-github-actions-macos-14-runner-image-retirement/)).
  No macOS leg has run since then, so the next native release fails.
- **Long-lived tokens everywhere.** `PYPI_TOKEN`, `NPM_TOKEN` and `CRATES_IO_TOKEN`
  publish everything. Every PyPI job requests `id-token: write` but passes a
  password, so the OIDC path and PyPI attestations go unused.
- **Supply-chain evidence is spotty.** Only goldenmatch and the Postgres tarballs
  are signed or attested. No artifact has an SBOM.
- **Version checks are uneven.** `_publish-pypi.yml`, `_publish-native.yml`, embed,
  goldenfuzz and goldenphonetic never compare the tag to the version file, and
  `skip-existing: true` turns a mismatch into a silent no-op.
- **Token-triggered chains don't fire.** Events caused by `GITHUB_TOKEN` create no
  new workflow runs ([docs](https://docs.github.com/en/actions/concepts/security/github_token)).
  `publish-goldenmatch.yml` publishes its release with `GITHUB_TOKEN`, so
  `publish-mcp.yml`'s `release: published` listener doesn't fire on that path.
  Wave 2 confirms this against run history before deleting either file.
- **Immutable-release hazards.** `sign-release-assets.yml` uploads to published
  releases; `publish-er-matcher.yml` runs `gh release delete --cleanup-tag`;
  `goldenflow-duckdb-dist.yml` and both `cut-*native*` files publish with
  `gh release create`.
- **Dead or missing guards.** pg's version check is gated on an event that never
  fires. No publish workflow has a `concurrency` group, and the `_publish-*`
  templates have no `timeout-minutes`.
- **The decision is manual.** Every release needs a human to pick a version
  (see the 2026-08-21 spec for the data).

## Goals

1. One release workflow, one artifact registry, one set of rules for every artifact.
2. No long-lived registry credentials once migration completes.
3. Every artifact carries build provenance; every GitHub Release carries an SBOM.
4. A release can never publish a version that disagrees with its tag.
5. Versions and changelogs derive from conventional commits.
6. Nothing depends on one workflow triggering another through `GITHUB_TOKEN` events.

## Non-goals

- Changing existing tag names. goldenmatch keeps bare `v*`; everything else keeps
  `<component>-v*`. The one new prefix pair is the crate split (see the registry).
- Changing what gets built (targets, abi3, manylinux level, image list), apart
  from moving the retired macOS runner.
- Gating release *readiness* beyond the existing docs-sweep gate. CI already
  gates merges.
- `r1-kernel-wheels.yml` and `native-wheel-drift.yml`. They're a perf gate and an
  advisory drift check, not publishers. Only `r1-kernel-wheels.yml`'s macOS label
  changes, in the hotfix below.

## Hotfix ahead of the rebuild

A separate small PR (#3285) moves the four `macos-14` workflows to `macos-15` now,
so a release cut before the rebuild lands doesn't fail. It deliberately keeps
today's x86_64 cross-build on the arm64 runner.

The rebuild then tries `macos-15-intel` for x86_64. That's GitHub's last Intel
image, available until August 2027
([runner-images#13045](https://github.com/actions/runner-images/issues/13045)), and
building there replaces an untested cross-build with one that's smoke-tested on
real hardware. **Risk:** comments in today's workflows record that Intel `macos-13`
runners "queue indefinitely in this org", and third parties report capacity waits
on `macos-15-intel`. So it sits behind a repository variable,
`RELEASE_INTEL_MAC`, unset by default: until it's `true`, x86_64 macOS
cross-compiles on `macos-15` exactly as today and is the one leg without a smoke
test. Wave 1 probes `macos-15-intel` with dry runs and flips the variable only if
runners pick up reliably. Flipping it needs no code change.

## Design

### Overview

```
merge to main
  -> release.yml: release-please job (GitHub App token)
       - updates one standing "release <component> <version>" PR per component
       - when a release PR merges: creates the tag + a DRAFT release
         (draft: true, force-tag-creation: true)
  -> release.yml: plan job
       - reads release-please outputs + .github/release/artifacts.json
       - emits a build matrix for exactly the components released
  -> release.yml: build jobs (reusable workflows, one per artifact kind)
       - build, smoke-test (incl. version == plan), upload artifacts
  -> release.yml: publish jobs (written in release.yml itself; see below)
       - pypi / npm / crates / ghcr, each in its own environment, OIDC only
  -> release.yml: finalize job
       - attest + SBOM, bundles onto the draft, then publish the draft
  -> release.yml: post-release jobs
       - MCP Registry + Smithery sync, floor-bump PRs for dependents
```

Everything after release-please runs in the same workflow run, so nothing relies on
`release: published` or tag-push events fired by a bot token.

### The artifact registry

`.github/release/artifacts.json` lists every releasable component:

```json
{
  "goldenmatch": {
    "path": "packages/python/goldenmatch",
    "tag_prefix": "v",
    "kinds": ["python"],
    "mcp": true,
    "floor_dependents": ["golden-suite"]
  },
  "goldenmatch-native": {
    "path": "packages/rust/extensions/native",
    "tag_prefix": "goldenmatch-native-v",
    "kinds": ["native"],
    "floor_dependents": ["goldenmatch", "golden-suite"]
  },
  "goldenfuzz": {
    "path": "packages/rust/extensions/goldenfuzz-py",
    "tag_prefix": "goldenfuzz-v",
    "kinds": ["native"]
  },
  "goldenfuzz-core": {
    "path": "packages/rust/extensions/goldenfuzz-core",
    "tag_prefix": "goldenfuzz-core-v",
    "kinds": ["crate"]
  },
  "er-matcher": {
    "kinds": ["gguf"],
    "dispatch_only": true
  }
}
```

The `kinds` are `python`, `native`, `js`, `crate`, `container`, `pg`, `spark-jar`,
`duckdb-ext` and `gguf`.

**One release type per component.** The crates `goldenfuzz-core` and
`goldenphonetic-core` become their own components with their own versions and tags
(`<crate>-v*`). Today they share the wheel's tag, while the versions already
differ (crate 0.1.1, wheel 0.2.0) with nothing linking them. Their first new tags
seed from the current `Cargo.toml` versions.

**`floor_dependents`** generalizes the golden-suite lockstep. After a component
publishes, every listed dependent gets a floor-bump PR (see Post-release). It
covers golden-suite's members and the native wheels the Python packages require
(`goldenmatch` pins `goldenmatch-native>=0.2.3`).

`release-please-config.json` carries only what release-please understands. A new
gate, `scripts/check_release_registry.py`, asserts:

- both files list the same components with the same paths and tag prefixes, except
  entries marked `dispatch_only`, which must not appear in the release-please config;
- no tag prefix is a prefix of another component's, which guards the
  `golden-suite-v` / `goldensuite-mcp-v` clash;
- every `floor_dependents` entry names a real component;
- each component's manifest version equals its version file, so the two can't
  drift.

It doesn't compare against tags. An audit on 2026-12-07 found 23 published
versions with no tag (see Seeding).

Like the other `check_*.py` gates, it refuses to pass on a scan of fewer than 30
components.

### Versioning: release-please

Manifest mode with **`separate-pull-requests: true`**: one standing PR per
component. The default is a single combined PR, where one broken component would
block every release. The bump rule, the type map (`bench` and `diag` no-bump,
`release` excluded) and the MAJOR escape hatch (`!`, `BREAKING CHANGE:`,
`Release-As:`) are exactly those of the 2026-08-21 spec.

Per-component config:

- `include-component-in-tag: false` for goldenmatch (bare `v*`), `true` elsewhere.
- `release-type`: `python`, `node` or `rust`.
- `extra-files` for version carriers the release type doesn't know about:
  - `__init__.py` `__version__` for Python packages (generic updater, with the
    `x-release-please-version` marker comment);
  - `server.json` for MCP packages: `{"type": "json", "path": "server.json",
    "jsonpath": "$.version"}` and the same with `$.packages[0].version`;
  - `Cargo.toml` for native wheels: `{"type": "toml", "path": "Cargo.toml",
    "jsonpath": "$.package.version"}`, so the pyproject and crate versions can no
    longer drift.
- `draft: true` and `force-tag-creation: true`. The tag exists immediately, so the
  next release PR finds it, and the release stays a draft until its assets attach
  ([manifest-releaser.md](https://github.com/googleapis/release-please/blob/main/docs/manifest-releaser.md)).
- No workspace plugins. The `node-workspace` plugin was here at first, so a bump to
  `goldenmatch-wasm-runtime` would bump the packages that depend on it. It was
  removed on 2026-12-15: that runtime is private and bundled into each consumer,
  so the plugin never had that job. What it did instead was cut a no-change
  release of infermap and goldenpipe for every goldenmatch-js release, sometimes
  twice for the same bump. Those releases changed nothing users install: pnpm
  packs `workspace:^` as a caret range (goldenpipe 0.5.6, "for goldenmatch
  1.31.1", shipped `goldenmatch: ^1.31.0`), and infermap's goldenmatch is a dev
  dependency. No `cargo-workspace` plugin either: the Rust crates that publish
  are independent leaves.

**Seeding.** An audit on 2026-12-07 compared every component's version file, its
newest tag, and the version live on PyPI, npm or crates.io:

- **Every registry component's version file matches its registry.** The version
  files are the right seed.
- **23 published versions have no tag**: most natives, most npm packages,
  goldenmatch-duckdb, goldensuite-mcp 0.6.1, and the crates. They were published
  by manual dispatch, which never tags. release-please finds the previous release
  by tag, so tags are not a usable seed.
- **Two asset streams version from the tag, not a file.** `goldenmatch-spark` has no
  version file; it gets a `version.txt` (release type `simple`) seeded at 0.2.1.
  `goldenflow-duckdb`'s `Cargo.toml` says 0.1.0 while its newest tag is 0.1.1; the
  file is corrected to 0.1.1.
- **`goldenmatch-wasm-runtime` has never been published to npm.** It needs one
  manual first publish before a trusted publisher can be attached.

So `.release-please-manifest.json` is seeded from the version files, and every
component gets `bootstrap-sha` set to the cutover commit. The first release PR's
changelog starts there rather than replaying history, and release-please never has
to infer anything from the 297 existing tags, which include non-releases
(`main-pre-monorepo`, `bench-fixtures`, `v1`, the er-matcher tags). The seeding
script that produced the audit is committed as
`scripts/release_audit.py --registries` for reuse.

**Token.** release-please runs with a **GitHub App token**. PRs and tags made with
`GITHUB_TOKEN` trigger no workflows, so release PRs would never run `ci-required`
and could never leave the merge queue. The App gets `contents: write`,
`pull-requests: write` and `issues: write` (release-please labels its PRs through
the issues API) on this repo only, and `release.yml` scopes the token it mints to
those three. No tag ruleset exists today; if one is added over release prefixes,
the App goes on its bypass list.

**CI volume.** A release PR updates only when a commit touching that component's
path merges, and it changes only version files, the changelog and the manifest. So
it runs that component's normal path-filtered lanes, all on free standard runners;
nothing here touches a `large-*` runner. `ci.yml` gets a `concurrency` group with
`cancel-in-progress` for `release-please--*` branches, so a burst of merges costs
one run per release PR, not one per merge.

### Trusted publishing

PyPI's trusted publisher binds to a **top-level** workflow file. A reusable workflow
cannot be the trusted workflow
([PyPI docs](https://docs.pypi.org/trusted-publishers/troubleshooting/)). So:

- **Build** happens in reusable workflows (`_build-python.yml`, `_build-native.yml`,
  and so on). They hold no registry identity.
- **Publish** happens in jobs written directly in `release.yml`. Each one downloads
  the artifacts and publishes, which is PyPA's recommended minimum surface for a
  job holding an OIDC token.

| Registry | Mechanism | Notes |
|---|---|---|
| PyPI | `pypa/gh-action-pypi-publish`, no password | PEP 740 attestations generated automatically |
| npm | `pnpm pack` (resolves `workspace:` ranges), then `npm publish <tarball>` with npm >= 11.5.1 on Node >= 22.14 | OIDC; provenance automatic ([npm docs](https://docs.npmjs.com/trusted-publishers)) |
| crates.io | `rust-lang/crates-io-auth-action` exchanges OIDC for a short-lived token | |
| GHCR | `GITHUB_TOKEN` with `packages: write` | already token-free |
| GitHub Release | `GITHUB_TOKEN` with `contents: write` | |

Every PyPI project registers one trusted publisher: repo
`benseverndev-oss/goldenmatch`, workflow `release.yml`, environment `pypi`. npm and
crates.io register the same workflow. Nine of the 10 npm packages and both crates
already exist. `goldenmatch-wasm-runtime` doesn't, so it gets one manual first
publish before its trusted publisher is attached; any future new component does
the same, and the checklist documents it.

Environments: `pypi`, `npm`, `crates`, `ghcr`, `github-release`, each with a
deployment policy limited to `main` and the release tag patterns.

**Fallback during migration.** Each publish job uses OIDC by default. A repository
variable, `RELEASE_TOKEN_FALLBACK`, lists components whose trusted publisher isn't
configured yet; for those, the job uses the existing token. Publishers are
registered per component at its wave-2 cutover, not up front: npm drops a
trusted-publisher entry that sees no publish within 2 days. Once every component
has shipped one release through OIDC, the variable is emptied and the three token
secrets are deleted.

### Build jobs

One reusable workflow per kind. Each one:

1. **Builds.** Native wheels build on `ubuntu-latest` (x86_64),
   `ubuntu-24.04-arm` (aarch64), `windows-latest`, `macos-15` (arm64), and
   x86_64 macOS on `macos-15-intel` once `RELEASE_INTEL_MAC` is on (a
   cross-build on `macos-15` until then; see the hotfix section).
2. **Smoke-tests** on the same leg with `scripts/release_smoke.py`: the wheel
   installs into a clean venv, carries the version the plan expects, and every
   top-level module imports. That version check replaces the old "version
   matches tag" steps. A JS package checks `package.json` against the plan, runs
   tsc and vitest, and is packed with `pnpm pack` (which rewrites `workspace:`
   ranges); a crate runs `cargo package`, which builds from the packaged sources.
3. **Uploads** the artifacts for the publish job.

Builders hold only `contents: read`. Attestation happens in the publish job with
`actions/attest` (the older `attest-build-provenance` and `attest-sbom` are now
wrappers around it), on the downloaded bytes just before upload. A reusable
workflow whose job asks for `id-token` fails at startup unless its caller grants
it, and attesting at publish time binds the attestation to exactly what ships.

Behaviors carried over from today's workflows:

- **JS:** the `build_deps` and `build_wasm` inputs, and the check that the `.wasm`
  file is inside the tarball (`_publish-js.yml`).
- **pg:** the "exactly 9 assets" guard (PG 15/16/17 by arch).
- **spark-jar:** the aarch64 build and native self-test on `ubuntu-24.04-arm`.
- **Containers:** the `mirror` job that copies buildkit and binfmt into GHCR to dodge
  Docker Hub rate limits, and the `:main-<sha7>` and `:latest` tags. Those live in
  the edge workflow below.
- **gguf:** keeps its Modal source step and stays dispatch-only, since its version
  isn't derived from commits. Its `gh release delete --cleanup-tag` step is dropped:
  with immutable releases that burns the tag.

### Finalize

For each released component:

1. Generate an SPDX SBOM with `anchore/sbom-action` (syft) from the built
   artifacts, and attest it with `actions/attest`.
2. Attach the assets, the SBOM and the attestation bundles to the **draft**
   release.
3. `gh release edit <tag> --draft=false` (`--latest` only for goldenmatch).

GitHub attestations are Sigstore-backed and verifiable with
`gh attestation verify`, so the separate cosign blob signatures go away, and with
them `sign-release-assets.yml`. Retro-signing a published immutable release isn't
possible anyway.

**Release notes.** release-please writes each release's notes from the changelog
section it generated, in the same `## [x.y.z]` shape goldenmatch's CHANGELOG uses
today. Narrative is added by editing that section on the release PR before merging.
Wave 2 verifies that an edit survives release-please's next force-push of the PR
branch. If it doesn't, narrative goes in a `RELEASE-NOTES.md` fragment that the
finalize job appends.

### Post-release

- **MCP Registry and Smithery.** Runs after the PyPI publish job, for components
  with `"mcp": true`. `mcp-publisher` is pinned to a version and checksum instead
  of `releases/latest`. Carried over unchanged:
  - the PyPI-visibility poll;
  - "duplicate version" treated as success;
  - Smithery skipping quietly when `SMITHERY_API_KEY` is absent or a server
    isn't listed (404).

  A `mcp-sync` dispatch mode (`all` or one package) replaces `publish-mcp.yml`'s
  drift-closing dispatch.
- **Floor bumps.** For each entry in the released component's `floor_dependents`,
  the job opens or updates a PR titled `fix(<dependent>): require <member> >=
  <version>`. It uses the App token so CI runs. Because it's a `fix`, release-please
  folds it into the dependent's standing PR as a PATCH. The member is on PyPI
  before this PR exists, so "member first" holds by construction.

  This is two merges per golden-suite release (the floor bump, then golden-suite's
  release PR), and several member releases mean several floor-bump PRs. Each one
  updates the same golden-suite release PR, so golden-suite still cuts once.

  Until a dependent's own component migrates (waves 2 and 3), the manual floor rule
  in `release-and-registries.md` still applies to it.
- **Containers.** The `container` kind builds and pushes versioned images. The
  `:latest` and `:main-<sha7>` build on main moves to a small `containers-edge.yml`
  that reuses the same build workflow and the mirror job. It's a CI artifact, not a
  release.

### The docs-sweep gate

`scripts/check_docs_sweep.py` compares `docs/.docs-sweep.json` with the goldenmatch
version, and must not run on every PR. Under release-please:

- The marker is bumped by the normal rollout-docs-sweep PR on `main`, never on the
  release branch. release-please force-pushes its branch, so a marker commit there
  would be lost, and an `extra-files` entry would defeat the gate.
- The gate becomes a `ci.yml` job whose filter is "the goldenmatch version line
  changed in `.release-please-manifest.json`". It runs on the release PR and on its
  merge-queue entry, since the queue is path-filtered too, and feeds `ci-required`.
  Until the sweep PR lands, the goldenmatch release PR can't merge, which is exactly
  the gate's job.
- `skip_docs_sweep_gate` survives as a `Release-As`-style escape: a
  `docs-sweep: skip` label on the release PR.

### Manual paths

`release.yml` keeps a `workflow_dispatch` with four modes:

- `dry-run <component>` builds and verifies everything without publishing.
- `republish <tag>` reruns build and publish for an existing tag, for a partial
  failure where the draft is still a draft. This is the **only** mode where uploads
  use `skip-existing`, so files that already landed are skipped instead of failing.
  A normal release treats a duplicate upload as a failure.
- `mcp-sync <package|all>` re-syncs the MCP Registry and Smithery.
- `gguf` is the ER-matcher model release.

There's no other way to publish. A trusted publisher bound to `release.yml` makes
that structural.

### Hardening applied everywhere

- Every third-party action is pinned by full SHA with a version comment;
  Dependabot's `github-actions` ecosystem keeps them current.
- `permissions: {}` at workflow level, granted per job.
- A `concurrency` group per component (`release-<component>`, no cancel).
- `timeout-minutes` on every job.
- `actions/checkout` with `persist-credentials: false` in build jobs.
- No `pull_request_target`, and no untrusted input interpolated into `run:` lines.

**Tag signing.** `cut-goldenmatch-release.yml` signs tags with
`NATIVE_TAG_SSH_SIGNING_KEY`; tags created by release-please through the API are
not signed. Build provenance attestations replace that evidence, since they bind
each artifact to the exact commit and workflow. The key secret is retired in wave 6.

## What ADR 0019 keeps

- The workflow owns the GitHub Release lifecycle. Humans never
  `gh release create` a release tag.
- A release stays a draft until its assets are attached, then is published once.
  Immutability seals it.

What changes is who creates the tag and the draft: release-please, via the App,
rather than a human pushing a tag. `cut-goldenmatch-release.yml`'s two preflight
checks move earlier. Version lockstep becomes structural through `extra-files`, and
the docs-sweep gate becomes a release-PR check.

## Rollout

Each wave is one PR. A wave deletes the old workflows for its components in the
same PR that moves them, so two systems never publish the same component.

0. **Prerequisites (manual, by Ben).** Create the GitHub App. Create the five
   environments. Register trusted publishers: 24 PyPI projects, 10 npm packages,
   2 crates. Add the App to any tag ruleset bypass list. A generated checklist with
   exact field values lands with wave 1.
1. **Skeleton.** This wave adds:
   - `release.yml` and the reusable build workflows;
   - `artifacts.json`, `release-please-config.json`, and the manifest seeded from
     version files;
   - `check_release_registry.py` with tests;
   - the `dry-run` mode.

   No component is enabled yet. Verified by dry-running every component and diffing
   each built artifact's file list and wheel tags against its last published
   release.
2. **goldenmatch, golden-suite and goldenmatch-native.** This proves bare tags,
   floor-bump PRs, the MCP sync, the docs-sweep gate and release-notes editing.
   Deletes `publish-goldenmatch.yml`, `cut-goldenmatch-release.yml`,
   `publish-golden-suite.yml`, `publish-goldenmatch-native.yml`,
   `cut-native-release.yml` and `publish-mcp.yml`.
3. **Remaining Python and native wheels, plus the two crates.** Deletes the
   per-package PyPI and native callers, `cut-goldengraph-native.yml`, and
   `_publish-pypi.yml` / `_publish-native.yml`.
4. **npm.** Deletes the 10 JS callers and `_publish-js.yml`.
5. **Bespoke streams**: containers, pg, spark-jar, duckdb-ext and gguf. Deletes
   their workflows and `sign-release-assets.yml`.
6. **Cleanup.**
   - Empty `RELEASE_TOKEN_FALLBACK`, then delete `PYPI_TOKEN`, `NPM_TOKEN`,
     `CRATES_IO_TOKEN` and `NATIVE_TAG_SSH_SIGNING_KEY`.
   - Rewrite `context-network/operations/release-and-registries.md`.
   - Add an ADR amending 0019, and update the root `CLAUDE.md` release line.

## Risks and known limitations

- **The App is a new credential.** It's narrower than the tokens it replaces (one
  repo, two permissions, no registry access), but it's a secret to rotate.
- **The MAJOR guard is convention**, carried over from the 2026-08-21 spec.
- **The first release per component after cutover** is the real test of its trusted
  publisher. The token fallback covers a misconfigured one. `dry-run` can't, because
  the OIDC exchange only happens at publish time.
- **`macos-15-intel` ends in August 2027.** After that, x86_64 macOS wheels go back
  to cross-builds with no on-hardware test (unset `RELEASE_INTEL_MAC`), or are
  dropped. That decision belongs to mid-2027.
- **One workflow file is a single point of failure.** That's the point (one trusted
  identity). It's mitigated by the registry gate, `dry-run` and per-component
  concurrency.
- **Unverified until wave 2:**
  - that a release-notes edit survives a release-please force-push (fallback
    described above);
  - that `extra-files` TOML and JSON updaters work alongside the `python` release
    type. The docs show the updaters but not that pairing; wave 1's dry run
    exercises it.
