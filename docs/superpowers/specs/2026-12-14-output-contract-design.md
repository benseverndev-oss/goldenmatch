# Output contract: one source of truth for what users and agents see

**Status:** approved 2026-12-14 (Ben): all six surfaces, breaking text changes accepted,
all five phases. **Decision:** [ADR 0071](../../../context-network/decisions/0071-one-output-contract-across-surfaces.md).

## 1. Problem (measured 2026-12-14, `main`, zero-config dedupe of 4,000 people rows)

| Surface | What it does today |
|---|---|
| Python API | `repr(result)` is `DedupeResult(records=4000, clusters=312, match_rate=100.0%)`. About 30 public attributes. `clusters` holds tuple-keyed dicts that `json.dumps` rejects. Every `logger.warning` reaches stderr, because Python's last-resort handler prints them when nothing is configured |
| Python CLI | 16 lines of stderr, mostly internal state (`iter=v0, stop_reason=BUDGET_ITERATIONS, failing_subprofile=cluster`) and a box-drawn controller table. Blank lines in stdout. **The paths of the files written are never printed.** `--quiet` leaves the warnings. No JSON mode (`--format` means csv/parquet). A missing file prints a raw Rust error: `No such file or directory (os error 2)` |
| TypeScript CLI | Different wording for the same result (`clusters` / `match rate` where Python says `entities` / `duplicate groups`) |
| Help | `dedupe --help` is 95 lines for 43 options; 43 top-level commands |

Scale of the warning audit: 246 `logger.warning` sites in 80 files, 362 CLI print
calls (Python) and 23 `console.warn` sites (TypeScript). The design must make
"what reaches a user" a deliberate choice, without touching every site.

## 2. The contract

1. **stdout is results; stderr is diagnostics.** With `--json`, stdout carries
   exactly one JSON document and nothing else.
