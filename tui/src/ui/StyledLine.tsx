import React from "react";
import { Text } from "ink";

import type { Line } from "../view/format.js";

/** One line of styled segments; `wrap` lets long log text continue below. */
export function StyledLine({ line, wrap = false }: { line: Line; wrap?: boolean }) {
  return (
    <Text wrap={wrap ? "wrap" : "truncate-end"}>
      {line.map((seg, i) => (
        <Text key={i} color={seg.color} bold={seg.bold} dimColor={seg.dim}>
          {seg.text}
        </Text>
      ))}
    </Text>
  );
}
