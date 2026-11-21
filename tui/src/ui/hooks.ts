// Terminal hooks shared by the views.

import { useEffect, useState } from "react";
import { useStdout } from "ink";

/** What Ink assumes when the output is not a terminal. */
const DEFAULT_COLUMNS = 80;

/** The terminal's width, following resizes. */
export function useColumns(): number {
  const { stdout } = useStdout();
  const [columns, setColumns] = useState(stdout.columns || DEFAULT_COLUMNS);
  useEffect(() => {
    const onResize = () => setColumns(stdout.columns || DEFAULT_COLUMNS);
    stdout.on("resize", onResize);
    return () => {
      stdout.off("resize", onResize);
    };
  }, [stdout]);
  return columns;
}

/** A counter that advances every `ms` while `active` (spinner, timers). */
export function useTicker(active: boolean, ms = 120): number {
  const [frame, setFrame] = useState(0);
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(() => setFrame((f) => f + 1), ms);
    return () => clearInterval(timer);
  }, [active, ms]);
  return frame;
}
