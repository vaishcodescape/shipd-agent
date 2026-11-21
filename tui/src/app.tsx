// Ink view: scrollback (log lines, finished boards) above the live board and
// the current question.

import React, { useEffect, useState, useSyncExternalStore } from "react";
import { Box, Static, Text, useInput, useStdin, useStdout } from "ink";

import { renderBoard, type Line } from "./board.js";
import type { Board, LogItem, Question, State, Tone } from "./state.js";
import type { Store } from "./store.js";

const TONE_COLOR: Record<Tone, string | undefined> = {
  plain: undefined,
  dim: "gray",
  ok: "green",
  error: "red",
  warn: "yellow",
};

function useColumns(): number {
  const { stdout } = useStdout();
  const [columns, setColumns] = useState(stdout.columns || 100);
  useEffect(() => {
    const onResize = () => setColumns(stdout.columns || 100);
    stdout.on("resize", onResize);
    return () => {
      stdout.off("resize", onResize);
    };
  }, [stdout]);
  return columns;
}

function StyledLine({ line }: { line: Line }) {
  return (
    <Text wrap="truncate-end">
      {line.map((seg, i) => (
        <Text key={i} color={seg.color} bold={seg.bold} dimColor={seg.dim}>
          {seg.text}
        </Text>
      ))}
    </Text>
  );
}

function BoardView({ board, frame, now, columns }: { board: Board; frame: number; now: number; columns: number }) {
  return (
    <Box flexDirection="column">
      {renderBoard(board, columns, frame, now).map((line, i) => (
        <StyledLine key={i} line={line} />
      ))}
    </Box>
  );
}

function LogEntry({ item, columns }: { item: LogItem; columns: number }) {
  if (item.kind === "board") {
    return <BoardView board={item.board} frame={0} now={item.at} columns={columns} />;
  }
  return (
    <Text color={TONE_COLOR[item.tone]} dimColor={item.tone === "dim"}>
      {item.label ? <Text dimColor>[{item.label}] </Text> : null}
      {item.text}
    </Text>
  );
}

function Prompt({ question, onAnswer }: { question: Question; onAnswer: (answer: string) => void }) {
  const [value, setValue] = useState("");
  const { isRawModeSupported } = useStdin();
  useInput(
    (input, key) => {
      if (key.return) {
        onAnswer(value);
        setValue("");
      } else if (key.backspace || key.delete) {
        setValue((v) => v.slice(0, -1));
      } else if (!key.ctrl && !key.meta && input) {
        // Pasted or fast-typed text can arrive with the Enter in the same chunk.
        const end = input.search(/[\r\n]/);
        if (end < 0) {
          setValue((v) => v + input);
        } else {
          onAnswer(value + input.slice(0, end));
          setValue("");
        }
      }
    },
    { isActive: isRawModeSupported },
  );
  // Python sends "? text (hint)": show the mark and hint in their own styles.
  const match = /^\?\s*(.*?)(\s+\(([^()]*)\))?$/s.exec(question.prompt);
  const text = match?.[1] ?? question.prompt;
  const hint = match?.[3];
  return (
    <Box marginTop={1}>
      <Text>
        <Text color="cyan" bold>
          ?{" "}
        </Text>
        <Text bold>{text}</Text>
        {hint ? <Text dimColor> ({hint})</Text> : null}{" "}
        <Text color="cyan">{value}</Text>
        <Text inverse> </Text>
      </Text>
    </Box>
  );
}

export interface AppProps {
  store: Store;
  onAnswer: (answer: string) => void;
  onInterrupt: () => void;
}

export function App({ store, onAnswer, onInterrupt }: AppProps) {
  const state: State = useSyncExternalStore(store.subscribe, store.getState);
  const columns = useColumns();
  const { isRawModeSupported } = useStdin();
  const [frame, setFrame] = useState(0);
  const running = state.board?.rows.some((r) => r.state === "running") ?? false;

  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => setFrame((f) => f + 1), 120);
    return () => clearInterval(timer);
  }, [running]);

  useInput(
    (input, key) => {
      if (key.ctrl && input === "c") onInterrupt();
    },
    { isActive: isRawModeSupported },
  );

  return (
    <>
      <Static items={state.log}>{(item) => <LogEntry key={item.id} item={item} columns={columns} />}</Static>
      {state.board ? <BoardView board={state.board} frame={frame} now={Date.now()} columns={columns} /> : null}
      {state.question ? <Prompt key={state.question.id} question={state.question} onAnswer={onAnswer} /> : null}
    </>
  );
}
