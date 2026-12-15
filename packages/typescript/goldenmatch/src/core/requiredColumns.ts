/**
 * Column-existence check for an explicit config (ADR 0071, GM-E006).
 *
 * Mirrors Python `pipeline._get_required_columns` + `MissingColumnsError`: the
 * user columns a config's matchkeys and blocking keys name must exist in the
 * input. Pipeline-generated `__name__` columns are skipped, because the
 * pipeline creates them itself. Zero-config runs skip the check, as in Python:
 * auto-config only picks columns the input has.
 *
 * Edge-safe: no `node:` imports.
 */

import type { GoldenMatchConfig, Row } from "./types.js";
import { getMatchkeys } from "./types.js";

/** The config names columns the input does not have. Reported as GM-E006. */
export class MissingColumnsError extends Error {
  readonly missing: readonly string[];
  readonly available: readonly string[];

  constructor(missing: readonly string[], available: readonly string[]) {
    super(
      `Missing required columns: ${JSON.stringify(missing)}. ` +
        `Available columns: ${JSON.stringify(available)}`,
    );
    this.name = "MissingColumnsError";
    this.missing = [...missing];
    this.available = [...available];
  }
}

function isSynthetic(name: string): boolean {
  return name.startsWith("__") && name.endsWith("__");
}

/** Every user column the config's matchkeys and blocking keys reference, sorted. */
export function getRequiredColumns(config: GoldenMatchConfig): string[] {
  const cols = new Set<string>();
  for (const mk of getMatchkeys(config)) {
    for (const f of mk.fields) {
      if (f.columns && f.columns.length > 0) {
        for (const c of f.columns) if (!isSynthetic(c)) cols.add(c);
      } else if (f.field && f.field !== "__record__" && !isSynthetic(f.field)) {
        cols.add(f.field);
      }
    }
  }
  for (const key of config.blocking?.keys ?? []) {
    for (const name of key.fields) if (!isSynthetic(name)) cols.add(name);
  }
  return [...cols].sort();
}

/**
 * The user columns present in the rows, in first-seen order. Generated
 * `__name__` columns (the CLI adds `__source__`) are left out: Python checks a
 * file before adding them, so its list never shows them either.
 */
export function availableColumns(rows: readonly Row[]): string[] {
  const seen = new Set<string>();
  for (const row of rows) for (const k of Object.keys(row)) if (!isSynthetic(k)) seen.add(k);
  return [...seen];
}

/**
 * Throw `MissingColumnsError` if `rows` lack a column `config` needs. An empty
 * input has no columns to check, so it passes.
 */
export function validateColumns(rows: readonly Row[], config: GoldenMatchConfig): void {
  if (rows.length === 0) return;
  const available = availableColumns(rows);
  const have = new Set(available);
  const missing = getRequiredColumns(config).filter((c) => !have.has(c));
  if (missing.length > 0) throw new MissingColumnsError(missing, available);
}
