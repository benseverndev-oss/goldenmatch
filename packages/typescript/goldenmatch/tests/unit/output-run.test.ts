/**
 * output-run.test.ts -- the TypeScript notice channel, run summary and CLI
 * transcript (ADR 0071 PR 3). The summary builder is pinned to the SAME
 * hand-written fixture the Python tests load, so both languages build one object.
 */
import { mkdtempSync, readFileSync, writeFileSync, existsSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { dedupe, match } from "../../src/core/api.js";
import {
  RunContext,
  _resetShownForTests,
  buildSummary,
  dedupeSummary,
  describeOutputs,
  logWarn,
  matchSummary,
  setOutput,
} from "../../src/core/outputRun.js";
import { formatError, renderSummaryText, SUMMARY_SCHEMA } from "../../src/core/outputContract.js";
import { CliFailure, classifyError } from "../../src/node/cli-errors.js";
import { makeConfig, makeMatchkeyConfig, makeMatchkeyField } from "../../src/core/types.js";
import { program } from "../../src/cli.js";
import { handleTool } from "../../src/node/mcp/server.js";

const FIXTURES = join(
  dirname(fileURLToPath(import.meta.url)),
  "../../../../python/goldenmatch/tests/output_conformance",
);

interface BuildCase {
  name: string;
  args: Record<string, unknown> & { command: "dedupe" | "match" };
  expected: Record<string, unknown>;
}

const BUILD: BuildCase[] = JSON.parse(
  readFileSync(join(FIXTURES, "build_summary.json"), "utf-8"),
).cases;

beforeEach(() => {
  _resetShownForTests();
  setOutput({ quiet: null, log: null });
});
afterEach(() => {
  vi.restoreAllMocks();
  setOutput({ quiet: null, log: null });
});

describe("buildSummary matches the shared fixture", () => {
  it.each(BUILD.map((c) => [c.name, c] as const))("%s", (_name, c) => {
    const { command, outputs, ...rest } = c.args;
    const got = buildSummary(command, {
      ...(rest as unknown as Parameters<typeof buildSummary>[1]),
      ...(outputs
        ? { outputs: describeOutputs(outputs as [string, string][]) }
        : {}),
    }) as unknown as Record<string, unknown>;
    expect(got.version).toBeTypeOf("string");
    const { version: _v, ...comparable } = got;
    expect(comparable).toEqual(c.expected);
    expect(Object.keys(comparable)).toEqual(Object.keys(c.expected));
  });
});

describe("RunContext", () => {
  it("dedupes by code and message, and echoes a warning once per process", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const a = new RunContext();
    a.notice("GM-W004", { blocks: 3 });
    a.notice("GM-W004", { blocks: 3 });
    new RunContext().notice("GM-W004", { blocks: 3 });
    expect(a.notices).toHaveLength(1);
    expect(a.notices[0]!.message).toContain("3 blocks");
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]![0])).toMatch(/^Warning GM-W004 \(oversized-blocks-skipped\): /);
  });

  it("does not echo with echo off, when quiet, or for info notices", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    new RunContext(false).notice("GM-W004", { blocks: 1 });
    setOutput({ quiet: true });
    new RunContext().notice("GM-W004", { blocks: 2 });
    setOutput({ quiet: null });
    new RunContext().notice("GM-I001", { fixes: 2, fix_types: "whitespace" });
    expect(warn).not.toHaveBeenCalled();
  });

  it("honours GOLDENMATCH_QUIET", () => {
    vi.stubEnv("GOLDENMATCH_QUIET", "1");
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    new RunContext().notice("GM-W004", { blocks: 5 });
    vi.unstubAllEnvs();
    expect(warn).not.toHaveBeenCalled();
  });

  it("refuses a code the catalog does not have", () => {
    expect(() => new RunContext(false).notice("GM-W999")).toThrow();
  });
});

describe("logWarn (library diagnostics)", () => {
  it("is silent by default", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    logWarn("cross-encoder load failed:", new Error("boom"));
    expect(warn).not.toHaveBeenCalled();
  });

  it("prints under verbose, and goes to a caller's sink", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    setOutput({ verbose: true });
    logWarn("cross-encoder load failed:", new Error("boom"));
    expect(warn).toHaveBeenCalledWith("cross-encoder load failed: boom");
    const seen: string[] = [];
    setOutput({ log: (m) => seen.push(m) });
    logWarn("a", 1);
    expect(seen).toEqual(["a 1"]);
  });
});

