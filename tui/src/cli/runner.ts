// Runs the contributor CLI as a child process and feeds the store.
//
// The child gets SHIPD_TUI_FD=3: board events arrive on that pipe as JSON
// lines, its stdout/stderr scroll above the board, and answers to questions
// are written to its stdin.

import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import type { Readable } from "node:stream";

import { parseEvent } from "../core/protocol.js";
import type { Store } from "../core/store.js";

const EVENT_FD = 3;

export const EXIT = {
  usage: 2,
  notStarted: 127,
  interrupted: 130,
  /** Tells scripts/shipd.sh to clear the storage the killed run left. */
  forced: 137,
} as const;

export interface Run {
  /** First call: ask the child to stop at its next step. Second: kill it. */
  interrupt: () => void;
  answer: (text: string) => void;
  /** Resolves with the exit code once the child and its pipes are closed. */
  done: Promise<number>;
}

function onLines(stream: Readable | null | undefined, onLine: (line: string) => void): void {
  if (stream) createInterface({ input: stream, crlfDelay: Infinity }).on("line", onLine);
}

export function runCommand(command: string[], store: Store): Run {
  // Its own process group, so a forced stop also kills the docker and git
  // processes it started instead of leaving them running.
  const child = spawn(command[0]!, command.slice(1), {
    stdio: ["pipe", "pipe", "pipe", "pipe"],
    env: { ...process.env, SHIPD_TUI_FD: String(EVENT_FD), PYTHONUNBUFFERED: "1" },
    detached: true,
  });

  onLines(child.stdout, (line) => store.dispatch({ type: "output", stream: "stdout", line }));
  onLines(child.stderr, (line) => store.dispatch({ type: "output", stream: "stderr", line }));
  onLines(child.stdio[EVENT_FD] as Readable, (line) => {
    // A line that is not an event is still worth seeing.
    store.dispatch(parseEvent(line) ?? { type: "output", stream: "stderr", line });
  });
  // The child may exit while a question is open.
  child.stdin?.on("error", () => {});

  let interrupts = 0;
  let forced = false;
  const interrupt = () => {
    interrupts += 1;
    if (interrupts === 1) {
      store.dispatch({
        type: "print",
        message: "Stopping at each submission's next step; progress is kept. (Ctrl+C again to force; that also clears the Docker and disk storage)",
      });
      child.kill("SIGINT");
      return;
    }
    forced = true;
    store.dispatch({ type: "print", message: "Forced stop; clearing Docker and disk storage next…" });
    try {
      process.kill(-child.pid!, "SIGKILL");
    } catch {
      child.kill("SIGKILL");
    }
  };

  const forward = (signal: NodeJS.Signals) => () => child.kill(signal);
  const handlers: [NodeJS.Signals, () => void][] = [
    ["SIGINT", interrupt], // sent to us rather than typed (no raw mode)
    ["SIGTERM", forward("SIGTERM")],
    ["SIGHUP", forward("SIGHUP")],
  ];
  for (const [signal, handler] of handlers) process.on(signal, handler);

  const done = new Promise<number>((resolve) => {
    const finish = (code: number) => {
      for (const [signal, handler] of handlers) process.off(signal, handler);
      // A crash leaves the board live: keep its last frame in the scrollback.
      store.dispatch({ type: "stop" });
      if (store.getState().question) store.dispatch({ type: "answered" });
      resolve(code);
    };
    child.on("error", (err) => {
      store.dispatch({ type: "output", stream: "stderr", line: `✗ Could not start ${command[0]}: ${err.message}` });
      finish(EXIT.notStarted);
    });
    child.on("close", (code, signal) => {
      finish(forced ? EXIT.forced : (code ?? (signal === "SIGINT" ? EXIT.interrupted : 1)));
    });
  });

  return {
    interrupt,
    answer(text) {
      store.dispatch({ type: "answered" });
      child.stdin?.write(text + "\n");
    },
    done,
  };
}
