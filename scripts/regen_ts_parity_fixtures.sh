#!/usr/bin/env bash
#
# Canonical regeneration entrypoint for the TypeScript cross-language parity
# fixtures (#856). Runs EVERY Python emitter that produces a committed TS parity
# fixture, in place. After running, `git diff` shows any drift and
# `scripts/check_ts_parity_freshness.py` is the gate that fails CI on
# non-allowlisted drift (with a float tolerance).
#
# Before this, regenerating the fixtures was tribal knowledge spread across a
# dozen emitter scripts with different argument conventions; this is the single
# source of truth.
#
# Usage (from anywhere in the repo):
#     scripts/regen_ts_parity_fixtures.sh
#
# Requires `goldenmatch` and `goldenpipe` importable. Set PYTHON to choose the
# interpreter (defaults to `python`); CI uses the uv venv:
#     PYTHON=.venv/bin/python scripts/regen_ts_parity_fixtures.sh
#
# Two fixtures are produced here but ALLOWLISTED by the gate (their content is
# optional-dependency-sensitive controller-execution output): the emitters still
# run for completeness, but the checker does not compare them. See
# scripts/check_ts_parity_freshness.py ALLOWLIST.
set -euo pipefail

export POLARS_SKIP_CPU_CHECK=1
export PYTHONIOENCODING=utf-8

PY="${PYTHON:-python}"
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"

GM="packages/python/goldenmatch"
GP="packages/python/goldenpipe"
PARITY="packages/typescript/goldenmatch/tests/parity"

# $PY may be a multi-word launcher ("uv run python"); intentional word-split.
# shellcheck disable=SC2086

echo "== goldenmatch: controller-stoppoint (allowlisted) + indicators + negative-evidence =="
$PY "$GM/scripts/emit_ts_parity_fixtures.py" \
    --out "$PARITY/controller-stoppoint-fixtures.json" \
    --indicators-out "$PARITY/indicators-fixtures.json" \
    --ne-out "$PARITY/negative-evidence-fixtures.json"

echo "== goldenmatch: agent decisions (analyze + select_strategy) =="
# Arrow-native since 2026-07-25, so this runs polars-free; wiring it here closes
# the #856 hole that let the select_strategy pprl-gate drift sit undetected.
$PY "$GM/scripts/emit_agent_fixtures.py"

echo "== goldenmatch: anomaly + rapidfuzz scorer goldens =="
$PY "$GM/scripts/emit_anomaly_fixture.py"
$PY "$GM/scripts/emit_scorer_parity_fixtures.py"

echo "== goldenmatch: domain comparators (date_diff / geo_haversine / array_intersect) =="
$PY "$GM/scripts/emit_domain_comparator_fixtures.py"

echo "== goldenmatch: blocking strategies (lsh / perceptual) =="
$PY "$GM/scripts/emit_blocking_parity_fixtures.py"

echo "== goldenmatch: semantic catalog emitters (metricflow / cube / osi) =="
$PY "$GM/scripts/emit_semantic_catalog_fixtures.py"

echo "== goldenmatch: semantic model certifier (consume side) =="
$PY "$GM/scripts/emit_semantic_certify_fixtures.py"

echo "== goldenmatch: semantic model parsers (full cube/osi round-trip) =="
$PY "$GM/scripts/emit_semantic_parse_fixtures.py"

echo "== goldenmatch: semantic metric-aware roles (blocking.py) =="
$PY "$GM/scripts/emit_semantic_roles_fixtures.py"

echo "== goldenmatch: ER-resolution fragmentation reduction (key_integrity.py) =="
$PY "$GM/scripts/emit_fragmentation_reduction_fixture.py"

echo "== goldenmatch: resolution-tier undercount Wilson CI (key_integrity.py) =="
$PY "$GM/scripts/emit_undercount_ci_fixture.py"

echo "== goldenmatch: certificate trust-verdict block (key_integrity_certificate.py) =="
$PY "$GM/scripts/emit_certificate_verdict_fixture.py"

echo "== goldenmatch: v2 (planner / EM / domain / tuners / blocker / clustering / golden) =="
$PY "$GM/scripts/emit_v2_parity_fixtures.py" --out "$PARITY/v2-fixtures.json"

echo "== goldenmatch: numeric / golden-strategy / transform fixtures =="
$PY "$GM/scripts/generate_parity_fixtures.py" --out "$PARITY/fixtures"

echo "== goldenmatch: config-edits / config-optimizer / pprl / resolve =="
$PY "$GM/scripts/emit_config_edits_fixture.py"
$PY "$GM/scripts/emit_config_optimizer_fixture.py"
$PY "$GM/scripts/emit_pprl_fixture.py"
$PY "$GM/scripts/emit_resolve_fixture.py"
$PY "$GM/scripts/emit_identity_conformance.py"

echo "== goldenmatch: auto-config cross-engine conformance (decisions + controller verdict) =="
# Pins its own env (GOLDENMATCH_NATIVE=0, memory off, wall budget lifted), so the
# output is reproducible here without the native wheel.
$PY "$GM/scripts/emit_autoconfig_conformance.py"

echo "== goldenmatch: autoconfig-verify (allowlisted; regenerated for completeness) =="
$PY "$GM/tests/parity/export_ts_fixtures.py"

echo "== goldenpipe: pipe parity =="
$PY "$GP/scripts/emit_ts_parity_fixtures.py"

echo
echo "Done. Verify freshness with:  $PY scripts/check_ts_parity_freshness.py"