const PEOPLE = [
  { first_name: "John", last_name: "Smith", email: "john@x.com", zip: "10001" },
  { first_name: "Jon", last_name: "Smith", email: "john@x.com", zip: "10001" },
  { first_name: "Johnny", last_name: "Smith", email: "john@x.com", zip: "10001" },
  { first_name: "Ana", last_name: "Ruiz", email: "ana@y.com", zip: "20002" },
  { first_name: "Bo", last_name: "Lee", email: "bo@z.com", zip: "30003" },
];

describe("results carry the run's notices", () => {
  it("dedupe() attaches notices and elapsed time; the summary counts entities", async () => {
    const result = await dedupe(PEOPLE, { exact: ["email"] });
    expect(result.notices).toEqual([]);
    expect(result.elapsedMs).toBeTypeOf("number");
    const s = dedupeSummary(result) as unknown as Record<string, unknown>;
    expect(s.schema).toBe(SUMMARY_SCHEMA);
    expect([s.records, s.entities, s.duplicate_groups, s.matched_records]).toEqual([5, 3, 1, 3]);
    expect(renderSummaryText(dedupeSummary(result))).toBe(
      "Deduplicated 5 records into 3 entities (1 duplicate group, 60% of records matched).",
    );
  });

  it("an oversized block skipped during blocking is GM-W004 on the result", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const config = makeConfig({
      matchkeys: [
        makeMatchkeyConfig({
          name: "name",
          type: "weighted",
          threshold: 0.8,
          fields: [makeMatchkeyField({ field: "last_name", scorer: "jaro_winkler", weight: 1 })],
        }),
      ],
      blocking: {
        strategy: "static",
        keys: [{ fields: ["zip"], transforms: [] }],
        maxBlockSize: 2,
        skipOversized: true,
      },
    });
    const result = await dedupe(PEOPLE, { config });
    expect(result.notices!.map((n) => n.code)).toEqual(["GM-W004"]);
    expect(result.notices![0]!.message).toContain("1 block");
    expect(warn).toHaveBeenCalledTimes(1); // the API echoes warnings once
  });

  it("match() counts target records, not matched rows", async () => {
    const result = await match(PEOPLE.slice(0, 3), [PEOPLE[0]!, PEOPLE[4]!], { exact: ["email"] });
    const s = matchSummary(result) as unknown as Record<string, unknown>;
    expect(s.records).toBe(3);
    expect(Number(s.matched_records) + Number(s.unmatched_records)).toBe(3);
  });
});

// ---------------------------------------------------------------------------
// CLI transcript: the real commander program, stdout and stderr captured.
// ---------------------------------------------------------------------------

function writeCsv(path: string, rows: Record<string, string>[]): string {
  const cols = Object.keys(rows[0]!);
  writeFileSync(path, [cols.join(","), ...rows.map((r) => cols.map((c) => r[c]).join(","))].join("\n") + "\n");
  return path;
}

async function runCli(args: string[]): Promise<{ stdout: string; stderr: string }> {
  let stdout = "";
  let stderr = "";
  vi.spyOn(process.stdout, "write").mockImplementation((s: string | Uint8Array) => {
    stdout += String(s);
    return true;
  });
  vi.spyOn(process.stderr, "write").mockImplementation((s: string | Uint8Array) => {
    stderr += String(s);
    return true;
  });
  vi.spyOn(console, "warn").mockImplementation((...a: unknown[]) => {
    stderr += `${a.join(" ")}\n`;
  });
  try {
    await program.parseAsync(["node", "goldenmatch-js", ...args]);
  } finally {
    vi.restoreAllMocks();
  }
  return { stdout, stderr };
}

