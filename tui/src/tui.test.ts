import { strict as assert } from "node:assert";
import { test } from "node:test";

import { renderBoard } from "./board.js";
import { clip, fit, formatDuration, formatTokens } from "./format.js";
import { parseEvent } from "./protocol.js";
import { initialState, reduce, type Action, type State } from "./state.js";

const STEPS: [string, string][] = [
  ["idea", "Pick idea"],
  ["env", "Docker env"],
  ["submit", "Submit"],
];

const run = (actions: Action[], now = 1_000): State => actions.reduce((s, a) => reduce(s, a, now), initialState);
const text = (line: { text: string }[]) => line.map((s) => s.text).join("");

test("parseEvent accepts the Python events and rejects junk", () => {
  assert.deepEqual(parseEvent('{"type":"step","key":"c1","step":"env"}'), { type: "step", key: "c1", step: "env" });
  assert.deepEqual(parseEvent('{"type":"stats","tokens":{"c1":16,"c2":"x"},"spent":16,"total":389}'), {
    type: "stats",
    tokens: { c1: 16 },
    spent: 16,
    total: 389,
  });
  assert.equal(parseEvent("not json"), null);
  assert.equal(parseEvent('{"type":"step","key":1}'), null);
  assert.equal(parseEvent('{"type":"mystery"}'), null);
});

test("log lines set the row detail and scroll with the row label", () => {
  const s = run([
    { type: "board", title: "Today's batch", steps: STEPS },
    { type: "add", key: "c1", label: "tikv/tikv", step: "idea" },
    { type: "log", key: "c1", message: "\nScouting the repo…\nsecond line" },
  ]);
  assert.equal(s.board?.rows[0]?.detail, "Scouting the repo…");
  const labelled = s.log.filter((i) => i.kind === "line" && i.label === "tikv/tikv");
  assert.equal(labelled.length, 3);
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

test("a step change restarts the step timer, not the row timer", () => {
  let s = reduce(initialState, { type: "board", title: "Today's batch", steps: STEPS }, 0);
  s = reduce(s, { type: "add", key: "c1", label: "gleam-lang/gleam", step: "idea" }, 0);
  s = reduce(s, { type: "log", key: "c1", message: "✓ Pick idea (2m00s)\n− Task prompt (skipped)" }, 120_000);
  s = reduce(s, { type: "step", key: "c1", step: "env" }, 120_000);
  s = reduce(s, { type: "step", key: "c1", step: "env" }, 200_000); // repeated: keeps the timer
  const row = text(renderBoard(s.board!, 140, 0, 312_000)[1]!);
  assert.match(row, /2\/3 Docker env\s+3m12s {2}of {2}5m12s/);
  const tones = s.log.filter((i) => i.kind === "line").map((i) => (i.kind === "line" ? i.tone : ""));
  assert.deepEqual(tones, ["ok", "dim"]);
});

test("stop moves the final board into the scrollback", () => {
  const s = run([
    { type: "board", title: "Today's batch", steps: STEPS },
    { type: "add", key: "c1", label: "a/b", step: "idea" },
    { type: "stop" },
    { type: "output", stream: "stdout", line: "✓ done" },
  ]);
  assert.equal(s.board, null);
  assert.equal(s.log[0]?.kind, "board");
  assert.deepEqual(s.log[1], { id: 2, kind: "line", text: "✓ done", tone: "ok" });
});

test("ask shows a question until it is answered", () => {
  const asked = run([{ type: "ask", id: 1, prompt: "? How many? (a number)" }]);
  assert.deepEqual(asked.question, { id: 1, prompt: "? How many? (a number)" });
  assert.equal(reduce(asked, { type: "answered" }).question, null);
});

test("renderBoard fits every line in the width and shows progress", () => {
  const s = run(
    [
      { type: "board", title: "Today's batch", steps: STEPS },
      { type: "add", key: "c1", label: "gleam-lang/gleam", step: "env" },
      { type: "stats", tokens: { c1: 12.5 }, spent: 12.5, total: 583.5 },
      { type: "finish", key: "c1", ok: false, message: "content not ready: The Dockerfile does not build: " + "x".repeat(200) },
    ],
    0,
  );
  assert.match(text(renderBoard(s.board!, 120, 0, 0)[0]!), /1 submission\(s\) · 0 running · 0 done · 1 stopped · tokens 12\.5\/583\.5/);
  const lines = renderBoard(s.board!, 80, 0, 147_000);
  for (const line of lines) assert.ok(text(line).length <= 79, text(line));
  const row = text(lines[1]!);
  assert.match(row, /■  1 gleam-lang\/gleam/);
  assert.match(row, /2\/3 Docker env/);
  assert.match(row, /12\.5t/);
  assert.ok(row.endsWith("…"));
});

test("format helpers match the Python board", () => {
  assert.equal(formatDuration(147_000), "2m27s");
  assert.equal(formatDuration(3_725_000), "1h02m");
  assert.equal(formatDuration(9_000), "9s");
  assert.equal(formatTokens(583.5), "583.5");
  assert.equal(formatTokens(16), "16");
  assert.equal(clip("a  b\nc", 10), "a b c");
  assert.equal(clip("abcdef", 4), "abc…");
  assert.deepEqual(
    fit([{ text: "abc" }, { text: "defgh" }], 6).map((s) => s.text),
    ["abc", "de…"],
  );
});
