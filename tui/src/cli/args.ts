// shipd-tui [options] -- <command> [args…]

import { createRequire } from "node:module";

export const USAGE = `usage: shipd-tui [options] -- <command> [args…]

Runs <command> (the contributor CLI) and draws its batch board.

options:
  -v, --verbose   also scroll every agent tool call (or SHIPD_TUI_VERBOSE=1)
  -h, --help      show this help
  -V, --version   show the version
`;

export type Parsed =
  | { kind: "run"; command: string[]; verbose: boolean }
  | { kind: "help" }
  | { kind: "version" }
  | { kind: "error"; message: string };

const TRUTHY = new Set(["1", "true", "yes", "on"]);

/** Options come before `--`; without one, everything is the command. */
export function parseArgs(argv: string[], env: NodeJS.ProcessEnv = process.env): Parsed {
  const sep = argv.indexOf("--");
  const hasOptions = sep >= 0 || (argv[0]?.startsWith("-") ?? false);
  const options = sep >= 0 ? argv.slice(0, sep) : hasOptions ? argv : [];
  const command = sep >= 0 ? argv.slice(sep + 1) : hasOptions ? [] : argv;

  let verbose = TRUTHY.has((env.SHIPD_TUI_VERBOSE ?? "").trim().toLowerCase());
  for (const option of options) {
    if (option === "-h" || option === "--help") return { kind: "help" };
    if (option === "-V" || option === "--version") return { kind: "version" };
    if (option === "-v" || option === "--verbose") verbose = true;
    else return { kind: "error", message: `unknown option ${option}` };
  }
  if (!command.length) return { kind: "error", message: "no command to run" };
  return { kind: "run", command, verbose };
}

export function version(): string {
  const pkg = createRequire(import.meta.url)("../../package.json") as { version?: string };
  return pkg.version ?? "0.0.0";
}
