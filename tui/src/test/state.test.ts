import { strict as assert } from "node:assert";
import { test } from "node:test";

import { initialState, isTrace, reduce, toneOf } from "../core/state.js";
import { createStore } from "../core/store.js";
import { STEPS, run } from "./helpers.js";

const lines = (s: ReturnType<typeof run>) => s.log.flatMap((i) => (i.kind === "line" ? [i] : []));

test("a log message sets the row detail and scrolls under the row's label", () => {
  const s = run([
    { type: "board", title: "Today's batch", steps: STEPS },
    { type: "add", key: "c0", label: "acme/db", step: "idea" },
    { type: "add", key: "c1", label: "tikv/tikv", step: "idea" },
    { type: "log", key: "c1", message: "\nScouting the repo…\nsecond line\n" },
  ]);
  assert.equal(s.board?.rows[1]?.detail, "Scouting the repo…");
  const logged = lines(s);
  assert.deepEqual(logged.map((l) => l.text), ["Scouting the repo…", "second line"]); // blank edges dropped
  assert.deepEqual(logged[0]?.source, { label: "tikv/tikv", slot: 1 });
  assert.equal(logged[0]?.continued, undefined);
  assert.equal(logged[1]?.continued, true);
  assert.equal(logged[0]?.at, 1_000);
});

test("agent tool calls update the row without flooding the scrollback", () => {
  const events = [
    { type: "add", key: "c1", label: "a/b", step: "idea" },
    { type: "log", key: "c1", message: "Implementing the solution…" },
    { type: "log", key: "c1", message: "[solution] → read_repo src/a.ts" },
    { type: "log", key: "c1", message: "[solution] ← read_repo · 0s · export const a = 1" },
  ] as const;
  const quiet = run([...events]);
  assert.equal(quiet.board?.rows[0]?.detail, "← read_repo · 0s · export const a = 1"); // the row names the step
  assert.deepEqual(lines(quiet).map((l) => l.text), ["Implementing the solution…"]);

  const verbose = run([...events], 1_000, { ...initialState, verbose: true });
  assert.equal(lines(verbose).length, 3);
  assert.deepEqual(lines(verbose).map((l) => l.tone), ["plain", "dim", "dim"]);
});

test("isTrace matches tool calls only", () => {
  assert.ok(isTrace("[tests] → run_in_container bash test.sh"));
  assert.ok(isTrace("[fix] ← edit_repo · 1s · ok"));
  assert.ok(!isTrace("[solution] agent started (≤40 model calls)"));
  assert.ok(!isTrace("Self-check round 1"));
});

test("a log line for an unknown row is still shown, under its key", () => {
  const s = run([{ type: "log", key: "ghost", message: "hello" }]);
  assert.deepEqual(lines(s)[0]?.source, { label: "ghost", slot: 0 });
});

test("step clears the detail; finish marks the row and keeps the message", () => {
  const s = run([
    { type: "add", key: "c1", label: "a/b", step: "idea" },
    { type: "log", key: "c1", message: "working" },
    { type: "step", key: "c1", step: "env" },
    { type: "finish", key: "c1", ok: false, message: "content not ready: build failed\ndetails" },
  ]);
  const row = s.board?.rows[0];
  assert.equal(row?.step, "env");
  assert.equal(row?.state, "failed");
  assert.equal(row?.detail, "content not ready: build failed");
});

test("a finish with no message keeps the last detail", () => {
  const s = run([
    { type: "add", key: "c1", label: "a/b", step: "idea" },
    { type: "log", key: "c1", message: "Submitted." },
    { type: "finish", key: "c1", ok: true, message: "" },
  ]);
  assert.equal(s.board?.rows[0]?.state, "done");
  assert.equal(s.board?.rows[0]?.detail, "Submitted.");
});

test("a step change restarts the step timer, not the row timer", () => {
  let s = reduce(initialState, { type: "add", key: "c1", label: "a/b", step: "idea" }, 0);
  s = reduce(s, { type: "step", key: "c1", step: "env" }, 120_000);
  s = reduce(s, { type: "step", key: "c1", step: "env" }, 200_000); // repeated: keeps the timer
  assert.equal(s.board?.rows[0]?.started, 0);
  assert.equal(s.board?.rows[0]?.stepStarted, 120_000);
});

test("adding a row again (a replacement repo in the same slot) restarts it as running", () => {
  let s = reduce(initialState, { type: "add", key: "c1", label: "a/b", step: "idea" }, 0);
  s = reduce(s, { type: "finish", key: "c1", ok: false, message: "no idea" }, 50);
  s = reduce(s, { type: "add", key: "c1", label: "a/b", step: "idea" }, 60);
  assert.equal(s.board?.rows.length, 1);
  assert.equal(s.board?.rows[0]?.state, "running");
  assert.equal(s.board?.rows[0]?.finished, undefined);
});

test("stats update tokens and the shared budget; unknown rows are ignored", () => {
  const s = run([
    { type: "add", key: "c1", label: "a/b", step: "idea" },
    { type: "stats", tokens: { c1: 4.5, nope: 9 }, spent: 4.5, total: 338 },
    { type: "stats", tokens: {} },
  ]);
  assert.equal(s.board?.rows[0]?.tokens, 4.5);
  assert.equal(s.board?.spent, 4.5);
  assert.equal(s.board?.total, 338);
  assert.equal(run([{ type: "stats", tokens: { c1: 1 } }]).board, null);
});

test("stop moves the final board into the scrollback", () => {
  const s = run([
    { type: "board", title: "Today's batch", steps: STEPS },
    { type: "add", key: "c1", label: "a/b", step: "idea" },
    { type: "stop" },
    { type: "stop" }, // the child closing after its own stop
    { type: "output", stream: "stdout", line: "✓ done" },
  ]);
  assert.equal(s.board, null);
  assert.deepEqual(s.log.map((i) => i.kind), ["board", "line"]);
  assert.deepEqual(s.log[1], { id: 2, kind: "line", text: "✓ done", tone: "ok", at: 1_000 });
});

test("ask shows a question until it is answered", () => {
  const asked = run([{ type: "ask", id: 1, prompt: "? How many? (a number)" }]);
  assert.deepEqual(asked.question, { id: 1, prompt: "? How many? (a number)" });
  assert.equal(reduce(asked, { type: "answered" }).question, null);
});

test("tones follow the marks the Python CLI prints", () => {
  assert.equal(toneOf("  ✓ Pick idea (2m00s)"), "ok");
  assert.equal(toneOf("✗ Could not start"), "error");
  assert.equal(toneOf("■ stopped"), "error");
  assert.equal(toneOf("− Task prompt (skipped)"), "dim");
  assert.equal(toneOf("WARNING: low disk"), "warn");
  assert.equal(toneOf("! Skipping a/b"), "warn");
  assert.equal(toneOf("plain"), "plain");
  assert.equal(toneOf("Traceback (most recent call last):", "stderr"), "dim");
});

test("the store notifies subscribers until they unsubscribe", () => {
  const store = createStore();
  let calls = 0;
  const off = store.subscribe(() => calls++);
  store.dispatch({ type: "print", message: "one\ntwo" });
  off();
  store.dispatch({ type: "print", message: "three" });
  assert.equal(calls, 1);
  assert.equal(store.getState().log.length, 3);
});
