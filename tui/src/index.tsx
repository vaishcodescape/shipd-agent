#!/usr/bin/env node
// shipd-tui -- <command…>: the contributor CLI's terminal UI.
// scripts/shipd.sh starts this on a terminal.
//
//   cli/   arguments, and the child process that feeds the store
//   core/  the event protocol and the screen state (a pure reducer)
//   view/  state → styled lines (pure: the board, the log, colours)
//   ui/    Ink components that draw those lines and take answers

import React from "react";
import { render } from "ink";

import { USAGE, parseArgs, version } from "./cli/args.js";
import { EXIT, runCommand } from "./cli/runner.js";
import { initialState } from "./core/state.js";
import { createStore } from "./core/store.js";
import { App } from "./ui/App.js";

async function main(argv: string[]): Promise<number> {
  const args = parseArgs(argv);
  switch (args.kind) {
    case "help":
      process.stdout.write(USAGE);
      return 0;
    case "version":
      process.stdout.write(version() + "\n");
      return 0;
    case "error":
      process.stderr.write(`shipd-tui: ${args.message}\n\n${USAGE}`);
      return EXIT.usage;
  }

  const store = createStore({ ...initialState, verbose: args.verbose });
  const run = runCommand(args.command, store);
  const app = render(<App store={store} onAnswer={run.answer} onInterrupt={run.interrupt} />, {
    exitOnCtrlC: false,
    patchConsole: false,
  });
  const code = await run.done;
  // Let the last frame (the final board, the summary) reach the terminal.
  await new Promise((resolve) => setImmediate(resolve));
  app.unmount();
  return code;
}

main(process.argv.slice(2)).then((code) => process.exit(code));
