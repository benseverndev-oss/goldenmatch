/**
 * cli-help.ts -- help for the run commands, from the output catalog (ADR 0071
 * §7): options grouped into the catalog's panels, examples after the options,
 * and `--help-all` for options hidden from `--help`. Mirrors Python's
 * `goldenmatch/cli/_help.py`; panel names and examples are the catalog's.
 */
import type { Command } from "commander";
import { catalog } from "../core/outputContract.js";

type Panel = keyof typeof catalog.help.panels;

const CLI = "goldenmatch-js";

/** The command's examples, shell-style: a `#` line saying what it does, then the command. */
export function examplesText(command: string, hasHidden: boolean): string {
  const h = catalog.help;
  const lines = [`${h.examples_heading}:`];
  for (const ex of h.examples[CLI]?.[command] ?? []) {
    lines.push("", `  # ${ex.why}`, `  ${CLI} ${ex.args}`);
  }
  if (hasHidden) lines.push("", h.help_all_hint);
  return `\n${lines.join("\n")}\n`;
}

/**
 * Group a run command's options into panels, hide the rare ones, add
 * `--help-all` and the examples. `panels` maps each option's long flag
 * (e.g. "--config") to its panel; `hidden` lists flags only `--help-all` shows.
 */
export function applyRunHelp(
  cmd: Command,
  command: string,
  panels: Record<string, Panel>,
  hidden: readonly string[] = [],
): Command {
  for (const opt of cmd.options) {
    const flag = opt.long ?? "";
    const panel = hidden.includes(flag) ? "advanced" : panels[flag];
    if (panel === undefined) {
      throw new Error(`cli-help: ${command} option ${flag} has no panel`);
    }
    opt.helpGroup(`${catalog.help.panels[panel]}:`);
    if (hidden.includes(flag)) opt.hideHelp();
  }
  cmd.option("--help-all", catalog.help.help_all);
  cmd.on("option:help-all", () => {
    for (const opt of cmd.options) opt.hidden = false;
    cmd.help();
  });
  cmd.addHelpText("after", examplesText(command, hidden.length > 0));
  return cmd;
}
