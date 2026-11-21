// The batch board as styled lines. Pure, so it is tested without Ink.
//
//   ── Today's batch ───────────── 3 submissions · 1 running · 1 done · 1 stopped · 45/338 tokens ──
//         SUBMISSION    PROGRESS     STEP                    IN STEP    TOTAL  TOKENS
//    ⠹  1 tikv/tikv     ━━━━━━─────  6/11 Self-check           2m10s   14m02s     4.5
//         └ Self-check round 1: local gates + Trial-QA critic…
//    ✓  2 acme/db       ━━━━━━━━━━━  Done                               1h02m     169
//    ■  3 foo/bar       ━━━────────  Stopped at Task prompt                4m       0
//         └ The Dockerfile does not build: …
//      Ctrl+C stops after each submission's current step · Ctrl+C again forces a stop

import type { Board, Row } from "../core/state.js";
import { SPINNER, clip, fit, formatDuration, formatTokens, lineText, type Line, type Segment } from "./format.js";
import { COLOR, STATE_COLOR, slotColor } from "./theme.js";

export interface BoardOptions {
  width: number;
  /** Spinner frame. */
  frame: number;
  now: number;
  /** The board is still updating: show the key hint under it. */
  live?: boolean;
}

const MIN_WIDTH = 40;
const MAX_NAME = 28;
/** Mark, row number and the spaces around them. */
const LEAD = 6;
const GAP = "  ";
const TIME_WIDTH = 7;

const HEADINGS = {
  name: "SUBMISSION",
  cells: "PROGRESS",
  status: "STEP",
  time: "IN STEP",
  total: "TOTAL",
  tokens: "TOKENS",
} as const;

/** Column widths; 0 hides the column. */
type Columns = Record<keyof typeof HEADINGS, number>;

/** Given up in this order when the terminal is too narrow for all of them. */
const OPTIONAL: (keyof Columns)[] = ["cells", "total", "tokens", "time"];

export function renderBoard(board: Board, { width, frame, now, live = false }: BoardOptions): Line[] {
  width = Math.max(MIN_WIDTH, width) - 1; // never touch the last column (no wrapping)
  const { rows } = board;
  const lines: Line[] = [header(board, width)];

  if (rows.length) {
    const columns = layout(board, width);
    lines.push(headings(columns, width));
    rows.forEach((row, i) => {
      lines.push(rowLine(row, i, board, columns, { width, frame, now }));
      if (row.detail) lines.push(detailLine(row, width));
    });
  }

  if (live && rows.some((r) => r.state === "running")) lines.push(hint(width));
  return lines;
}

function count(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}

/** A count in its status colour, or dim when there is nothing to count. */
function tally(n: number, text: string, color: string | undefined): Segment {
  return n ? { text, color } : { text, dim: true };
}

function budget(spent: number, total: number): Segment {
  const text = `${formatTokens(spent)}/${formatTokens(total)} tokens`;
  if (spent >= total) return { text, color: COLOR.error };
  return spent >= total * 0.8 ? { text, color: COLOR.warn } : { text };
}

function header(board: Board, width: number): Line {
  const by = (state: Row["state"]) => board.rows.filter((r) => r.state === state).length;
  const parts: Segment[] = [
    { text: count(board.rows.length, "submission") },
    tally(by("running"), `${by("running")} running`, STATE_COLOR.running),
    tally(by("done"), `${by("done")} done`, STATE_COLOR.done),
  ];
  if (by("failed")) parts.push({ text: `${by("failed")} stopped`, color: STATE_COLOR.failed });
  if (board.total !== undefined) parts.push(budget(board.spent ?? 0, board.total));

  const summary = parts.flatMap((part, i): Segment[] => (i ? [{ text: " · ", dim: true }, part] : [part]));
  const left = `── ${board.title} `;
  const fill = width - left.length - lineText(summary).length - 4;
  if (fill < 1) {
    // No room for the rule: the title, then as much of the summary as fits.
    return fit([{ text: clip(board.title, width), color: COLOR.accent, bold: true }, { text: "  " }, ...summary], width);
  }
  return [
    { text: left, color: COLOR.accent, bold: true },
    { text: "─".repeat(fill) + " ", color: COLOR.accent, dim: true },
    ...summary,
    { text: " ──", color: COLOR.accent, dim: true },
  ];
}

function stepOf(row: Row, board: Board): { index: number; label: string; total: number } {
  const index = Math.max(0, board.steps.findIndex(([id]) => id === row.step));
  return { index, label: board.steps[index]?.[1] ?? row.step, total: board.steps.length || 1 };
}

function status(row: Row, board: Board): Segment[] {
  const { index, label, total } = stepOf(row, board);
  if (row.state === "done") return [{ text: "Done", color: STATE_COLOR.done }];
  if (row.state === "failed") return [{ text: `Stopped at ${label}`, color: STATE_COLOR.failed }];
  return [{ text: `${index + 1}/${total} `, dim: true }, { text: label }];
}

