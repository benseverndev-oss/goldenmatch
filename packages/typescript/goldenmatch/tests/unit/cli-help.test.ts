/**
 * Help for the run commands (ADR 0071 §7): options grouped into the catalog's
 * panels, examples after the options, `--help-all`. The examples are run, so
 * one that stops working fails here.
 */
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { Command } from "commander";
import { afterEach, describe, expect, it, vi } from "vitest";
import { program } from "../../src/cli.js";
import { catalog } from "../../src/core/outputContract.js";
import { examplesText } from "../../src/node/cli-help.js";

const PANELS = new Set(Object.values(catalog.help.panels).map((p) => `${p}:`));

function sub(name: string): Command {
  const cmd = program.commands.find((c) => c.name() === name);
  if (!cmd) throw new Error(`no ${name} command`);
  return cmd;
}

class Exit extends Error {
  constructor(readonly code: number) {
    super(`exit ${code}`);
  }
}

async function run(args: string[]): Promise<{ stdout: string; stderr: string; code: number }> {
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
  vi.spyOn(console, "warn").mockImplementation(() => {});
  vi.spyOn(process, "exit").mockImplementation((code?: string | number | null) => {
    throw new Exit(Number(code ?? 0));
  });
  const prev = process.exitCode;
  process.exitCode = undefined;
  let code = 0;
  try {
    await program.parseAsync(["node", "goldenmatch-js", ...args]);
    code = Number(process.exitCode ?? 0);
  } catch (err) {
    if (!(err instanceof Exit)) throw err;
    code = err.code;
  } finally {
    vi.restoreAllMocks();
    process.exitCode = prev;
  }
  return { stdout, stderr, code };
}

afterEach(() => vi.restoreAllMocks());

describe.each(["dedupe", "match"])("goldenmatch-js %s help", (name) => {
  it("files every option under a catalog panel", () => {
    const loose = sub(name)
      .options.filter((o) => o.long !== "--help-all")
      .filter((o) => !PANELS.has(o.helpGroupHeading ?? ""))
      .map((o) => o.long);
    expect(loose).toEqual([]);
  });

  it("ends with the catalog's examples", () => {
    const text = examplesText(name, false);
    for (const ex of catalog.help.examples["goldenmatch-js"]![name]!) {
      expect(text).toContain(`# ${ex.why}`);
      expect(text).toContain(`goldenmatch-js ${ex.args}`);
    }
    expect(text).not.toContain(catalog.help.help_all_hint); // nothing is hidden on this CLI
  });

  it("--help-all prints the help and exits 0", async () => {
    const r = await run([name, "--help-all"]);
    expect(r.code).toBe(0);
    expect(r.stdout).toContain(`${catalog.help.panels.input}:`);
    expect(r.stdout).toContain(`${catalog.help.examples_heading}:`);
  });
});

describe("goldenmatch-js help examples run", () => {
  // `name` is there for `-f name:0.85`: an example that names a column the
  // file lacks now fails as GM-E006, as it always did in Python.
  const PEOPLE = [
    "name,first_name,last_name,email",
    "Ann Smith,Ann,Smith,ann@example.com",
    "Anne Smith,Anne,Smith,ann@example.com",
    "Bob Jones,Bob,Jones,bob@example.com",
    "Cara Diaz,Cara,Diaz,cara@example.com",
  ].join("\n");
  const cases = (["dedupe", "match"] as const).flatMap((c) =>
    catalog.help.examples["goldenmatch-js"]![c]!.map((ex) => ex.args),
  );
  it.each(cases)("%s", async (args) => {
    const dir = mkdtempSync(join(tmpdir(), "gm-help-"));
    for (const f of ["customers.csv", "leads.csv", "crm.csv"]) writeFileSync(join(dir, f), `${PEOPLE}\n`);
    writeFileSync(
      join(dir, "gm.yaml"),
      "matchkeys:\n  - name: email\n    type: exact\n    fields:\n      - field: email\n",
    );
    const cwd = process.cwd();
    process.chdir(dir);
    try {
      const r = await run(args.split(" "));
      expect(r.code, r.stderr).toBe(0);
    } finally {
      process.chdir(cwd);
    }
  });
});
