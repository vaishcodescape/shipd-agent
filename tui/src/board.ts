// The batch board as styled lines: a title rule, one row per submission with
// a cell per step, and the step legend. Pure, so it is tested without Ink.

import { SPINNER, clip, fit, formatDuration, formatTokens, type Segment } from "./format.js";
import type { Board, Row } from "./state.js";

export type Line = Segment[];

export function renderBoard(board: Board, width: number, frame: number, now: number): Line[] {
  width = Math.max(40, width) - 1; // never touch the last column (no wrapping)
  const { rows, steps } = board;
  const running = rows.filter((r) => r.state === "running").length;
  const done = rows.filter((r) => r.state === "done").length;
  const failed = rows.filter((r) => r.state === "failed").length;

  const parts = [`${rows.length} submission(s)`, `${running} running`, `${done} done`];
  if (failed) parts.push(`${failed} stopped`);
  if (board.total !== undefined) parts.push(`tokens ${formatTokens(board.spent ?? 0)}/${formatTokens(board.total)}`);
  const top = clip(`── ${board.title} · ${parts.join(" · ")}`, width - 1) + " ";
  const lines: Line[] = [[{ text: top + "─".repeat(Math.max(0, width - top.length)), color: "cyan" }]];

  const nameWidth = Math.min(28, Math.max(8, ...rows.map((r) => r.label.length)));
  rows.forEach((row, i) => lines.push(renderRow(row, i + 1, board, nameWidth, width, frame, now)));

  const legend = "   " + steps.map(([, label]) => label).join(" → ");
  if (legend.length <= width) lines.push([{ text: legend, dim: true }]);
  return lines;
}

function renderRow(row: Row, n: number, board: Board, nameWidth: number, width: number, frame: number, now: number): Line {
  const ids = board.steps.map(([id]) => id);
  const index = Math.max(0, ids.indexOf(row.step));
  const label = board.steps[index]?.[1] ?? row.step;

  let mark: Segment;
  if (row.state === "done") mark = { text: "✓", color: "green", bold: true };
  else if (row.state === "failed") mark = { text: "■", color: "red", bold: true };
  else mark = { text: SPINNER[frame % SPINNER.length]!, color: "yellow", bold: true };

  // One cell per step: done ━ (green), current ━ (yellow, red when stopped), to do ─ (dim).
  const cells: Segment[] = ids.map((_, k) => {
    if (k < index || (row.state === "done" && k === index)) return { text: "━", color: "green" };
    if (k === index) return { text: "━", color: row.state === "failed" ? "red" : "yellow", bold: true };
    return { text: "─", dim: true };
  });

  const end = row.finished ?? now;
  const stepTime = formatDuration(end - row.stepStarted);
  const elapsed = formatDuration(end - row.started);
  const total = ids.length || 1;
  return fit(
    [
      { text: " " },
      mark,
      { text: ` ${String(n).padStart(2)} ` },
      { text: clip(row.label, nameWidth).padEnd(nameWidth), bold: true },
      { text: "  " },
      ...cells,
      { text: `  ${String(index + 1).padStart(2)}/${total} ${label.padEnd(12)} ` },
      { text: stepTime.padStart(6), bold: true },
      { text: `  of ${elapsed.padStart(6)}  ${formatTokens(row.tokens)}t`.padEnd(18), dim: true },
      { text: " " + row.detail.split(/\s+/).filter(Boolean).join(" "), dim: true },
    ],
    width,
  );
}
