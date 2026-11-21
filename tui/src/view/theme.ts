// Colours, in one place.
//
// Each colour has one job, so it means the same thing wherever it appears:
//
//   accent  the board's frame, a running step, the question mark
//   ok      done            warn   needs a look        error  stopped
//   slots   one per submission (its row and its log lines)
//
// The slot colours stay clear of green, amber and red, so a repo's name is
// never mistaken for a status. The values are mid-tones that read on dark and
// light backgrounds; Ink steps them down on terminals without truecolor.

import type { RowState, Tone } from "../core/state.js";

/** https://no-color.org: any non-empty value turns colour off. */
const enabled = !process.env.NO_COLOR;
const tint = (hex: string): string | undefined => (enabled ? hex : undefined);

export const COLOR = {
  accent: tint("#4C9BF5"),
  ok: tint("#2FA84F"),
  warn: tint("#D4A017"),
  error: tint("#E5484D"),
} as const;

export const STATE_COLOR: Record<RowState, string | undefined> = {
  running: COLOR.accent,
  done: COLOR.ok,
  failed: COLOR.error,
};

/** Dim lines are dimmed by the segment, not coloured. */
export const TONE_COLOR: Record<Tone, string | undefined> = {
  plain: undefined,
  dim: undefined,
  ok: COLOR.ok,
  error: COLOR.error,
  warn: COLOR.warn,
};

// violet, teal, pink, orange, slate blue, tan
const SLOT_COLORS = ["#A371F7", "#1FA9A0", "#E85AAD", "#E8823A", "#7C8CF8", "#B08D57"].map(tint);

export function slotColor(slot: number): string | undefined {
  return SLOT_COLORS[((slot % SLOT_COLORS.length) + SLOT_COLORS.length) % SLOT_COLORS.length];
}
