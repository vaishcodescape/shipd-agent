# Regression tests for the review-agent audit fixes (rubric excerpt, finalize
# retry, client timeouts, finalize payload, tool output caps, credentials).

from __future__ import annotations

import re
import unittest

from review import graph as g
from review.config import get_review_config


class RubricExcerptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = get_review_config().rubric_path
        self.excerpt = g._load_rubric_excerpt(self.path, max_chars=16_000)

    def test_phase_sections_and_decision_rules_survive(self) -> None:
        rubric = open(self.path, encoding="utf-8").read()
        headings = re.findall(r"(?m)^## (Phase [0-6] .*|Decision rules.*)$", rubric)
        self.assertEqual(len([h for h in headings if h.startswith("Phase")]), 7)
        for heading in headings:
            self.assertIn(f"## {heading}", self.excerpt)
        # Last line of the decision table and of Phase 6 prove nothing is cut.
        self.assertIn("### When uncertain", self.excerpt)
        self.assertNotIn("middle truncated", self.excerpt)

    def test_low_value_sections_dropped(self) -> None:
        for heading in ("## Inputs", "## Required output format", "## Execution notes"):
            self.assertNotIn(heading, self.excerpt)

    def test_small_budget_does_not_cut_phases(self) -> None:
        tiny = g._load_rubric_excerpt(self.path, max_chars=1_000)
        self.assertIn("## Phase 6", tiny)
        self.assertIn("## Decision rules", tiny)


if __name__ == "__main__":
    unittest.main()
