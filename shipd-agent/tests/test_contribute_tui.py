import io
import json
import os
import unittest
from unittest.mock import patch

from contribute import tui
from contribute.state import STAGES


class BoardTests(unittest.TestCase):
    def test_every_stage_has_a_board_step(self) -> None:
        self.assertEqual(set(STAGES), set(tui.STAGE_STEPS))
        self.assertTrue(set(tui.STAGE_STEPS.values()) <= set(tui.STEP_IDS))

    def test_plain_mode_prints_step_changes_once(self) -> None:
        out = io.StringIO()
        board = tui.Board(stream=out, live=False)
        board.add("c1", "acme/widgets")
        board.step("c1", "env")
        board.step("c1", "solution")
        board.step("c1", "solution")
        board.log("c1", "Implementing the solution…")
        board.finish("c1", False, "The solution agent changed no files.")
        lines = out.getvalue().splitlines()
        self.assertEqual(
            lines,
            [
                "[acme/widgets] ✓ Pick idea (0s)",
                f"[acme/widgets] ▸ step 2/{len(tui.STEPS)}: Docker env",
                "[acme/widgets] ✓ Docker env (0s)",
                "[acme/widgets] − Task prompt (skipped)",
                f"[acme/widgets] ▸ step 4/{len(tui.STEPS)}: Solution",
                "[acme/widgets] Implementing the solution…",
                "[acme/widgets] ✗ Solution (0s) — The solution agent changed no files.",
            ],
        )

    def test_step_lines_time_the_step_not_the_row(self) -> None:
        row = tui.Row(key="c1", label="acme/widgets", step="env", started=0.0, step_started=100.0)
        self.assertEqual(tui.moved_lines(row, "prompt", 292.0), ["✓ Docker env (3m12s)"])
        self.assertEqual(tui.finished_line(row, True, "", 160.0), "✓ Docker env (1m00s)")

    def test_resumed_contribution_starts_at_its_stage(self) -> None:
        board = tui.Board(stream=io.StringIO(), live=False)
        board.add("c1", "acme/widgets", stage="drafted")
        self.assertEqual(board.rows["c1"].step, "checks")

    def test_rows_never_wrap(self) -> None:
        board = tui.Board(stream=io.StringIO(), live=False, budget=lambda: (16, 389))
        board.add("c1", "a-very-long-owner-name/with-an-even-longer-repository-name")
        board.add("c2", "acme/widgets", tokens=lambda: 16.5)
        board.log("c1", "x" * 500)
        for width in (40, 80, 200):
            for line in board.render(width):
                self.assertLess(tui.visible_len(line), width, line)
        text = "\n".join(board.render(120))
        self.assertIn("tokens 16/389", text)
        self.assertIn("16.5t", text)
        self.assertEqual(len(board.render(80)), 3)  # the legend only shows when it fits

    def test_live_mode_redraws_in_place_and_logs_above(self) -> None:
        out = io.StringIO()
        board = tui.Board(stream=out, live=True)
        board.add("c1", "acme/widgets")
        board.log("c1", "Scouting the repo for task ideas…")
        text = out.getvalue()
        # The board is erased (cursor up + clear) before the log line is written.
        self.assertIn("\033[", text)
        self.assertIn("[acme/widgets] Scouting the repo", text)
        self.assertEqual(board.rows["c1"].detail, "Scouting the repo for task ideas…")

    def test_paused_hides_the_board(self) -> None:
        out = io.StringIO()
        board = tui.Board(stream=out, live=True)
        board.add("c1", "acme/widgets")
        with board.paused():
            self.assertEqual(board._drawn, 0)
        self.assertGreater(board._drawn, 0)


class EventBoardTests(unittest.TestCase):
    """The board as JSON events for the TypeScript TUI (tui/src/protocol.ts)."""

    def events(self, out: io.StringIO) -> list[dict]:
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_lifecycle_events(self) -> None:
        out = io.StringIO()
        spent = [0.0]
        board = tui.EventBoard("Today's batch", stream=out, budget=lambda: (spent[0], 389), tick=60)
        board.add("c1", "acme/widgets", stage="task_approved", tokens=lambda: spent[0])
        with board:
            board.step("c1", "env")  # already there: no event
            board.step("c1", "prompt")
            board.log("c1", "Writing the prompt…")
            spent[0] = 16
            board.finish("c1", False, "content not ready")
        events = self.events(out)
        self.assertEqual([e["type"] for e in events],
                         ["board", "add", "stats", "log", "step", "log", "stats", "log", "finish", "stop"])
        self.assertEqual(events[0]["steps"][0], ["idea", "Pick idea"])
        self.assertEqual(events[1], {"type": "add", "key": "c1", "label": "acme/widgets", "step": "env"})
        # The finished step is logged before the board moves on, like the reviewer's ✓ list.
        self.assertEqual(events[3], {"type": "log", "key": "c1", "message": "✓ Docker env (0s)"})
        self.assertEqual(events[6], {"type": "stats", "tokens": {"c1": 16}, "spent": 16, "total": 389})
        self.assertEqual(events[7], {"type": "log", "key": "c1", "message": "✗ Task prompt (0s) — content not ready"})
        self.assertEqual(events[8], {"type": "finish", "key": "c1", "ok": False, "message": "content not ready"})

    def test_ask_sends_plain_prompt_and_reads_stdin(self) -> None:
        out = io.StringIO()
        answer = tui.ask_via_events(
            "\033[36m?\033[0m How many? (a number) ", stream=out, answers=io.StringIO("3\n")
        )
        self.assertEqual(answer, "3")
        event = self.events(out)[0]
        self.assertEqual(event["type"], "ask")
        self.assertEqual(event["prompt"], "? How many? (a number)")

    def test_new_board_without_the_tui_draws_here(self) -> None:
        with patch.dict(os.environ, {"SHIPD_TUI_FD": ""}):
            self.assertIs(type(tui.new_board()), tui.Board)


if __name__ == "__main__":
    unittest.main()
