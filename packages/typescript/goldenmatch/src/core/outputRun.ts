/**
 * The notice channel and run summary for TypeScript (ADR 0071, spec section 5).
 * Mirrors `goldenmatch/output/contract/run.py`; both build the same summary
 * object (pinned by `tests/output_conformance/build_summary.json`).
 *
 * Python collects notices through a context variable. That has no edge-safe
 * equivalent here (`AsyncLocalStorage` is `node:async_hooks`), and a module-level
 * "current run" would mix up concurrent async runs. So a run's notices go to an
 * explicit {@link RunContext} that `dedupe()` / `match()` create, or that a
 * caller (the CLI) passes in as `options.runContext`.
 *
 * A warning-level notice is also written with `console.warn` once per process,
 * unless the context has echo off (the CLI renders notices in its summary) or
 * output is quiet (`GOLDENMATCH_QUIET=1` or `setOutput({ quiet: true })`).
 */
import pkg from "../../package.json" with { type: "json" };
import type { DedupeResult, MatchResult, Row } from "./types.js";
import {
  catalog,
  formatNotice,
  renderTemplate,
  SUMMARY_SCHEMA,
  type ConfidenceLevel,
  type ContractError,
  type Notice,
  type RunSummary,
} from "./outputContract.js";

type Params = Record<string, unknown>;

const TRUTHY = new Set(["1", "true", "yes", "on"]);
let quietOverride: boolean | null = null;
let logSink: ((message: string) => void) | null = null;
const shown = new Set<string>();

function envFlag(name: string): boolean {
  const v = typeof process !== "undefined" && process.env ? process.env[name] : undefined;
  return TRUTHY.has((v ?? "").trim().toLowerCase());
}

export interface OutputOptions {
  /** Silence warning notices on stderr for this process (`null` defers to
   *  `GOLDENMATCH_QUIET`). Results carry notices either way. */
  quiet?: boolean | null;
  /** Write goldenmatch's internal diagnostics (fallbacks, skipped rules) to
   *  stderr. Off by default, like Python's `goldenmatch` logger. */
  verbose?: boolean;
  /** Send those diagnostics to your own logger instead (`null` to stop). */
  log?: ((message: string) => void) | null;
}

/** Configure what goldenmatch writes to stderr. Only the keys given change. */
export function setOutput(opts: OutputOptions): void {
  if ("quiet" in opts) quietOverride = opts.quiet ?? null;
  if ("log" in opts) logSink = opts.log ?? null;
  if (opts.verbose !== undefined) logSink = opts.verbose ? (m) => console.warn(m) : null;
}

export function outputQuiet(): boolean {
  if (quietOverride !== null) return quietOverride;
  return envFlag("GOLDENMATCH_QUIET");
}

/**
 * An internal diagnostic: the TypeScript counterpart of a Python
 * `logger.warning`. Silent unless `setOutput({ verbose: true })`,
 * `setOutput({ log })` or `GOLDENMATCH_VERBOSE=1`. What a user must see is a
 * catalog notice instead (ADR 0071).
 */
export function logWarn(...parts: unknown[]): void {
  const sink = logSink ?? (envFlag("GOLDENMATCH_VERBOSE") ? (m: string) => console.warn(m) : null);
  if (!sink) return;
  sink(parts.map((x) => (typeof x === "string" ? x : x instanceof Error ? x.message : String(x))).join(" "));
}

/** @internal test isolation */
export function _resetShownForTests(): void {
  shown.clear();
}

export function renderNoticeText(n: Notice): string {
  const t = catalog.summary;
  const lines = [renderTemplate(t.notice_line[n.level], n as unknown as Params)];
  if (n.fix) lines.push(renderTemplate(t.fix_line, n as unknown as Params));
  return lines.join("\n");
}

/** What one run collected for its summary. */
export class RunContext {
  readonly notices: Notice[] = [];
  confidence: { level: ConfidenceLevel; reason: string } | null = null;
  private readonly started = Date.now();

  constructor(readonly echo: boolean = true) {}

  /** Raise a catalog notice on this run. Returns the rendered notice. */
  notice(code: string, params: Params = {}): Notice {
    const n = formatNotice(code, params);
    this.add(n);
    if (n.level === "warning" && this.echo && !outputQuiet()) {
      const key = `${n.code}\u0000${n.message}`;
      if (!shown.has(key)) {
        shown.add(key);
        console.warn(renderNoticeText(n));
      }
    }
    return n;
  }

  add(n: Notice): void {
    if (!this.notices.some((x) => x.code === n.code && x.message === n.message)) {
      this.notices.push(n);
    }
  }

  elapsedMs(): number {
    return Date.now() - this.started;
  }
}

export interface SummaryOutput {
  kind: string;
  path: string;
  description: string;
}

/** `[kind, path]` pairs -> summary `outputs` entries, described by the catalog. */
export function describeOutputs(paths: readonly (readonly [string, string])[]): SummaryOutput[] {
  const desc = (catalog as unknown as { outputs: Record<string, string> }).outputs;
  return paths.map(([kind, path]) => ({ kind, path, description: desc[kind] ?? kind }));
}

export interface BuildSummaryArgs {
  records: number;
  entities?: number;
  duplicate_groups?: number;
  matched_records: number;
  unmatched_records?: number;
  confidence?: { level: ConfidenceLevel; reason: string } | null;
  notices?: readonly Notice[];
  outputs?: readonly SummaryOutput[];
  input_files?: readonly string[];
  steps?: readonly string[];
  elapsed_ms?: number | null;
  cli?: string;
}

