// Events the Python CLI writes to the SHIPD_TUI_FD pipe, one JSON object per
// line (contribute/tui.py: EventBoard and ask_via_events). Answers to "ask"
// go back as one line on the child's stdin.

export type Step = readonly [id: string, label: string];

export type BoardEvent =
  | { type: "board"; title: string; steps: Step[] }
  | { type: "add"; key: string; label: string; step: string }
  | { type: "step"; key: string; step: string }
  | { type: "log"; key: string; message: string }
  | { type: "finish"; key: string; ok: boolean; message: string }
  | { type: "print"; message: string }
  | { type: "stats"; tokens: Record<string, number>; spent?: number; total?: number }
  | { type: "stop" }
  | { type: "ask"; id: number; prompt: string };

const isString = (v: unknown): v is string => typeof v === "string";
const isNumber = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);

/** One pipe line → an event, or null when it is not one we understand. */
export function parseEvent(line: string): BoardEvent | null {
  let raw: unknown;
  try {
    raw = JSON.parse(line);
  } catch {
    return null;
  }
  if (typeof raw !== "object" || raw === null) return null;
  const e = raw as Record<string, unknown>;
  switch (e.type) {
    case "board":
      if (!isString(e.title) || !Array.isArray(e.steps)) return null;
      return {
        type: "board",
        title: e.title,
        steps: e.steps.filter(
          (s): s is [string, string] => Array.isArray(s) && isString(s[0]) && isString(s[1]),
        ),
      };
    case "add":
      return isString(e.key) && isString(e.label) && isString(e.step)
        ? { type: "add", key: e.key, label: e.label, step: e.step }
        : null;
    case "step":
      return isString(e.key) && isString(e.step) ? { type: "step", key: e.key, step: e.step } : null;
    case "log":
      return isString(e.key) && isString(e.message) ? { type: "log", key: e.key, message: e.message } : null;
    case "finish":
      return isString(e.key) && typeof e.ok === "boolean"
        ? { type: "finish", key: e.key, ok: e.ok, message: isString(e.message) ? e.message : "" }
        : null;
    case "print":
      return isString(e.message) ? { type: "print", message: e.message } : null;
    case "stats": {
      const tokens: Record<string, number> = {};
      if (typeof e.tokens === "object" && e.tokens !== null) {
        for (const [k, v] of Object.entries(e.tokens)) if (isNumber(v)) tokens[k] = v;
      }
      return {
        type: "stats",
        tokens,
        ...(isNumber(e.spent) ? { spent: e.spent } : {}),
        ...(isNumber(e.total) ? { total: e.total } : {}),
      };
    }
    case "stop":
      return { type: "stop" };
    case "ask":
      return isNumber(e.id) && isString(e.prompt) ? { type: "ask", id: e.id, prompt: e.prompt } : null;
    default:
      return null;
  }
}
