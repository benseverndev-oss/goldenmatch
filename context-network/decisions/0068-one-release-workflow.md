# 0068 — One release workflow: release-please, trusted publishing, `release.yml`

**Status:** accepted (2026-12-08, Ben) • **Shipped:** #3286 (wave 1), #3294, #3306, #3307, #3308 (waves 2–5) • **Amends:** [0019](0019-immutable-releases-publish-flow.md) • **Spec:** [2026-12-07 release pipeline rebuild](../../docs/superpowers/specs/2026-12-07-release-pipeline-rebuild-design.md)

## Context
By December 2026, 40 distributables were released by about 45 workflows:
- per-package `publish-*.yml` callers;
- three cutters that pushed tags from a runner;
- bespoke streams for pg, spark, duckdb, containers and the ER-matcher GGUF.

Each stream had its own tag convention, version guard and release-asset code.

They drifted.
- The pg version check was gated on an event that never fired.
- pg's SQL `cp` list stopped a version short of its own `default_version`.
- 23 published versions had no tag.
- The streams all authenticated with long-lived registry tokens.

0019 had fixed the immutable-releases ordering, but only for the streams that copied it.

## Decision
Every component releases through **one workflow, `.github/workflows/release.yml`**.

- **Versions come from release-please.** Each component in
  `release-please-config.json` gets a standing release PR built from conventional
  commits. Merging it creates the tag and a **draft** release.
- **Dispatch-only components:** goldenmatch-pg and er-matcher.
  - goldenmatch-pg's version is set by the PR that writes its SQL, so it releases
    with `mode=cut` from main. That run creates the draft at the dispatched commit.
  - The ER-matcher GGUF uses `mode=gguf` with a fresh tag. A used tag is refused,
    never deleted and recreated.
- **One registry, `.github/release/artifacts.json`.** It says what each component
  builds (`kinds`), how its tag is spelled, which images it ships, and which
  dependents get a floor-bump PR. `scripts/check_release_registry.py` keeps it, the
  release-please config and the manifest in agreement.
- **Builders are reusable workflows** (`_build-<kind>.yml`) that build and verify
  only. Each ends in one `dist-<component>` artifact. No builder holds a registry
  identity.
- **Publishing uses trusted publishing (OIDC)** from the `pypi`, `crates` and `npm`
  environments. The `RELEASE_TOKEN_FALLBACK` repo variable (a JSON list of
  components) switches one component back to its token. It's the escape hatch for a
  misconfigured publisher, and it's empty by default.
- **`finalize` owns the GitHub Release.** It attaches the assets and the SBOM or
  provenance bundle to the draft, then publishes it once. Container images are
  pushed after that, tagged with the version.

## What this keeps from 0019
- The workflow owns the release lifecycle. Humans never `gh release create` a
  release tag; a published immutable release burns its tag name for good.
- A release stays a draft until its assets are attached, then is published once.

## What it changes
- **Who creates the tag and the draft.** release-please creates them through the
  release App, or the `cut` job does for a dispatch-only component. A human no
  longer pushes a tag, and the `cut-*-release.yml` runner cutters are gone.
- **Version lockstep is structural.** release-please `extra-files` rewrite every
  version literal (`x-release-please-version` markers, `uv.lock`), so the cutters'
  preflight checks have nothing left to catch.
- **Signed tags are replaced by build provenance.** Tags created by the API are
  unsigned. Provenance attestations bind each artifact to the commit and workflow,
  which is the evidence the SSH-signed tag used to carry.

## Retiring the tokens
`PYPI_TOKEN`, `NPM_TOKEN` and `CRATES_IO_TOKEN` stay until each registry has
published one release by OIDC. The first release per component is the real test of
its trusted publisher; `dry-run` can't prove one, because the OIDC exchange only
happens at publish time.

The trusted publishers were registered on 2026-12-08: 21 PyPI projects and 2 crates.

npm entries lapse if unused for 2 days. All 9 npm publishers were registered
the same day and validated by a release of every npm package that evening
(#3310, #3320; #3321 fixed the publish step).

`goldenmatch-wasm-runtime` is a private workspace package, not a release
component: tsup inlines it (`noExternal`) into every package that uses it, so
no published package imports it. Once every registry has published through
its trusted publisher, delete each token and turn on crates.io's "require
trusted publishing".

## Consequences
- `.github/workflows` shrank from 133 files to 55 across #3304–#3308. Every stream
  now gets the same draft → attach → publish ordering and the same version guard.
- One workflow file is a single point of failure. The registry gate, `dry-run` and
  per-component concurrency mitigate that, and one trusted identity per registry is
  the point.
- The release App is a new credential to rotate. It's narrower than the tokens it
  replaces: one repo, two permissions, no registry access.

---
**Classification:** decision/accepted • **Last updated:** 2026-12-08