function mark(row: Row, frame: number): Segment {
  const color = STATE_COLOR[row.state];
  if (row.state === "done") return { text: "✓", color, bold: true };
  if (row.state === "failed") return { text: "■", color, bold: true };
  return { text: SPINNER[frame % SPINNER.length]!, color, bold: true };
}

/** One cell per step: done ━, current ━ (in the row's status colour), to do ─ (dim). */
function cells(row: Row, board: Board): Segment[] {
  const { index } = stepOf(row, board);
  return board.steps.map((_, k): Segment => {
    if (k < index || row.state === "done") return { text: "━", color: STATE_COLOR.done };
    if (k === index) return { text: "━", color: STATE_COLOR[row.state], bold: true };
    return { text: "─", dim: true };
  });
}

function tokensOf(row: Row): string {
  return formatTokens(row.tokens);
}

/** Every column at the width its content needs, minus the ones that do not fit. */
function layout(board: Board, width: number): Columns {
  const widest = (heading: string, texts: string[]) => Math.max(heading.length, ...texts.map((t) => t.length));
  const columns: Columns = {
    name: Math.min(MAX_NAME, widest(HEADINGS.name, board.rows.map((r) => r.label))),
    cells: board.steps.length ? Math.max(HEADINGS.cells.length, board.steps.length) : 0,
    status: widest(HEADINGS.status, board.rows.map((r) => lineText(status(r, board)))),
    time: TIME_WIDTH,
    total: TIME_WIDTH,
    tokens: widest(HEADINGS.tokens, board.rows.map(tokensOf)),
  };
  const used = () =>
    LEAD + columns.name + [columns.cells, columns.status, columns.time, columns.total, columns.tokens]
      .reduce((sum, w) => sum + (w ? GAP.length + w : 0), 0);
  for (const key of OPTIONAL) {
    if (used() <= width) break;
    columns[key] = 0;
  }
  // Still too wide with only the name and the step left: the step is cut.
  columns.status = Math.max(HEADINGS.status.length, columns.status - Math.max(0, used() - width));
  return columns;
}

/** Pads `segments` to `width` columns: text to the left, numbers to the right. */
function cell(segments: Segment[], width: number, align: "left" | "right" = "left"): Segment[] {
  if (!width) return [];
  segments = fit(segments, width);
  const pad = { text: " ".repeat(width - lineText(segments).length) };
  return [{ text: GAP }, ...(align === "left" ? [...segments, pad] : [pad, ...segments])];
}

function headings(columns: Columns, width: number): Line {
  const label = (key: keyof Columns): Segment[] => [{ text: HEADINGS[key], dim: true }];
  // Without TOTAL, the one time column holds whichever time the row shows.
  const time: Segment[] = columns.total ? label("time") : [{ text: "TIME", dim: true }];
  return fit(
    [
      { text: " ".repeat(LEAD) },
      { text: HEADINGS.name.padEnd(columns.name), dim: true },
      ...cell(label("cells"), columns.cells),
      ...cell(label("status"), columns.status),
      ...cell(time, columns.time, "right"),
      ...cell(label("total"), columns.total, "right"),
      ...cell(label("tokens"), columns.tokens, "right"),
    ],
    width,
  );
}

interface RowOptions {
  width: number;
  frame: number;
  now: number;
}

function rowLine(row: Row, slot: number, board: Board, columns: Columns, { width, frame, now }: RowOptions): Line {
  const end = row.finished ?? now;
  const running = row.state === "running";
  const total = formatDuration(end - row.started);
  // A finished row has no step in progress: only its total is shown.
  const inStep: Segment[] = running
    ? [{ text: formatDuration(end - row.stepStarted), bold: true }]
    : columns.total ? [] : [{ text: total }];
  return fit(
    [
      { text: " " },
      mark(row, frame),
      { text: ` ${String(slot + 1).padStart(2)} `, dim: true },
      { text: clip(row.label, columns.name).padEnd(columns.name), color: slotColor(slot), bold: true },
      ...cell(cells(row, board), columns.cells),
      ...cell(status(row, board), columns.status),
      ...cell(inStep, columns.time, "right"),
      ...cell([{ text: total, dim: running }], columns.total, "right"),
      ...cell([{ text: tokensOf(row) }], columns.tokens, "right"),
    ],
    width,
  );
}

function detailLine(row: Row, width: number): Line {
  const failed = row.state === "failed";
  return fit(
    [
      { text: " ".repeat(LEAD) + "└ ", dim: true },
      { text: clip(row.detail, width - LEAD - 2), color: failed ? STATE_COLOR.failed : undefined, dim: !failed },
    ],
    width,
  );
}

function hint(width: number): Line {
  return fit(
    [
      { text: " ".repeat(LEAD) + "Ctrl+C", bold: true },
      { text: " stops after each submission's current step · ", dim: true },
      { text: "Ctrl+C", bold: true },
      { text: " again forces a stop", dim: true },
    ],
    width,
  );
}