const SAFE = /^[\p{L}\p{N}\-_./:@%+=,]+$/u;

/** POSIX shell quoting, matching Python's shlex.quote for the cases that need it. */
function shellQuote(s: string): string {
  if (s && SAFE.test(s)) return s;
  return `'${s.replace(/'/g, `'"'"'`)}'`;
}

/**
 * The `goldenmatch.run-summary/v1` object for a finished run. Field order and
 * values match Python's `build_summary`; TypeScript has no native kernel, so it
 * carries no `native` field.
 */
export function buildSummary(command: "dedupe" | "match", a: BuildSummaryArgs): RunSummary {
  const confidence = a.confidence ?? null;
  const nextSteps: { command: string; why: string }[] = [];
  if (a.input_files && a.input_files.length) {
    const keys = [...(a.steps ?? [])];
    if (confidence && confidence.level !== "green" && !keys.includes("review")) keys.unshift("review");
    const table = (catalog as unknown as {
      next_steps: Record<string, { command: string; why: string }>;
    }).next_steps;
    const files = a.input_files.map(shellQuote).join(" ");
    for (const key of keys) {
      const tmpl = table[key];
      if (!tmpl) throw new Error(`unknown next step ${key}`);
      nextSteps.push({
        command: renderTemplate(tmpl.command, { cli: a.cli ?? "goldenmatch", files }),
        why: tmpl.why,
      });
    }
  }

  const s: Record<string, unknown> = {
    schema: SUMMARY_SCHEMA,
    command,
    status: "ok",
    records: a.records,
  };
  if (command === "dedupe") {
    s.entities = a.entities ?? a.records;
    s.duplicate_groups = a.duplicate_groups ?? 0;
  }
  s.matched_records = a.matched_records;
  if (a.unmatched_records !== undefined) s.unmatched_records = a.unmatched_records;
  s.match_rate = a.records ? a.matched_records / a.records : 0;
  s.confidence = confidence;
  s.outputs = [...(a.outputs ?? [])];
  s.notices = [...(a.notices ?? [])];
  s.next_steps = nextSteps;
  s.elapsed_ms = a.elapsed_ms ?? null;
  s.version = pkg.version;
  return s as unknown as RunSummary;
}

export interface SummaryOptions {
  /** Files the run wrote, as `[kind, path]` (the CLI knows; the API writes none). */
  outputs?: readonly (readonly [string, string])[];
  /** Input files, so next steps can name them (CLI only). */
  inputFiles?: readonly string[];
  /** Extra catalog `next_steps` keys to offer, e.g. `"suggest"`. */
  steps?: readonly string[];
  /** Command name the next steps start with. Default `goldenmatch-js`. */
  cli?: string;
}

/** The run summary of a `dedupe()` result. Render it with `renderSummaryText`. */
export function dedupeSummary(result: DedupeResult, opts: SummaryOptions = {}): RunSummary {
  let groups = 0;
  for (const c of result.clusters.values()) if (c.size >= 2) groups += 1;
  const records = result.stats.totalRecords;
  const matched = result.stats.matchedRecords;
  return buildSummary("dedupe", {
    records,
    // An unmatched record is one entity; so is each duplicate group.
    entities: records - matched + groups,
    duplicate_groups: groups,
    matched_records: matched,
    notices: result.notices ?? [],
    confidence: result.confidence ?? null,
    outputs: describeOutputs(opts.outputs ?? []),
    ...(opts.inputFiles ? { input_files: opts.inputFiles } : {}),
    ...(opts.steps ? { steps: opts.steps } : {}),
    elapsed_ms: result.elapsedMs ?? null,
    cli: opts.cli ?? "goldenmatch-js",
  });
}

function distinctTargets(rows: readonly Row[]): number {
  if (rows.length === 0 || !("__row_id__" in rows[0]!)) return rows.length;
  return new Set(rows.map((r) => r.__row_id__)).size;
}

/** The run summary of a `match()` result. `matched` can hold several rows per
 *  target record, so target records are counted by `__row_id__`. */
export function matchSummary(result: MatchResult, opts: SummaryOptions = {}): RunSummary {
  const matched = distinctTargets(result.matched);
  const unmatched = result.unmatched.length;
  return buildSummary("match", {
    records: matched + unmatched,
    matched_records: matched,
    unmatched_records: unmatched,
    notices: result.notices ?? [],
    confidence: result.confidence ?? null,
    outputs: describeOutputs(opts.outputs ?? []),
    ...(opts.inputFiles ? { input_files: opts.inputFiles } : {}),
    ...(opts.steps ? { steps: opts.steps } : {}),
    elapsed_ms: result.elapsedMs ?? null,
    cli: opts.cli ?? "goldenmatch-js",
  });
}

/** The run summary of a failed run: `status: "error"` and the rendered catalog
 *  error (`formatError`). Same shape as Python's `build_error_summary`. */
export function buildErrorSummary(
  command: "dedupe" | "match",
  error: ContractError,
  elapsedMs: number | null = null,
): RunSummary {
  return {
    schema: SUMMARY_SCHEMA,
    command,
    status: "error",
    error,
    elapsed_ms: elapsedMs,
    version: pkg.version,
  } as unknown as RunSummary;
}
