import React, { useState } from "react";
import { Box, Text, useInput, useStdin } from "ink";

import type { Question } from "../core/state.js";
import { COLOR } from "../view/theme.js";

/** Python sends "? text (hint)": the mark and hint get their own styles. */
export function splitPrompt(prompt: string): { text: string; hint?: string } {
  const match = /^\?\s*(.*?)(\s+\(([^()]*)\))?$/s.exec(prompt);
  const hint = match?.[3];
  return { text: match?.[1] ?? prompt, ...(hint ? { hint } : {}) };
}

export function Prompt({ question, onAnswer }: { question: Question; onAnswer: (answer: string) => void }) {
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
    // Off a terminal Ink reports undefined here, which useInput reads as active.
    { isActive: isRawModeSupported === true },
  );
  const { text, hint } = splitPrompt(question.prompt);
  return (
    <Box marginTop={1}>
      <Text>
        <Text color={COLOR.accent} bold>
          ?{" "}
        </Text>
        <Text bold>{text}</Text>
        {hint ? <Text dimColor> ({hint})</Text> : null}{" "}
        <Text color={COLOR.accent}>{value}</Text>
        <Text inverse> </Text>
      </Text>
    </Box>
  );
}
