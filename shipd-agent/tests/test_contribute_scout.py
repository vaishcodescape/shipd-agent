# Unit tests for contributor repo eligibility (blocklist + gh-backed bars).

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from contribute.scout import (
    BLOCKLIST_PATH,
    check_repo_eligibility,
    is_blocked,
    load_blocklist,
    normalize_repo,
)

NOW = datetime(2026, 11, 21, tzinfo=timezone.utc)


def fake_gh(repo_info: dict, commit_date: str = "2026-11-01T00:00:00Z"):
    calls: list[list[str]] = []

    def gh_json(args: list[str]):
        calls.append(args)
        if any("/commits" in arg for arg in args):
            return [{"commit": {"committer": {"date": commit_date}}}] if commit_date else []
        return repo_info

    gh_json.calls = calls  # type: ignore[attr-defined]
    return gh_json


GOOD_REPO = {
    "stargazers_count": 4200,
    "license": {"spdx_id": "MIT"},
    "language": "Python",
    "default_branch": "main",
    "visibility": "public",
    "private": False,
    "archived": False,
    "fork": False,
    "clone_url": "https://github.com/acme/widgets.git",
}


class NormalizeTests(unittest.TestCase):
    def test_accepts_slug_and_urls(self) -> None:
        for spec in (
            "Acme/Widgets",
            "https://github.com/acme/widgets",
            "https://github.com/acme/widgets.git",
            "github.com/acme/widgets/",
        ):
            self.assertEqual(normalize_repo(spec), "acme/widgets")

    def test_keeps_dots_in_name(self) -> None:
        self.assertEqual(normalize_repo("0no-co/gql.tada"), "0no-co/gql.tada")

    def test_rejects_non_repo(self) -> None:
        with self.assertRaises(ValueError):
            normalize_repo("not a repo")


class BlocklistTests(unittest.TestCase):
    def test_shipped_blocklist_loads(self) -> None:
        blocked = load_blocklist(BLOCKLIST_PATH)
        self.assertEqual(len(blocked), 340)
        self.assertIn("apache/kafka", blocked)
        self.assertTrue(is_blocked("https://github.com/FastAPI/FastAPI", blocklist=blocked))

    def test_comments_and_blanks_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "blocked.txt"
            path.write_text("# header\n\nAcme/Widgets\n", encoding="utf-8")
            self.assertEqual(load_blocklist(path), frozenset({"acme/widgets"}))


class EligibilityTests(unittest.TestCase):
    def test_blocked_repo_never_calls_github(self) -> None:
        gh = fake_gh(GOOD_REPO)
        result = check_repo_eligibility(
            "acme/widgets", gh_json=gh, blocklist=frozenset({"acme/widgets"}), now=NOW
        )
        self.assertFalse(result.eligible)
        self.assertIn("blocklist", result.problems[0])
        self.assertEqual(gh.calls, [])

    def test_eligible_repo(self) -> None:
        result = check_repo_eligibility(
            "acme/widgets", gh_json=fake_gh(GOOD_REPO), blocklist=frozenset(), now=NOW
        )
        self.assertTrue(result.eligible, result.format())
        self.assertEqual(result.default_branch, "main")

    def test_collects_every_problem(self) -> None:
        info = {
            **GOOD_REPO,
            "stargazers_count": 120,
            "license": {"spdx_id": "GPL-3.0"},
            "archived": True,
        }
        result = check_repo_eligibility(
            "acme/widgets",
            gh_json=fake_gh(info, commit_date="2025-06-01T00:00:00Z"),
            blocklist=frozenset(),
            now=NOW,
        )
        self.assertFalse(result.eligible)
        joined = " ".join(result.problems)
        for needle in ("archived", "120 stars", "GPL-3.0", "days ago"):
            self.assertIn(needle, joined)

    def test_disallowed_language(self) -> None:
        info = {**GOOD_REPO, "language": "Ruby"}
        result = check_repo_eligibility(
            "acme/widgets", gh_json=fake_gh(info), blocklist=frozenset(), now=NOW
        )
        self.assertIn("Ruby", " ".join(result.problems))

    def test_commit_within_twelve_months_is_recent(self) -> None:
        result = check_repo_eligibility(
            "acme/widgets",
            gh_json=fake_gh(GOOD_REPO, commit_date="2026-02-01T00:00:00Z"),
            blocklist=frozenset(),
            now=NOW,
        )
        self.assertTrue(result.eligible, result.format())

    def test_missing_license(self) -> None:
        info = {**GOOD_REPO, "license": None}
        result = check_repo_eligibility(
            "acme/widgets", gh_json=fake_gh(info), blocklist=frozenset(), now=NOW
        )
        self.assertIn("missing", " ".join(result.problems))

    def test_heavily_starred_repo_cannot_be_submitted(self) -> None:
        info = {**GOOD_REPO, "stargazers_count": 48_000}
        result = check_repo_eligibility(
            "acme/widgets", gh_json=fake_gh(info), blocklist=frozenset(), now=NOW
        )
        self.assertFalse(result.eligible)
        self.assertIn("cannot become a submission", " ".join(result.problems))

    def test_star_ceiling_is_inclusive_and_can_be_raised(self) -> None:
        info = {**GOOD_REPO, "stargazers_count": 12_000}
        result = check_repo_eligibility(
            "acme/widgets", gh_json=fake_gh(info), blocklist=frozenset(), now=NOW
        )
        self.assertTrue(result.eligible, result.format())
        info["stargazers_count"] = 15_000
        over = check_repo_eligibility(
            "acme/widgets", gh_json=fake_gh(info), blocklist=frozenset(), now=NOW
        )
        self.assertFalse(over.eligible)
        with patch.dict(os.environ, {"CONTRIB_MAX_REPO_STARS": "20000"}):
            raised = check_repo_eligibility(
                "acme/widgets", gh_json=fake_gh(info), blocklist=frozenset(), now=NOW
            )
        self.assertTrue(raised.eligible, raised.format())


if __name__ == "__main__":
    unittest.main()
