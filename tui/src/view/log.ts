// One scrollback line as styled segments:
//
//   14:03:27  tikv/tikv         │ Implementing the solution…
//                               │ a second line of the same message
//
// Lines from the CLI itself (the plan, the final summary) have no gutter.

import type { LogItem } from "../core/state.js";
import { clip, formatClock, type Line } from "./format.js";
import { TONE_COLOR, slotColor } from "./theme.js";

export const LABEL_WIDTH = 18;
const CLOCK_WIDTH = 8;

export function renderLogLine(item: Extract<LogItem, { kind: "line" }>): Line {
  const body = { text: item.text, color: TONE_COLOR[item.tone], dim: item.tone === "dim" };
  if (!item.source) return [body];
  const color = slotColor(item.source.slot);
  if (item.continued) {
    return [{ text: " ".repeat(CLOCK_WIDTH + 2 + LABEL_WIDTH + 1) }, { text: "│ ", color, dim: true }, body];
  }
  return [
    { text: formatClock(item.at), dim: true },
    { text: "  " },
    { text: clip(item.source.label, LABEL_WIDTH).padEnd(LABEL_WIDTH), color },
    { text: " " },
    { text: "│ ", color, dim: true },
    body,
  ];
}
