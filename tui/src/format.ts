// Text helpers shared by the board, matching contribute/tui.py.

export const SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏";

export function formatDuration(ms: number): string {
  const seconds = Math.floor(Math.max(0, ms) / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const secs = seconds % 60;
  if (hours) return `${hours}h${String(minutes).padStart(2, "0")}m`;
  return minutes ? `${minutes}m${String(secs).padStart(2, "0")}s` : `${secs}s`;
}

/** Python's `f"{x:g}"` for the token counts we show (no trailing .0). */
export function formatTokens(n: number): string {
  return Number.isInteger(n) ? String(n) : String(Number(n.toPrecision(6)));
}

/** Collapse whitespace and cut to `width` columns, ending in … when cut. */
export function clip(text: string, width: number): string {
  const flat = text.split(/\s+/).filter(Boolean).join(" ");
  if (width <= 0) return "";
  return flat.length <= width ? flat : flat.slice(0, Math.max(0, width - 1)) + "…";
}

export interface Segment {
  text: string;
  color?: string;
  bold?: boolean;
  dim?: boolean;
}

/** Keep styled segments within `width` columns, cutting the last one with …. */
export function fit(segments: Segment[], width: number): Segment[] {
  const out: Segment[] = [];
  let used = 0;
  for (const seg of segments) {
    const room = width - used;
    if (room <= 0) break;
    const text = seg.text.length > room ? seg.text.slice(0, Math.max(0, room - 1)) + "…" : seg.text;
    out.push({ ...seg, text });
    used += text.length;
  }
  return out;
}
