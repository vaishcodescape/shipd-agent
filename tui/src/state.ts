// What the screen shows, as a pure reducer over pipe events and child output
// so it can be tested without a terminal.

import type { BoardEvent, Step } from "./protocol.js";

export type RowState = "running" | "done" | "failed";

export interface Row {
  key: string;
  label: string;
  step: string;
  detail: string;
  state: RowState;
  tokens: number;
  started: number;
  /** When the current step began: the row shows the step's own time. */
  stepStarted: number;
  finished?: number;
}

export interface Board {
  title: string;
  steps: Step[];
  rows: Row[];
  spent?: number;
  total?: number;
}

export type Tone = "plain" | "dim" | "ok" | "error" | "warn";

/** Scrollback: printed once above the live area, never redrawn. */
export type LogItem =
  | { id: number; kind: "line"; text: string; label?: string; tone: Tone }
  | { id: number; kind: "board"; board: Board; at: number };

export interface Question {
  id: number;
  prompt: string;
}

export interface State {
  board: Board | null;
  log: LogItem[];
  question: Question | null;
  nextId: number;
}

export type Action =
  | BoardEvent
  | { type: "output"; stream: "stdout" | "stderr"; line: string }
  | { type: "answered" };

export const initialState: State = { board: null, log: [], question: null, nextId: 1 };

export function toneOf(text: string, stream: "stdout" | "stderr" = "stdout"): Tone {
  const t = text.trimStart();
  if (t.startsWith("✗") || t.startsWith("■")) return "error";
  if (t.startsWith("✓")) return "ok";
  if (t.startsWith("−")) return "dim";
  if (/^(warning|please)\b/i.test(t)) return "warn";
  return stream === "stderr" ? "dim" : "plain";
}

function firstLine(text: string): string {
  return text.split("\n").find((l) => l.trim())?.trim() ?? "";
}

function appendLines(state: State, text: string, extra: { label?: string; tone?: Tone } = {}): State {
  const log = [...state.log];
  let nextId = state.nextId;
  for (const line of text.split("\n")) {
    log.push({ id: nextId++, kind: "line", text: line, tone: extra.tone ?? toneOf(line), ...(extra.label ? { label: extra.label } : {}) });
  }
  return { ...state, log, nextId };
}

function updateRow(state: State, key: string, change: (row: Row) => Row): State {
  if (!state.board) return state;
  const rows = state.board.rows.map((r) => (r.key === key ? change(r) : r));
  return { ...state, board: { ...state.board, rows } };
}

export function reduce(state: State, action: Action, now: number = Date.now()): State {
  switch (action.type) {
    case "board":
      return { ...state, board: { title: action.title, steps: action.steps, rows: state.board?.rows ?? [] } };
    case "add": {
      const board = state.board ?? { title: "Today's batch", steps: [], rows: [] };
      const row: Row = { key: action.key, label: action.label, step: action.step, detail: "", state: "running", tokens: 0, started: now, stepStarted: now };
      const rows = board.rows.some((r) => r.key === action.key)
        ? board.rows.map((r) => (r.key === action.key ? { ...row, started: r.started, stepStarted: r.stepStarted } : r))
        : [...board.rows, row];
      return { ...state, board: { ...board, rows } };
    }
    case "step":
      return updateRow(state, action.key, (r) =>
        r.step === action.step ? r : { ...r, step: action.step, detail: "", stepStarted: now },
      );
    case "log": {
      const label = state.board?.rows.find((r) => r.key === action.key)?.label ?? action.key;
      const withDetail = updateRow(state, action.key, (r) => ({ ...r, detail: firstLine(action.message) || r.detail }));
      return appendLines(withDetail, action.message, { label });
    }
    case "finish":
      return updateRow(state, action.key, (r) => ({
        ...r,
        state: action.ok ? "done" : "failed",
        finished: now,
        detail: firstLine(action.message) || r.detail,
      }));
    case "stats": {
      if (!state.board) return state;
      const rows = state.board.rows.map((r) => ({ ...r, tokens: action.tokens[r.key] ?? r.tokens }));
      return {
        ...state,
        board: {
          ...state.board,
          rows,
          ...(action.spent !== undefined ? { spent: action.spent } : {}),
          ...(action.total !== undefined ? { total: action.total } : {}),
        },
      };
    }
    case "print":
      return appendLines(state, action.message);
    case "stop": {
      // Leave the final frame in the scrollback; later output prints below it.
      if (!state.board) return state;
      const snapshot: LogItem = { id: state.nextId, kind: "board", board: state.board, at: now };
      return { ...state, board: null, log: [...state.log, snapshot], nextId: state.nextId + 1 };
    }
    case "ask":
      return { ...state, question: { id: action.id, prompt: action.prompt } };
    case "answered":
      return { ...state, question: null };
    case "output":
      return appendLines(state, action.line, { tone: toneOf(action.line, action.stream) });
  }
}
