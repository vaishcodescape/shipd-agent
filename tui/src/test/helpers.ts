import { initialState, reduce, type Action, type State } from "../core/state.js";
import type { Step } from "../core/protocol.js";

export const STEPS: Step[] = [
  ["idea", "Pick idea"],
  ["env", "Docker env"],
  ["submit", "Submit"],
];

export const run = (actions: Action[], now = 1_000, state: State = initialState): State =>
  actions.reduce((s, a) => reduce(s, a, now), state);
