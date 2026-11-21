import React from "react";

import type { LogItem } from "../core/state.js";
import { renderLogLine } from "../view/log.js";
import { BoardView } from "./BoardView.js";
import { StyledLine } from "./StyledLine.js";

/** A scrollback item: a log line, or the last frame of a finished board. */
export function LogEntry({ item, columns }: { item: LogItem; columns: number }) {
  if (item.kind === "board") return <BoardView board={item.board} columns={columns} now={item.at} />;
  return <StyledLine line={renderLogLine(item)} wrap />;
}
