#!/usr/bin/env node
// shipd-tui -- <command…>
//
// Runs the contributor CLI as a child process and draws its batch board.
// The child gets SHIPD_TUI_FD=3: board events arrive on that pipe as JSON
// lines, its stdout/stderr scroll above the board, and answers to questions
// are written to its stdin. scripts/shipd.sh starts this on a terminal.

import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import type { Readable } from "node:stream";
import React from "react";
import { render } from "ink";

import { App } from "./app.js";
import { parseEvent } from "./protocol.js";
import { createStore } from "./store.js";

const EVENT_FD = 3;

function main(argv: string[]): void {
  const sep = argv.indexOf("--");
  const command = sep >= 0 ? argv.slice(sep + 1) : argv;
  if (!command.length) {
    process.stderr.write("usage: shipd-tui -- <command> [args…]\n");
    process.exit(2);
  }

  const store = createStore();
  // Its own process group, so a forced stop also kills the docker and git
  // processes it started instead of leaving them running.
  const child = spawn(command[0]!, command.slice(1), {
    stdio: ["pipe", "pipe", "pipe", "pipe"],
    env: { ...process.env, SHIPD_TUI_FD: String(EVENT_FD), PYTHONUNBUFFERED: "1" },
    detached: true,
  });

  const lines = (stream: Readable | null, onLine: (line: string) => void) => {
    if (stream) createInterface({ input: stream, crlfDelay: Infinity }).on("line", onLine);
  };
  lines(child.stdout, (line) => store.dispatch({ type: "output", stream: "stdout", line }));
  lines(child.stderr, (line) => store.dispatch({ type: "output", stream: "stderr", line }));
  lines(child.stdio[EVENT_FD] as Readable, (line) => {
    const event = parseEvent(line);
    store.dispatch(event ?? { type: "output", stream: "stderr", line });
  });

  let interrupts = 0;
  let forced = false;
  const interrupt = () => {
    interrupts += 1;
    if (interrupts === 1) {
      store.dispatch({ type: "print", message: "Stopping at each submission's next step; progress is kept. (Ctrl+C again to force; that also clears the Docker and disk storage)" });
      child.kill("SIGINT");
    } else {
      forced = true;
      store.dispatch({ type: "print", message: "Forced stop; clearing Docker and disk storage next…" });
      try {
        process.kill(-child.pid!, "SIGKILL");
      } catch {
        child.kill("SIGKILL");
      }
    }
  };
  process.on("SIGTERM", () => child.kill("SIGTERM"));
  process.on("SIGHUP", () => child.kill("SIGHUP"));

  const answer = (text: string) => {
    store.dispatch({ type: "answered" });
    child.stdin?.write(text + "\n");
  };

  const app = render(<App store={store} onAnswer={answer} onInterrupt={interrupt} />, {
    exitOnCtrlC: false,
    patchConsole: false,
  });

  child.on("error", (err) => {
    store.dispatch({ type: "output", stream: "stderr", line: `✗ Could not start ${command[0]}: ${err.message}` });
    app.unmount();
    process.exit(127);
  });
  child.on("close", (code, signal) => {
    // A crash leaves the board live: keep its last frame in the scrollback.
    store.dispatch({ type: "stop" });
    if (store.getState().question) store.dispatch({ type: "answered" });
    setImmediate(() => {
      app.unmount();
      // 137 tells scripts/shipd.sh to clear the storage the killed run left.
      process.exit(forced ? 137 : (code ?? (signal === "SIGINT" ? 130 : 1)));
    });
  });
}

main(process.argv.slice(2));
