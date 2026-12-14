/**
 * The TypeScript renderer reproduces the shared output-contract fixtures exactly
 * (ADR 0071). The Python renderer runs the same files in
 * packages/python/goldenmatch/tests/test_output_contract.py.
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { describe, expect, it } from "vitest";
import {
  catalog,
  formatError,
  formatNotice,
  renderSummaryText,
  renderTemplate,
  type RunSummary,
} from "../../src/core/outputContract.js";

const FIXTURES = join(
  dirname(fileURLToPath(import.meta.url)),
  "../../../../python/goldenmatch/tests/output_conformance",
);
const load = (name: string) => JSON.parse(readFileSync(join(FIXTURES, name), "utf-8"));

const templates = load("templates.json").cases as {
  name: string; template: string; params: Record<string, unknown>; expected?: string; raises?: boolean;
}[];
type CodeCase = { code: string; params: Record<string, unknown>; expected: unknown };
const notices = load("notices.json") as { notices: CodeCase[]; errors: CodeCase[] };
const summaries = load("summaries.json").cases as {
  name: string; summary: RunSummary; text: string; verbose_text?: string;
}[];

describe("output contract: templates", () => {
  it.each(templates.map((c) => [c.name, c] as const))("%s", (_name, c) => {
    if (c.raises) {
      expect(() => renderTemplate(c.template, c.params)).toThrow();
    } else {
      expect(renderTemplate(c.template, c.params)).toBe(c.expected);
    }
  });
});

describe("output contract: notices and errors", () => {
  it.each(notices.notices.map((c) => [c.code, c] as const))("notice %s", (_code, c) => {
    expect(formatNotice(c.code, c.params)).toEqual(c.expected);
  });
  it.each(notices.errors.map((c) => [c.code, c] as const))("error %s", (_code, c) => {
    expect(formatError(c.code, c.params)).toEqual(c.expected);
  });
});

describe("output contract: summaries", () => {
  it.each(summaries.map((c) => [c.name, c] as const))("%s", (_name, c) => {
    expect(renderSummaryText(c.summary)).toBe(c.text);
    if (c.verbose_text !== undefined) {
      expect(renderSummaryText(c.summary, { verbose: true })).toBe(c.verbose_text);
    }
  });
});

describe("output contract: catalog is the shared file", () => {
  it("reads the schema id from the Python package's catalog", () => {
    const onDisk = JSON.parse(
      readFileSync(
        join(dirname(fileURLToPath(import.meta.url)), "../../../../python/goldenmatch/goldenmatch/output/contract/catalog.json"),
        "utf-8",
      ),
    );
    expect(catalog).toEqual(onDisk);
  });
});
