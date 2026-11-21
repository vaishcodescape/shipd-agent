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

    def test_category_labels_become_the_editors(self) -> None:
        from contribute.state import CATEGORIES, normalize_category

        for raw, label in (("Feature", "Feature Request"), ("feature request", "Feature Request"),
                           ("Bug Fix", "Bugfix"), ("bug", "Bugfix"), ("BUGFIX", "Bugfix"),
                           ("Refactoring", "Refactor"), ("", "Feature Request"), (None, "Feature Request"),
                           ("Performance", "Feature Request")):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_category(raw), label)
                self.assertIn(normalize_category(raw), CATEGORIES)

    def test_difficulty_is_sent_only_when_asked_for(self) -> None:
        from contribute.state import normalize_task, task_defaults

        self.assertEqual(task_defaults(), {"category": "Feature Request"})
        self.assertEqual(normalize_task({"title": "t", "category": "Bug", "difficulty": "Hard"}),
                         {"title": "t", "category": "Bugfix"})
        with patch.dict(os.environ, {"CONTRIB_CATEGORY": "refactor", "CONTRIB_DIFFICULTY": "Medium"}):
            self.assertEqual(task_defaults(), {"category": "Refactor", "difficulty": "Medium"})
            self.assertEqual(normalize_task({"title": "t"}),
                             {"title": "t", "category": "Refactor", "difficulty": "Medium"})
            # A difficulty already chosen is kept.
            self.assertEqual(normalize_task({"difficulty": "Hard"})["difficulty"], "Hard")

    def test_repair_task_file_rewrites_only_when_needed(self) -> None:
        import json

        from contribute.state import repair_task_file

        c = Contribution(id="acme-widgets-4", repo="acme/widgets")
        self.assertFalse(repair_task_file(c))  # no file yet
        c.artifacts_dir.mkdir(parents=True)
        c.artifact("task.json").write_text("{not json")
        self.assertFalse(repair_task_file(c))
        c.artifact("task.json").write_text("[1, 2]")
        self.assertFalse(repair_task_file(c))
        c.artifact("task.json").write_text(json.dumps({"title": "t", "category": "Feature", "difficulty": "Hard"}))
        self.assertTrue(repair_task_file(c))
        self.assertEqual(json.loads(c.artifact("task.json").read_text()), {"title": "t", "category": "Feature Request"})
        self.assertFalse(repair_task_file(c))  # already right: left alone


if __name__ == "__main__":
    unittest.main()
