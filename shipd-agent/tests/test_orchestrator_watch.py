# Tests for the orchestrator watch loop.

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stats import session_stats, watch_batch
from workflow import orchestrator


class _Watcher:
    """Stand-in for ShutdownWatcher that requests shutdown after N sleeps."""

    def __init__(self, stop_after: int) -> None:
        self.stop_after = stop_after
        self.sleeps = 0
        self.requested = False

    def install(self) -> None:
        pass

    def restore(self) -> None:
        pass

    def sleep(self, _seconds: float) -> None:
        self.sleeps += 1
        if self.sleeps >= self.stop_after:
            self.requested = True


class WatchLoopTests(unittest.TestCase):
    def _run(self, side_effects, *, max_runs, watcher, cooldown_every=0):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with (
                patch.object(watch_batch, "BATCH_PATH", tmp_path / "b.json"),
                patch.object(session_stats, "STATS_PATH", tmp_path / "s.json"),
                patch.object(orchestrator, "ShutdownWatcher", lambda: watcher),
                patch.object(
                    orchestrator, "run_workflow", side_effect=side_effects
                ) as workflow,
                patch.object(orchestrator, "run_clock_out") as clock_out,
            ):
                session_stats.reset_session()
                code = orchestrator.run_watch_loop(
                    quest="olympus",
                    config=None,
                    headless=True,
                    auth_state_path=tmp_path / "auth.json",
                    clone_dir=tmp_path,
                    clone=True,
                    review=False,
                    submit=False,
                    cleanup=False,
                    interval_sec=1,
                    cooldown_every=cooldown_every,
                    cooldown_sec=0,
                    max_runs=max_runs,
                    log_file=None,
                )
        return code, workflow, clock_out

    def test_unbounded_watch_runs_until_stopped(self) -> None:
        code, workflow, clock_out = self._run(
            [None, None, None], max_runs=None, watcher=_Watcher(stop_after=3)
        )
        self.assertEqual(code, 0)
        self.assertEqual(workflow.call_count, 3)
        clock_out.assert_called_once()

    def test_unexpected_exception_does_not_end_batch(self) -> None:
        code, workflow, _ = self._run(
            [OSError("boom"), EOFError("eof"), None],
            max_runs=3,
            watcher=_Watcher(stop_after=99),
        )
        self.assertEqual(code, 1)
        self.assertEqual(workflow.call_count, 3)


if __name__ == "__main__":
    unittest.main()
