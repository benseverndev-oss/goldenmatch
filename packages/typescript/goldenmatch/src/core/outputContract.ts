/**
 * The output contract: one catalog for what every surface shows (ADR 0071).
 *
 * `catalog.json` lives in the Python package
 * (`packages/python/goldenmatch/goldenmatch/output/contract/catalog.json`) and is
 * the only place user-facing wording lives. This file imports it directly; tsup
 * inlines the JSON into the bundle, so it stays edge-safe and there is no copy
 * to drift. This is the TypeScript renderer and carries no wording of its own.
 *
 * Both renderers must reproduce
 * `packages/python/goldenmatch/tests/output_conformance/*.json` exactly. The
 * template language is kept small so Python and JavaScript cannot format
 * anything differently: rounding is explicit half-up (Python's round() is
 * banker's), and nothing pads by string length (code points vs UTF-16 units).
 */
import catalogJson from "../../../../python/goldenmatch/goldenmatch/output/contract/catalog.json";

export type NoticeLevel = "warning" | "info";
export type ConfidenceLevel = "green" | "amber" | "red";

export interface Notice {
  code: string;
  slug: string;
  level: NoticeLevel;
  message: string;
  fix: string | null;
}

export interface ContractError {
  code: string;
  slug: string;
  exit: number;
  message: string;
  fix: string | null;
}

export interface RunSummary {
  schema: string;
  command: "dedupe" | "match";
  status: "ok" | "error";
  records?: number;
  entities?: number;
  duplicate_groups?: number;
  matched_records?: number;
  unmatched_records?: number;
  match_rate?: number;
  confidence?: { level: ConfidenceLevel; reason: string } | null;
  native?: { loaded: boolean; reason: string | null };
  outputs?: { kind: string; path: string; description: string }[];
  notices?: Notice[];
  next_steps?: { command: string; why: string }[];
  error?: ContractError;
  elapsed_ms?: number;
  version?: string;
}

interface CatalogEntry {
  slug: string;
  level?: NoticeLevel;
  exit?: string;
  message: string;
  fix?: string | null;
}

interface Catalog {
  version: number;
  nouns: Record<string, string[]>; // [singular, plural]
  summary: {
    schema: string;
    headline: Record<string, string>;
    error_headline: string;
    confidence: Record<ConfidenceLevel, string>;
    notice_line: Record<NoticeLevel, string>;
    fix_line: string;
    outputs_heading: string;
    output_line: string;
    next_heading: string;
    next_line: string;
  };
  notices: Record<string, CatalogEntry>;
  errors: Record<string, CatalogEntry>;
  exit_codes: Record<string, number>;
  help: CatalogHelp;
}

/** CLI help wording: panel names, `--help-all`, each command's examples. */
export interface CatalogHelp {
  panels: Record<"input" | "matching" | "output" | "advanced", string>;
  examples_heading: string;
  help_all: string;
  help_all_hint: string;
  examples: Record<string, Record<string, { args: string; why: string }[]>>;
}

export const catalog: Catalog = catalogJson as Catalog;
export const SUMMARY_SCHEMA: string = catalog.summary.schema;
export const FORMATTERS = ["int", "pct", "ms", "count"] as const;

type Params = Record<string, unknown>;

const PLACEHOLDER = /\{([a-z_][a-z0-9_]*)(?:\|([a-z]+))?\}/g;

const halfUp = (x: number): number => Math.floor(x + 0.5);

function isInt(v: unknown): v is number {
  return typeof v === "number" && Number.isInteger(v);
}

function fmtInt(v: unknown): string {
  if (!isInt(v)) throw new TypeError(`|int expects an int, got ${typeof v}`);
  // en-US grouping is ",", matching Python's f"{v:,}"
  const neg = v < 0;
  const digits = String(Math.abs(v));
  const grouped = digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return neg ? `-${grouped}` : grouped;
}

function fmtPct(v: unknown): string {
  if (typeof v !== "number") throw new TypeError(`|pct expects a number, got ${typeof v}`);
  const p = v * 100;
  if (p > 0 && p < 10) {
    const tenths = halfUp(p * 10);
    const whole = Math.floor(tenths / 10);
    const frac = tenths % 10;
    return frac === 0 ? `${whole}%` : `${whole}.${frac}%`;
  }
  return `${halfUp(p)}%`;
}

