import { strict as assert } from "node:assert";
import { test } from "node:test";

import type { LogItem } from "../core/state.js";
import { renderBoard } from "../view/board.js";
import { clip, fit, formatClock, formatDuration, formatTokens, lineText } from "../view/format.js";
import { LABEL_WIDTH, renderLogLine } from "../view/log.js";
import { COLOR, STATE_COLOR, slotColor } from "../view/theme.js";
import { STEPS, run } from "./helpers.js";

const batch = () =>
  run(
    [
      { type: "board", title: "Today's batch", steps: STEPS },
      { type: "add", key: "c1", label: "gleam-lang/gleam", step: "idea" },
      { type: "add", key: "c2", label: "acme/db", step: "idea" },
      { type: "add", key: "c3", label: "foo/bar", step: "idea" },
      { type: "step", key: "c1", step: "env" },
      { type: "log", key: "c1", message: "Setting up the Docker environment…" },
      { type: "step", key: "c2", step: "submit" },
      { type: "finish", key: "c2", ok: true, message: "" },
      { type: "finish", key: "c3", ok: false, message: "No idea reached the bar" },
      { type: "stats", tokens: { c1: 12.5, c2: 169, c3: 1 }, spent: 182.5, total: 507 },
    ],
    0,
  );

test("the board has a header, a row per submission, its detail, and the key hint", () => {
  const lines = renderBoard(batch().board!, { width: 120, frame: 0, now: 192_000, live: true }).map(lineText);
  assert.match(lines[0]!, /^── Today's batch ─+ 3 submissions · 1 running · 1 done · 1 stopped · 182\.5\/507 tokens ──$/);
  assert.match(lines[1]!, /^ {6}SUBMISSION\s+PROGRESS\s+STEP\s+IN STEP\s+TOTAL\s+TOKENS$/);
  assert.match(lines[2]!, /⠋  1 gleam-lang\/gleam\s+━━─\s+2\/3 Docker env\s+3m12s\s+3m12s\s+12\.5$/);
  assert.equal(lines[3], "      └ Setting up the Docker environment…");
  assert.match(lines[4]!, /✓  2 acme\/db\s+━━━\s+Done\s+0s\s+169$/);
  assert.match(lines[5]!, /■  3 foo\/bar\s+━──\s+Stopped at Pick idea\s+0s\s+1$/);
  assert.equal(lines[6], "      └ No idea reached the bar");
  assert.match(lines[7]!, /Ctrl\+C stops/);
  assert.equal(lines.length, 8);
  // Numbers sit under their headings, right-aligned.
  for (const heading of ["IN STEP", "TOTAL", "TOKENS"]) {
    const end = lines[1]!.indexOf(heading) + heading.length;
    assert.notEqual(lines[2]![end - 1], " ", heading);
    assert.ok(lines[2]!.length === end || lines[2]![end] === " ", heading);
  }
  assert.equal(lines[0]!.length, 119); // the rule fills the width, minus the last column
});

test("a finished board has no key hint and its timers stand still", () => {
  const s = run([{ type: "finish", key: "c1", ok: true, message: "" }], 60_000, batch());
  const lines = renderBoard(s.board!, { width: 120, frame: 3, now: 9_999_000 }).map(lineText);
  assert.ok(!lines.some((l) => l.includes("Ctrl+C")));
  assert.match(lines[2]!, /✓  1 gleam-lang\/gleam.*Done\s+1m00s/);
});

test("status columns line up across rows", () => {
  const lines = renderBoard(batch().board!, { width: 140, frame: 0, now: 0 }).map(lineText);
  const at = (line: string, word: string) => line.indexOf(word);
  assert.equal(at(lines[1]!, "STEP"), at(lines[2]!, "2/3 Docker env"));
  assert.equal(at(lines[2]!, "2/3 Docker env"), at(lines[4]!, "Done"));
  assert.equal(at(lines[4]!, "Done"), at(lines[5]!, "Stopped at"));
});

test("every line fits a narrow terminal, and the cells give way to the step name", () => {
  const s = run([{ type: "finish", key: "c1", ok: false, message: "The Dockerfile does not build: " + "x".repeat(200) }], 0, batch());
  for (const width of [20, 40, 60, 71, 80]) {
    const lines = renderBoard(s.board!, { width, frame: 0, now: 0, live: true }).map(lineText);
    for (const line of lines) assert.ok(line.length <= Math.max(40, width) - 1, `${width}: ${line}`);
  }
  const narrow = renderBoard(s.board!, { width: 60, frame: 0, now: 0 }).map(lineText);
  assert.ok(!narrow[1]!.includes("PROGRESS") && !narrow[2]!.includes("━"));
  assert.match(narrow[2]!, /Stopped at Docker env\s+0s$/); // whole columns go, none is cut mid-way
  assert.ok(narrow[3]!.endsWith("…"));
});

test("an empty board and a board without steps still render", () => {
  const empty = run([{ type: "board", title: "Today's batch", steps: [] }]);
  assert.match(lineText(renderBoard(empty.board!, { width: 100, frame: 0, now: 0 })[0]!), /0 submissions · 0 running · 0 done/);
  assert.equal(renderBoard(empty.board!, { width: 100, frame: 0, now: 0 }).length, 1); // no headings over nothing
  const noSteps = run([{ type: "add", key: "c1", label: "a/b", step: "mystery" }]);
  assert.match(lineText(renderBoard(noSteps.board!, { width: 100, frame: 0, now: 1_000 })[2]!), /1\/1 mystery/);
});

test("a row and its log lines share a colour", () => {
  const s = batch();
  const row = renderBoard(s.board!, { width: 120, frame: 0, now: 0 })[2]!;
  const item = s.log.find((i) => i.kind === "line" && i.source) as Extract<LogItem, { kind: "line" }>;
  const logged = renderLogLine(item);
  assert.equal(row.find((seg) => seg.text.startsWith("gleam-lang/gleam"))?.color, slotColor(0));
  assert.equal(logged.find((seg) => seg.text.startsWith("gleam-lang/gleam"))?.color, slotColor(0));
  assert.notEqual(slotColor(0), slotColor(1));
  assert.equal(slotColor(6), slotColor(0)); // wraps around
});

test("each status keeps one colour across the header, the mark and the step", () => {
  const lines = renderBoard(batch().board!, { width: 120, frame: 0, now: 0 });
  const colorOf = (line: number, text: RegExp) => lines[line]!.find((seg) => text.test(seg.text))?.color;
  assert.equal(colorOf(0, /running/), STATE_COLOR.running);
  assert.equal(colorOf(0, /done/), STATE_COLOR.done);
  assert.equal(colorOf(0, /stopped/), STATE_COLOR.failed);
  assert.equal(colorOf(2, /⠋/), STATE_COLOR.running);
  assert.equal(colorOf(4, /✓/), STATE_COLOR.done);
  assert.equal(colorOf(4, /Done/), STATE_COLOR.done);
  assert.equal(colorOf(5, /■/), STATE_COLOR.failed);
  assert.equal(colorOf(5, /Stopped at/), STATE_COLOR.failed);
  // No submission is painted in a status colour.
  const statuses = new Set(Object.values(STATE_COLOR));
  for (let slot = 0; slot < 6; slot++) assert.ok(!statuses.has(slotColor(slot)), `slot ${slot}`);
});

test("log lines have a clock, an aligned label and a gutter", () => {
  const base = { id: 1, kind: "line", tone: "plain", at: new Date(2026, 0, 2, 9, 5, 7).getTime() } as const;
  const first = lineText(renderLogLine({ ...base, text: "Scouting…", source: { label: "tikv/tikv", slot: 0 } }));
  const more = lineText(renderLogLine({ ...base, text: "second line", source: { label: "tikv/tikv", slot: 0 }, continued: true }));
  assert.equal(first, `09:05:07  ${"tikv/tikv".padEnd(LABEL_WIDTH)} │ Scouting…`);
  assert.equal(more.indexOf("│"), first.indexOf("│"));
  assert.equal(more.trim(), "│ second line");
  const long = lineText(renderLogLine({ ...base, text: "x", source: { label: "a".repeat(40), slot: 0 } }));
  assert.equal(long.indexOf("│"), first.indexOf("│")); // a long name is cut, not pushed
  // The CLI's own output (plan, summary) is left as it was printed.
  assert.equal(lineText(renderLogLine({ ...base, text: "  submissions   2" })), "  submissions   2");
  assert.equal(renderLogLine({ ...base, tone: "error", text: "✗ no" })[0]?.color, COLOR.error);
});

test("format helpers match the Python board", () => {
  assert.equal(formatDuration(147_000), "2m27s");
  assert.equal(formatDuration(3_725_000), "1h02m");
  assert.equal(formatDuration(9_000), "9s");
  assert.equal(formatDuration(-5), "0s");
  assert.equal(formatTokens(583.5), "583.5");
  assert.equal(formatTokens(16), "16");
  assert.equal(formatTokens(0.1 + 0.2), "0.3");
  assert.match(formatClock(0), /^\d\d:\d\d:\d\d$/);
  assert.equal(clip("a  b\nc", 10), "a b c");
  assert.equal(clip("abcdef", 4), "abc…");
  assert.equal(clip("abc", 0), "");
  assert.deepEqual(
    fit([{ text: "abc" }, { text: "defgh" }, { text: "never" }], 6).map((s) => s.text),
    ["abc", "de…"],
  );
});