describe("goldenmatch-js CLI transcript", () => {
  it("dedupe prints the summary on stderr and nothing on stdout", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-out-"));
    const data = writeCsv(join(dir, "people.csv"), PEOPLE);
    const out = join(dir, "golden.csv");
    const { stdout, stderr } = await runCli(["dedupe", data, "-e", "email", "-o", out]);
    expect(stdout).toBe("");
    expect(stderr).toBe(
      "Deduplicated 5 records into 3 entities (1 duplicate group, 60% of records matched).\n" +
        "Wrote:\n" +
        `  ${out} (golden records)\n`,
    );
    expect(existsSync(out)).toBe(true);
  });

  it("dedupe --quiet prints nothing", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-out-"));
    const data = writeCsv(join(dir, "people.csv"), PEOPLE);
    const { stdout, stderr } = await runCli(["dedupe", data, "-e", "email", "--quiet"]);
    expect(stdout + stderr).toBe("");
  });

  it("a notice is printed once, inside the summary, and quiet is restored", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-out-"));
    const data = writeCsv(join(dir, "people.csv"), PEOPLE);
    const config = join(dir, "c.yaml");
    writeFileSync(
      config,
      [
        "matchkeys:",
        "  - name: name",
        "    type: weighted",
        "    threshold: 0.8",
        "    fields:",
        "      - field: last_name",
        "        scorer: jaro_winkler",
        "        weight: 1",
        "blocking:",
        "  strategy: static",
        "  max_block_size: 2",
        "  skip_oversized: true",
        "  keys:",
        "    - fields: [zip]",
        "",
      ].join("\n"),
    );
    const { stderr } = await runCli(["dedupe", data, "-c", config]);
    expect(stderr.match(/Warning GM-W004/g)).toHaveLength(1);
    expect(stderr.split("\n")[0]).toMatch(/^Deduplicated 5 records into /);
    // The CLI turned process-level echo off while it ran; it must restore it.
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    new RunContext().notice("GM-W004", { blocks: 9 });
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it("match prints a match summary", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-out-"));
    const target = writeCsv(join(dir, "target.csv"), PEOPLE.slice(0, 4));
    const ref = writeCsv(join(dir, "ref.csv"), [PEOPLE[0]!, PEOPLE[4]!]);
    const { stdout, stderr } = await runCli(["match", target, ref, "-e", "email"]);
    expect(stdout).toBe("");
    expect(stderr).toMatch(/^Matched \d of 4 records \(\d unmatched\)\.\n$/);
  });
});

// ---------------------------------------------------------------------------
// --json and MCP (ADR 0071 PR 4)
// ---------------------------------------------------------------------------

describe("goldenmatch-js --json", () => {
  it("dedupe --json writes one JSON document to stdout and nothing else", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-out-"));
    const data = writeCsv(join(dir, "people.csv"), PEOPLE);
    const out = join(dir, "golden.csv");
    const { stdout, stderr } = await runCli(["dedupe", data, "-e", "email", "-o", out, "--json", "--verbose"]);
    expect(stderr).toBe("");
    const doc = JSON.parse(stdout);
    expect(doc.schema).toBe(SUMMARY_SCHEMA);
    expect([doc.command, doc.records, doc.entities, doc.duplicate_groups]).toEqual(["dedupe", 5, 3, 1]);
    expect(doc.outputs).toEqual([{ kind: "golden", path: out, description: "golden records" }]);
    // The same object the text summary renders.
    expect(renderSummaryText(doc).split("\n")[0]).toBe(
      "Deduplicated 5 records into 3 entities (1 duplicate group, 60% of records matched).",
    );
  });

  it("match --json", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-out-"));
    const target = writeCsv(join(dir, "target.csv"), PEOPLE.slice(0, 4));
    const ref = writeCsv(join(dir, "ref.csv"), [PEOPLE[0]!, PEOPLE[4]!]);
    const { stdout, stderr } = await runCli(["match", target, ref, "-e", "email", "--json"]);
    expect(stderr).toBe("");
    const doc = JSON.parse(stdout);
    expect([doc.command, doc.records]).toEqual(["match", 4]);
  });
});

