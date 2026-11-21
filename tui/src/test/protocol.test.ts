import { strict as assert } from "node:assert";
import { test } from "node:test";

import { parseEvent } from "../core/protocol.js";

test("parseEvent accepts the Python events", () => {
  assert.deepEqual(parseEvent('{"type":"step","key":"c1","step":"env"}'), { type: "step", key: "c1", step: "env" });
  assert.deepEqual(parseEvent('{"type":"board","title":"T","steps":[["a","A"],["b"],"x"]}'), {
    type: "board",
    title: "T",
    steps: [["a", "A"]],
  });
  assert.deepEqual(parseEvent('{"type":"finish","key":"c1","ok":true}'), { type: "finish", key: "c1", ok: true, message: "" });
  assert.deepEqual(parseEvent('{"type":"ask","id":4,"prompt":"? Go?"}'), { type: "ask", id: 4, prompt: "? Go?" });
  assert.deepEqual(parseEvent('{"type":"stop"}'), { type: "stop" });
});

test("stats keeps only the numbers", () => {
  assert.deepEqual(parseEvent('{"type":"stats","tokens":{"c1":16,"c2":"x"},"spent":16,"total":389}'), {
    type: "stats",
    tokens: { c1: 16 },
    spent: 16,
    total: 389,
  });
  assert.deepEqual(parseEvent('{"type":"stats","tokens":null,"spent":"3"}'), { type: "stats", tokens: {} });
});

test("parseEvent rejects junk", () => {
  for (const line of ["not json", "null", "[1]", '"text"', '{"type":"step","key":1}', '{"type":"mystery"}', '{"type":"add","key":"c"}', '{"type":"ask","id":"1","prompt":"?"}']) {
    assert.equal(parseEvent(line), null, line);
  }
});