function fmtMs(v: unknown): string {
  if (!isInt(v)) throw new TypeError(`|ms expects an int, got ${typeof v}`);
  if (v < 1000) return `${v} ms`;
  const tenths = halfUp(v / 100);
  // decide on the ROUNDED value: 59,999 ms is "1 min 0 s", not "60.0 s"
  if (tenths < 600) return `${Math.floor(tenths / 10)}.${tenths % 10} s`;
  const secs = halfUp(v / 1000);
  return `${Math.floor(secs / 60)} min ${secs % 60} s`;
}

/** "1 duplicate group", "312 duplicate groups": the noun comes from the
 *  catalog's `nouns` table, keyed by the parameter's name. Plural unless 1. */
function fmtCount(v: unknown, name: string): string {
  const forms = catalog.nouns[name];
  if (!forms) throw new Error(`|count needs nouns['${name}'] in the catalog`);
  return `${fmtInt(v)} ${v === 1 ? forms[0]! : forms[1]!}`;
}

const FORMAT: Record<string, (v: unknown) => string> = { int: fmtInt, pct: fmtPct, ms: fmtMs };

/** Fill `{name}` / `{name|fmt}` placeholders. An unformatted placeholder takes a
 *  string or an integer; floats must name a formatter. Missing parameters and
 *  unknown formatters throw. */
export function renderTemplate(template: string, params: Params): string {
  return template.replace(PLACEHOLDER, (_m, name: string, fmt: string | undefined) => {
    if (!Object.prototype.hasOwnProperty.call(params, name)) {
      throw new Error(`template parameter '${name}' missing`);
    }
    const v = params[name];
    if (fmt === undefined) {
      if (typeof v === "string") return v;
      if (isInt(v)) return String(v);
      throw new TypeError(`{${name}} needs a string or int (use a formatter for ${typeof v})`);
    }
    if (fmt === "count") return fmtCount(v, name);
    const f = FORMAT[fmt];
    if (!f) throw new Error(`unknown formatter |${fmt}`);
    return f(v);
  });
}

/** A catalog notice, rendered. */
export function formatNotice(code: string, params: Params = {}): Notice {
  const entry = catalog.notices[code];
  if (!entry) throw new Error(`unknown notice code ${code}`);
  return {
    code,
    slug: entry.slug,
    level: entry.level as NoticeLevel,
    message: renderTemplate(entry.message, params),
    fix: entry.fix ? renderTemplate(entry.fix, params) : null,
  };
}

/** A catalog error, rendered, with `exit` resolved to its numeric exit code. */
export function formatError(code: string, params: Params = {}): ContractError {
  const entry = catalog.errors[code];
  if (!entry) throw new Error(`unknown error code ${code}`);
  return {
    code,
    slug: entry.slug,
    exit: catalog.exit_codes[entry.exit as string] as number,
    message: renderTemplate(entry.message, params),
    fix: entry.fix ? renderTemplate(entry.fix, params) : null,
  };
}

/** The run summary as plain text (no trailing newline). Shows warning-level
 *  notices; info-level ones only with `verbose`. */
export function renderSummaryText(summary: RunSummary, opts: { verbose?: boolean } = {}): string {
  const t = catalog.summary;
  const lines: string[] = [];

  if (summary.status === "error" && summary.error) {
    const err = summary.error as unknown as Params;
    lines.push(renderTemplate(t.error_headline, err));
    if (summary.error.fix) lines.push(renderTemplate(t.fix_line, err));
    return lines.join("\n");
  }

  const headline = t.headline[summary.command];
  if (headline === undefined) throw new Error(`no headline for command ${summary.command}`);
  lines.push(renderTemplate(headline, summary as unknown as Params));

  if (summary.confidence) {
    lines.push(renderTemplate(t.confidence[summary.confidence.level], summary.confidence));
  }

  for (const n of summary.notices ?? []) {
    if (n.level === "info" && !opts.verbose) continue;
    lines.push(renderTemplate(t.notice_line[n.level], n as unknown as Params));
    if (n.fix) lines.push(renderTemplate(t.fix_line, n as unknown as Params));
  }

  const outputs = summary.outputs ?? [];
  if (outputs.length) {
    lines.push(t.outputs_heading);
    for (const o of outputs) lines.push(renderTemplate(t.output_line, o));
  }

  const steps = summary.next_steps ?? [];
  if (steps.length) {
    lines.push(t.next_heading);
    for (const s of steps) lines.push(renderTemplate(t.next_line, s));
  }

  return lines.join("\n");
}