describe("MCP tool results carry the run summary", () => {
  // The MCP tools jail paths to the working directory.
  const dir = mkdtempSync(join(process.cwd(), ".tmp-output-run-"));
  afterAll(() => rmSync(dir, { recursive: true, force: true }));
  const people = writeCsv(join(dir, "people.csv"), PEOPLE);

  it.each(["dedupe", "build_clusters"])("%s", async (tool) => {
    const res = (await handleTool(tool, { path: people, exact: ["email"] })) as {
      summary: Record<string, unknown>;
    };
    expect(res.summary.schema).toBe(SUMMARY_SCHEMA);
    expect([res.summary.records, res.summary.entities, res.summary.duplicate_groups]).toEqual([5, 3, 1]);
    expect(() => JSON.stringify(res.summary)).not.toThrow();
  });

  it("agent_deduplicate and agent_match_sources", async () => {
    const ref = writeCsv(join(dir, "ref2.csv"), [PEOPLE[0]!, PEOPLE[4]!]);
    const d = (await handleTool("agent_deduplicate", { file_path: people })) as {
      summary: Record<string, unknown>;
    };
    expect([d.summary.schema, d.summary.command, d.summary.records]).toEqual([SUMMARY_SCHEMA, "dedupe", 5]);
    const m = (await handleTool("agent_match_sources", { file_path: people, file_path_b: ref })) as {
      summary: Record<string, unknown>;
    };
    expect(m.summary.command).toBe("match");
  });

  it("match", async () => {
    const ref = writeCsv(join(dir, "ref.csv"), [PEOPLE[0]!, PEOPLE[4]!]);
    const res = (await handleTool("match", { target: people, reference: ref, exact: ["email"] })) as {
      summary: Record<string, number | string>;
    };
    expect(res.summary.command).toBe("match");
    expect(Number(res.summary.matched_records) + Number(res.summary.unmatched_records)).toBe(5);
  });
});

// ---------------------------------------------------------------------------
// errors and exit codes (ADR 0071 PR 5)
// ---------------------------------------------------------------------------

async function runCliExit(args: string[]): Promise<{ stdout: string; stderr: string; exit: number }> {
  const prev = process.exitCode;
  process.exitCode = undefined;
  try {
    const out = await runCli(args);
    return { ...out, exit: Number(process.exitCode ?? 0) };
  } finally {
    process.exitCode = prev;
  }
}

describe("goldenmatch-js failures are catalog errors", () => {
  it("a missing input is GM-E001, exit 1, shown even under --quiet", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-err-"));
    const missing = join(dir, "nope.csv");
    const r = await runCliExit(["dedupe", missing, "-e", "email", "--quiet"]);
    expect(r.exit).toBe(1);
    expect(r.stdout).toBe("");
    expect(r.stderr.split("\n")[0]).toBe(`Error GM-E001 (input-not-found): Input file not found: ${missing}`);
    expect(r.stderr.split("\n")[1]).toMatch(/^ {2}Fix: Check the path\./);
  });

  it("a directory is GM-E002 and an unreadable format is GM-E003", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-err-"));
    expect((await runCliExit(["dedupe", dir])).stderr).toMatch(/^Error GM-E002 \(input-not-a-file\): /);
    const yaml = join(dir, "x.yaml");
    writeFileSync(yaml, "a: 1\n");
    const r = await runCliExit(["dedupe", yaml]);
    expect(r.exit).toBe(1);
    expect(r.stderr.split("\n")[0]).toBe(`Error GM-E003 (input-unreadable): Could not read ${yaml}: unsupported format .yaml`);
  });

  it("config missing is GM-E004; broken YAML is GM-E005 with the line", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-err-"));
    const data = writeCsv(join(dir, "people.csv"), PEOPLE);
    const missing = join(dir, "nope.yaml");
    expect((await runCliExit(["dedupe", data, "-c", missing])).stderr.split("\n")[0]).toBe(
      `Error GM-E004 (config-not-found): Config file not found: ${missing}`,
    );
    const bad = join(dir, "bad.yaml");
    writeFileSync(bad, "matchkeys: [oops\n");
    const r = await runCliExit(["match", data, data, "-c", bad]);
    expect(r.exit).toBe(1);
    expect(r.stderr).toContain(`Error GM-E005 (config-invalid): ${bad} is not a valid config: YAML syntax error at line 2`);
  });

  it("--json puts the error summary on stdout; it renders to the stderr text", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-err-"));
    const r = await runCliExit(["dedupe", join(dir, "nope.csv"), "--json"]);
    expect(r.exit).toBe(1);
    const doc = JSON.parse(r.stdout);
    expect([doc.status, doc.error.code, doc.error.exit]).toEqual(["error", "GM-E001", 1]);
    expect(renderSummaryText(doc)).toBe(r.stderr.replace(/\n$/, ""));
  });

  it("an unexpected failure is GM-E900, exit 3", () => {
    const f = classifyError(new TypeError("x is undefined"));
    expect([f.code, f.params.reason]).toEqual(["GM-E900", "TypeError: x is undefined"]);
    expect(formatError(f.code, f.params).exit).toBe(3);
    // A failure's message is the catalog message, for commands without catalog handling.
    expect(new CliFailure("GM-E004", { path: "c.yaml" }).message).toBe("Config file not found: c.yaml");
  });
});