2. **Three levels.** `--quiet`: errors only. Default: the run summary plus
   warning-level notices. `--verbose`: also info-level notices, plus the library's
   own log records (today's behavior).
3. **Every default-level message says what happened, why it matters and what to
   do.** Internal identifiers (`iter`, `stop_reason`, `subprofile`, `v0`) appear only
   under `--verbose`.
4. **Plain ASCII in default text output.** Rich styling is fine on a TTY, but must
   carry no meaning beyond the text.
5. **The same run produces the same summary on every surface**, at the Exact
   conformance level (0047 §3.3), excluding volatile fields (§4.3).

## 3. The catalog

`packages/python/goldenmatch/goldenmatch/output/contract/catalog.json` is the only place
wording lives. The TypeScript package imports it, and tsup inlines it, so there is no copy.

```jsonc
{
  "version": 1,
  "summary": {
    "schema": "goldenmatch.run-summary/v1",
    "headline": {
      "dedupe": "Deduplicated {records|count} into {entities|count} ({duplicate_groups|count}, {match_rate|pct} of records matched).",
      "match":  "Matched {matched_records|int} of {records|count} ({unmatched_records|int} unmatched)."
    },
    "confidence": {
      "green": "Confidence: high.",
      "amber": "Confidence: medium. {reason}",
      "red":   "Confidence: low. {reason}"
    },
    "outputs_heading": "Wrote:",
    "next_heading": "Next:"
  },
  "nouns": { "records": ["record", "records"], "duplicate_groups": ["duplicate group", "duplicate groups"] },
  "confidence_reasons": { "cluster": "The clusters look unstable.", "rollup": "Several checks are borderline." },
  "outputs": { "deduplicated": "one row per entity", "golden": "golden records" },
  "next_steps": { "review": { "command": "goldenmatch review {files}", "why": "check the uncertain clusters by hand" } },
  "notices": {
    "GM-W001": {
      "slug": "native-unavailable",
      "level": "warning",
      "message": "Running without the native (Rust) kernel, on the pure-Python fallback, which is several times to tens of times slower. Reason: {reason}.",
      "fix": "{fix_hint}. To choose pure Python deliberately and silence this, set GOLDENMATCH_NATIVE=0."
    }
  },
  "errors": {
    "GM-E001": { "slug": "input-not-found", "exit": 1, "message": "Input file not found: {path}", "fix": "Check the path; relative paths resolve from {cwd}." }
  },
  "exit_codes": { "ok": 0, "input": 1, "usage": 2, "internal": 3 }
}
```

**Template mini-language.** Placeholders are `{name}` or `{name|fmt}`, with
`fmt` one of the following (anything else is a catalog error, checked in tests):
- `int`: thousands separator `,`
- `pct`: whole percent, or one decimal below 10%
- `ms`: humanized duration
- `count`: the number plus a noun from the catalog's `nouns` table, keyed by the
  parameter name, plural unless the number is 1 ("1 duplicate group", "312 duplicate groups")

Both renderers implement exactly this; it is deliberately too small to diverge.

**Code ranges.**
- `GM-W0xx`: warnings (default level).
- `GM-I0xx`: info (`--verbose`).
- `GM-E0xx`: errors (always shown, with an exit code).

Codes are never reused. A retired code stays in the catalog marked `"retired": true`.

## 4. The run summary

### 4.1 Shape (`goldenmatch.run-summary/v1`)

```jsonc
{
  "schema": "goldenmatch.run-summary/v1",
  "command": "dedupe",                // dedupe | match | …
  "status": "ok",                     // ok | error
  "records": 4000,
  "entities": 312,
  "duplicate_groups": 312,
  "matched_records": 4000,
  "match_rate": 1.0,
  "confidence": { "level": "red", "reason": "Auto-config could not find a configuration it trusts; clustering looks unstable, so results may over-merge." },
  "native": { "loaded": true, "reason": null },
  "outputs": [ { "kind": "deduplicated", "path": "out/…_deduplicated.csv", "description": "one row per entity" } ],
  "notices": [ { "code": "GM-W002", "slug": "low-confidence-config", "level": "warning", "message": "…", "fix": "…" } ],
  "next_steps": [ { "command": "goldenmatch review out/…", "why": "inspect the uncertain clusters" } ],
  "elapsed_ms": 4040,
  "version": "3.24.0"
}
```

### 4.2 Text rendering (default level, stderr for the CLI, `print(result)` / `result.summary()` in the API)

The real zero-config run on the audit file, after PR 2:

```
Deduplicated 4,000 records into 312 entities (312 duplicate groups, 100% of records matched).
Confidence: low. The clusters look unstable.
Warning GM-W002 (low-confidence-config): Auto-config could not find a configuration it trusts, so results may over- or under-merge.
  Fix: Review the uncertain clusters with `goldenmatch review`, or pass an explicit config.
Wrote:
  out/20261214_114120_deduplicated.csv (one row per entity)
  out/20261214_114120_golden.csv (golden records)
  out/20261214_114120_lineage.json (why each pair matched)
Next:
  goldenmatch review people.csv (check the uncertain clusters by hand)
```

Nothing is padded into columns: column width depends on string length, which
Python and JavaScript measure differently.

### 4.3 Conformance

Fixtures live in `packages/python/goldenmatch/tests/output_conformance/`. Each is a
summary object plus the exact expected text. Python and TypeScript tests both load
every fixture and must reproduce the text byte for byte, and must round-trip the
JSON. `elapsed_ms`, `version` and absolute paths are volatile: they are excluded from
cross-run comparisons, never from rendering.

## 5. Notices (the user channel)

- **Emitting:** `notice("GM-W002", reason=...)` in Python and `notice("GM-W002", {...})`
  in TypeScript. A code missing from the catalog, or a missing parameter, raises in
  tests and degrades to a generic notice in production.
- **Recording:** a context variable (Python) or run context (TypeScript) collects
  notices for the active run, deduplicated by code and message, and attaches
  them to `result.notices` and the summary. TypeScript passes its `RunContext`
  explicitly (`dedupe()` makes one, or takes `options.runContext`): the only
  ambient equivalent, `AsyncLocalStorage`, is `node:*` and not edge-safe, and a
  module-level "current run" would mix up concurrent async runs. A notice belongs to the innermost run:
  the auto-config controller scores samples with nested `dedupe_df` calls, and what
  a sample hit must not reach the user's result. A nested call never prints.
- **Showing:**
  - The CLI prints them once, inside its run summary on stderr. While a command
    runs it turns stderr notices off for the process, because a notice raised in
    a worker thread has no run context to collect it.
  - The API prints warning-level notices to stderr once each per process.
    `GOLDENMATCH_QUIET=1` or `goldenmatch.set_output(quiet=True)` silences them, while
    `result.notices` still holds them.
  - MCP never prints; notices travel in the tool result. Every tool that runs a
    dedupe or match (`agent_deduplicate`, `agent_match_sources`, `build_clusters`,
    and TypeScript's `dedupe`/`match`) returns the run summary as `summary`.
- **Library logs:** the `goldenmatch` logger gets a `NullHandler`, so stray
  `logger.warning` calls stop reaching stderr through Python's last-resort handler.
  Applications that configure logging still see everything. The CLI attaches a real
  handler to the library loggers only under `--verbose`.
  TypeScript's library `console.warn` calls go through `logWarn`, which is silent
  unless `setOutput({ verbose: true })`, `setOutput({ log })` (the application's own
  logger) or `GOLDENMATCH_VERBOSE=1`. Generated wasm-bindgen glue and the node
  servers (MCP, REST, A2A, `watchSync`) keep their own stderr logging: they are
  applications, not library code.
- The #3383 native-unavailable warning becomes `GM-W001`.

## 6. Errors and exit codes (Phase 4)

One format on stderr, `Error GM-E001 (input-not-found): <message>` followed by
`  Fix: <fix>`, and in JSON mode an error summary with `"status": "error"`.

Exit codes:
- 0: success. A low-confidence run is still 0: it completed, and the notice says
  why to check it.
- 1: problem with the input (file, columns, config).
- 2: usage (click's default, kept).
- 3: internal error. The bug-report prompt applies only here.

Raw OS and Rust error text never appears without a catalog message around it.

Shipped codes (catalog `errors`):

| Code | Slug | Exit |
|------|------|------|
| GM-E001 | input-not-found | 1 |
| GM-E002 | input-not-a-file | 1 |
| GM-E003 | input-unreadable | 1 |
| GM-E004 | config-not-found | 1 |
| GM-E005 | config-invalid | 1 |
| GM-E006 | column-not-found | 1 |
| GM-E007 | autoconfig-failed | 1 |
| GM-E900 | internal-error | 3 |

- **Inputs** are checked before any work runs: missing, directory and (TypeScript)
  unreadable format. Remote inputs (`s3://`, `https://`) are left to their readers.
- **Config errors** name the setting: the pydantic location and message, or the YAML
  line and column.
- **Missing columns** are an input problem, exit 1. They used to exit 3 as an internal
  error. `MissingColumnsError` is a `ValueError`, so existing handlers still catch it.
- **Internal errors:** `--verbose` adds the traceback.
- **TypeScript** raises `GM-E007` since zero-config auto-configures (#3388), and
  `GM-E006` from the same column check as Python (`MissingColumnsError`, in
  `src/core/requiredColumns.ts`).

## 7. Help (Phase 5)

- Options are grouped into panels (Input, Matching, Output, Advanced).
- Each main command's help ends with two or three examples.
- Rarely used flags are hidden from `--help` and listed by `--help-all`.
- The TypeScript CLI gets the same grouping, with group names taken from the catalog.

Shipped (catalog `help`): panel names, the `--help-all` wording and hint, and
each CLI's examples (`help.examples.<cli>.<command>`, since the two CLIs take
different flags). Which flags to hide is per CLI and lives on the options.
Python hides 11 rare or no-op `dedupe` flags and 2 `match` flags; TypeScript has
none to hide, so its `--help-all` equals `--help` and it prints no hint. Examples
are shell-style (`# what it does`, then the command), because Typer's Rich
renderer strips leading spaces. Tests run every example on both CLIs.
`--html-report` and `--dashboard` never wrote anything; their help now says so,
they are hidden, and the docs no longer list them.

## 8. Phases and PRs

| PR | Phase | Content |
|---|---|---|
| 1 | 0 | This spec + ADR 0071. Catalog v1. Python and TypeScript renderers. Conformance fixtures. Turbo input and CI filter for the cross-package file |
| 2 | 1+2 (Python) | Notice channel + `NullHandler`. Audit of the default-path warnings (demote routine ones, catalog real ones). `--quiet`/`--verbose`. End-of-run summary with paths in the CLI. `result.summary()` / `__str__` / `to_dict()`. Transcript snapshot tests (people, products, two error cases) |
| 3 | 1+2 (TypeScript) | The same for the TypeScript API and CLI, against the same fixtures |
| 4 | 3 | `--json` on both CLIs. MCP tools on both servers return the summary schema. `llms.txt` documents the schema and notice codes |
| 5 | 4 | Error catalog, exit codes, both CLIs |
| 6 | 5 | Help grouping, examples, `--help-all`, both CLIs |

Each PR keeps all surfaces passing the conformance fixtures. A surface that gains
the contract later is held to the fixtures from that PR on.

## 9. Non-goals

- Rewriting all 246 warning sites. They go quiet by default (§5). Only the ones a
  default run actually hits get triaged in PR 2, and later ones are added as found.
- A localization layer. The catalog makes one possible later; nothing here needs it.
- Changing what the pipeline decides. This is presentation only. Output files are
  byte-identical before and after.
