/**
 * cli-errors.ts -- failures of the TypeScript CLI's run commands as catalog
 * errors (ADR 0071): `Error GM-E### (slug): ...` plus a fix on stderr, always
 * (even under --quiet), the error summary as the stdout document under --json,
 * and the catalog's exit code (1 input, 3 internal). Mirrors Python's
 * `goldenmatch/cli/_summary.py`.
 */
import { existsSync, statSync } from "node:fs";
import { extname } from "node:path";
import { formatError, renderSummaryText, type RunSummary } from "../core/outputContract.js";
import { buildErrorSummary } from "../core/outputRun.js";
import { loadConfigFile } from "./config-file.js";
import { AutoConfigFailedError } from "../core/api.js";
import { MissingColumnsError } from "../core/requiredColumns.js";
import type { GoldenMatchConfig } from "../core/types.js";

/** What the TypeScript readers accept, for GM-E003's fix. */
export const INPUT_FORMATS = "CSV, TSV or JSON (.csv, .tsv, .json, .jsonl, .ndjson)";
const READABLE = new Set([".csv", ".tsv", ".json", ".jsonl", ".ndjson"]);

export class CliFailure extends Error {
  readonly params: Record<string, string>;
  constructor(
    readonly code: string,
    params: Record<string, unknown> = {},
  ) {
    const p = Object.fromEntries(Object.entries(params).map(([k, v]) => [k, String(v)]));
    // The catalog message, so a command without catalog handling still says
    // something useful through the CLI's generic "Error: <message>" path.
    super(formatError(code, p).message);
    this.params = p;
  }
}

function oneLine(text: string, limit = 300): string {
  const line = text.split(/\s+/).filter(Boolean).join(" ");
  return line.length <= limit ? line : `${line.slice(0, limit - 3)}...`;
}

/** Fail before any work on a missing, directory or unreadable-format input. */
export function checkInputs(paths: readonly string[]): void {
  for (const p of paths) {
    if (!existsSync(p)) throw new CliFailure("GM-E001", { path: p, cwd: process.cwd() });
    if (statSync(p).isDirectory()) throw new CliFailure("GM-E002", { path: p });
    const ext = extname(p).toLowerCase();
    if (!READABLE.has(ext)) {
      throw new CliFailure("GM-E003", {
        path: p,
        reason: `unsupported format ${ext || "(no extension)"}`,
        formats: INPUT_FORMATS,
      });
    }
  }
}

/** Load a config file, failing as GM-E004 (missing) or GM-E005 (invalid). */
export function loadConfigOrFail(path: string): GoldenMatchConfig {
  if (!existsSync(path)) throw new CliFailure("GM-E004", { path });
  try {
    return loadConfigFile(path);
  } catch (err) {
    const e = err as { linePos?: { line: number; col: number }[]; message?: string };
    const reason = e.linePos?.[0]
      ? `YAML syntax error at line ${e.linePos[0].line}, column ${e.linePos[0].col}`
      : oneLine(e.message ?? String(err));
    throw new CliFailure("GM-E005", { path, reason });
  }
}

/** The catalog error for something a command did not handle itself. */
export function classifyError(err: unknown): CliFailure {
  if (err instanceof CliFailure) return err;
  if (err instanceof AutoConfigFailedError) {
    return new CliFailure("GM-E007", { reason: oneLine(err.message) });
  }
  if (err instanceof MissingColumnsError) {
    return new CliFailure("GM-E006", {
      missing: err.missing.join(", "),
      available: err.available.join(", "),
    });
  }
  const e = err as { code?: unknown; path?: unknown; message?: unknown };
  const path = typeof e.path === "string" ? e.path : "the input";
  if (e.code === "ENOENT") return new CliFailure("GM-E001", { path, cwd: process.cwd() });
  if (e.code === "EISDIR") return new CliFailure("GM-E002", { path });
  if (typeof e.code === "string" && typeof e.path === "string") {
    return new CliFailure("GM-E003", {
      path,
      reason: oneLine(String(e.message ?? e.code)),
      formats: INPUT_FORMATS,
    });
  }
  const name = err instanceof Error ? err.name : "Error";
  const msg = err instanceof Error ? err.message : String(err);
  return new CliFailure("GM-E900", { reason: oneLine(`${name}: ${msg}`) });
}

/** Print the failure and, under --json, the error summary. Returns the exit code. */
export function reportFailure(
  command: "dedupe" | "match",
  failure: CliFailure,
  opts: { json?: boolean; startedMs: number },
): number {
  const err = formatError(failure.code, failure.params);
  const summary: RunSummary = buildErrorSummary(command, err, Date.now() - opts.startedMs);
  process.stderr.write(`${renderSummaryText(summary)}\n`);
  if (opts.json) process.stdout.write(`${JSON.stringify(summary)}\n`);
  return err.exit;
}
