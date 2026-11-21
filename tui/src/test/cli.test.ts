import { strict as assert } from "node:assert";
import { test } from "node:test";

import { parseArgs, version } from "../cli/args.js";
import { EXIT, runCommand } from "../cli/runner.js";
import { createStore } from "../core/store.js";
import { splitPrompt } from "../ui/Prompt.js";

test("the command follows --, or is the whole line", () => {
  assert.deepEqual(parseArgs(["--", "python", "-m", "x", "--auto"], {}), { kind: "run", command: ["python", "-m", "x", "--auto"], verbose: false });
  assert.deepEqual(parseArgs(["python", "--help"], {}), { kind: "run", command: ["python", "--help"], verbose: false });
  assert.deepEqual(parseArgs(["-v", "--", "python"], {}), { kind: "run", command: ["python"], verbose: true });
  assert.deepEqual(parseArgs(["--", "python"], { SHIPD_TUI_VERBOSE: "1" }), { kind: "run", command: ["python"], verbose: true });
  assert.deepEqual(parseArgs(["--", "python"], { SHIPD_TUI_VERBOSE: "0" }), { kind: "run", command: ["python"], verbose: false });
});

test("help, version and mistakes", () => {
  assert.deepEqual(parseArgs(["--help"], {}), { kind: "help" });
  assert.deepEqual(parseArgs(["-h", "--", "python"], {}), { kind: "help" });
  assert.deepEqual(parseArgs(["-V"], {}), { kind: "version" });
  assert.deepEqual(parseArgs([], {}), { kind: "error", message: "no command to run" });
  assert.deepEqual(parseArgs(["--"], {}), { kind: "error", message: "no command to run" });
  assert.deepEqual(parseArgs(["--loud", "--", "python"], {}), { kind: "error", message: "unknown option --loud" });
  assert.match(version(), /^\d+\.\d+\.\d+/);
});

test("a question's hint is split from its text", () => {
  assert.deepEqual(splitPrompt("? How many? (a number)"), { text: "How many?", hint: "a number" });
  assert.deepEqual(splitPrompt("? Submit now?"), { text: "Submit now?" });
  assert.deepEqual(splitPrompt("no mark"), { text: "no mark" });
});

const node = (script: string) => [process.execPath, "-e", script];

test("a child's events, output and exit code reach the store", async () => {
  const store = createStore();
  const script = `
    const fs = require("fs");
    const send = (e) => fs.writeSync(3, JSON.stringify(e) + "\\n");
    send({ type: "board", title: "T", steps: [["idea", "Pick idea"]] });
    send({ type: "add", key: "c1", label: "a/b", step: "idea" });
    fs.writeSync(3, "not an event\\n");
    console.log("✓ plain output");
    process.exit(3);
  `;
  const code = await runCommand(node(script), store).done;
  assert.equal(code, 3);
  const state = store.getState();
  assert.equal(state.board, null); // closed: the last frame went to the scrollback
  const board = state.log.find((i) => i.kind === "board");
  assert.equal(board?.kind === "board" ? board.board.rows[0]?.label : "", "a/b");
  const texts = state.log.flatMap((i) => (i.kind === "line" ? [i.text] : []));
  assert.ok(texts.includes("✓ plain output"));
  assert.ok(texts.includes("not an event"));
});

test("an answer is written to the child's stdin and closes the question", async () => {
  const store = createStore();
  const script = `
    const fs = require("fs");
    fs.writeSync(3, JSON.stringify({ type: "ask", id: 1, prompt: "? Go?" }) + "\\n");
    require("readline").createInterface({ input: process.stdin }).once("line", (l) => { console.log("got " + l); process.exit(0); });
  `;
  const run = runCommand(node(script), store);
  await new Promise<void>((resolve) => {
    const off = store.subscribe(() => {
      if (store.getState().question) {
        off();
        resolve();
      }
    });
  });
  run.answer("yes");
  assert.equal(store.getState().question, null);
  assert.equal(await run.done, 0);
  assert.ok(store.getState().log.some((i) => i.kind === "line" && i.text === "got yes"));
});

test("a command that cannot start reports it and exits 127", async () => {
  const store = createStore();
  const code = await runCommand(["/definitely/not/a/command"], store).done;
  assert.equal(code, EXIT.notStarted);
  assert.ok(store.getState().log.some((i) => i.kind === "line" && i.text.startsWith("✗ Could not start")));
});

test("one interrupt asks the child to stop; a second kills it and exits 137", async () => {
  const graceful = createStore();
  const polite = runCommand(node(`process.on("SIGINT", () => process.exit(130)); setInterval(() => {}, 1000); console.log("up");`), graceful);
  await new Promise<void>((resolve) => graceful.subscribe(() => resolve()));
  polite.interrupt();
  assert.equal(await polite.done, EXIT.interrupted);

  const stubborn = createStore();
  const forced = runCommand(node(`process.on("SIGINT", () => {}); setInterval(() => {}, 1000); console.log("up");`), stubborn);
  await new Promise<void>((resolve) => stubborn.subscribe(() => resolve()));
  forced.interrupt();
  forced.interrupt();
  assert.equal(await forced.done, EXIT.forced);
  assert.ok(stubborn.getState().log.some((i) => i.kind === "line" && i.text.startsWith("Forced stop")));
});
