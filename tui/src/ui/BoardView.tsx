import React from "react";
import { Box } from "ink";

import type { Board } from "../core/state.js";
import { renderBoard } from "../view/board.js";
import { StyledLine } from "./StyledLine.js";

export interface BoardViewProps {
  board: Board;
  columns: number;
  now: number;
  frame?: number;
  live?: boolean;
}

export function BoardView({ board, columns, now, frame = 0, live = false }: BoardViewProps) {
  return (
    <Box flexDirection="column" marginTop={1}>
      {renderBoard(board, { width: columns, frame, now, live }).map((line, i) => (
        <StyledLine key={i} line={line} />
      ))}
    </Box>
  );
}
