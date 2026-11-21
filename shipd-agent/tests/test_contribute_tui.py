import io
import unittest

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
        board.step("c1", "solution")
        board.step("c1", "solution")
        board.log("c1", "Implementing the solution…")
        board.finish("c1", True, "Submitted ch_1.")
        lines = out.getvalue().splitlines()
        self.assertEqual(
            lines,
            [
                f"[acme/widgets] ▸ step 4/{len(tui.STEPS)}: Solution",
                "[acme/widgets] Implementing the solution…",
                "[acme/widgets] ✓ done: Submitted ch_1.",
            ],
        )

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


if __name__ == "__main__":
    unittest.main()
