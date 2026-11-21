# Unit tests for contribution workspace state (save/load/resume).

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from contribute.run_rules import RolloutRun
from contribute.state import (
    ARTIFACT_FILES,
    Contribution,
    list_contributions,
    load_contribution,
    make_contribution_id,
)


class StateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"CONTRIBUTIONS_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_id_is_slug_plus_timestamp(self) -> None:
        when = datetime(2026, 11, 21, 9, 30, tzinfo=timezone.utc)
        self.assertEqual(
            make_contribution_id("Acme/Widgets.js", when=when),
            "acme-widgets-js-20261121-093000",
        )

    def test_round_trip(self) -> None:
        c = Contribution(id="acme-widgets-1", repo="acme/widgets", base_commit="abc123")
        c.advance("task_approved", "picked idea 2")
        c.record_spend("scope gate", 4)
        c.record_rollout(RolloutRun("Orion", True, 300_000))
        c.save()

        loaded = load_contribution("acme-widgets-1")
        self.assertEqual(loaded.stage, "task_approved")
        self.assertEqual(loaded.tokens_spent(), 4)
        self.assertEqual(loaded.rollout_runs(), [RolloutRun("Orion", True, 300_000)])
        self.assertEqual([c.id for c in list_contributions()], ["acme-widgets-1"])

    def test_unknown_stage_rejected(self) -> None:
        c = Contribution(id="x", repo="acme/widgets")
        with self.assertRaises(ValueError):
            c.advance("shipped")

    def test_missing_artifacts(self) -> None:
        c = Contribution(id="acme-widgets-2", repo="acme/widgets")
        c.artifacts_dir.mkdir(parents=True)
        c.artifact("description.md").write_text("Add X.\n", encoding="utf-8")
        c.artifact("test.patch").write_text("", encoding="utf-8")
        missing = c.missing_artifacts()
        self.assertNotIn("description.md", missing)
        self.assertIn("test.patch", missing)  # empty counts as missing
        self.assertEqual(len(missing), len(ARTIFACT_FILES) - 1)

    def test_load_ignores_unknown_keys(self) -> None:
        c = Contribution(id="acme-widgets-3", repo="acme/widgets")
        c.save()
        text = c.state_path.read_text(encoding="utf-8")
        c.state_path.write_text(text.replace('"repo"', '"future_field": 1, "repo"'), encoding="utf-8")
        self.assertEqual(load_contribution("acme-widgets-3").repo, "acme/widgets")


if __name__ == "__main__":
    unittest.main()
