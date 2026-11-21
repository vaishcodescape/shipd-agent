// The screen: scrollback (log lines, finished boards) above the live board
// and the current question.

import React, { useSyncExternalStore } from "react";
import { Static, useInput, useStdin } from "ink";

import type { State } from "../core/state.js";
import type { Store } from "../core/store.js";
import { BoardView } from "./BoardView.js";
import { LogEntry } from "./LogEntry.js";
import { Prompt } from "./Prompt.js";
import { useColumns, useTicker } from "./hooks.js";

export interface AppProps {
  store: Store;
  onAnswer: (answer: string) => void;
  onInterrupt: () => void;
}

export function App({ store, onAnswer, onInterrupt }: AppProps) {
  const state: State = useSyncExternalStore(store.subscribe, store.getState);
  const columns = useColumns();
  const { isRawModeSupported } = useStdin();
  const running = state.board?.rows.some((r) => r.state === "running") ?? false;
  const frame = useTicker(running);

  useInput(
    (input, key) => {
      if (key.ctrl && input === "c") onInterrupt();
    },
    // Off a terminal Ink reports undefined here, which useInput reads as active.
    { isActive: isRawModeSupported === true },
  );

  return (
    <>
      <Static items={state.log}>{(item) => <LogEntry key={item.id} item={item} columns={columns} />}</Static>
      {state.board ? <BoardView board={state.board} columns={columns} now={Date.now()} frame={frame} live /> : null}
      {state.question ? <Prompt key={state.question.id} question={state.question} onAnswer={onAnswer} /> : null}
    </>
  );
}
