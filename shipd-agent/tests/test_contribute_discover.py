# Repository discovery stays under the star ceiling (fake `gh`, real response shapes).

from __future__ import annotations

import os
import threading
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from contribute.discover import (
    Depth,
    build_cost,
    classify_issue,
    find_submittable_repos,
    measure_depth,
    search_repos,
    star_bands,
)
from contribute.scout import max_submittable_stars

NOW = datetime(2026, 11, 21, tzinfo=timezone.utc)


def issue(title, labels=(), prs=(), reactions=0, comments=0, body=""):
    timeline = [{"__typename": "CrossReferencedEvent", "source": {"__typename": "Issue"}}]
    timeline += [
        {"__typename": "CrossReferencedEvent", "source": {"__typename": "PullRequest", "number": n, "state": s}}
        for n, s in prs
    ]
    return {
        "number": 1, "title": title, "url": "https://github.com/acme/db/issues/1", "body": body,
        "comments": {"totalCount": comments}, "reactions": {"totalCount": reactions},
        "labels": {"nodes": [{"name": name} for name in labels]},
        "timelineItems": {"nodes": timeline},
    }


def tree(src_files: int, test_files: int, dirs: int, ext: str = "py") -> list[str]:
    paths = [f"pkg{i % dirs}/sub{(i // dirs) % 3}/file{i}.{ext}" for i in range(src_files)]
    paths += [f"pkg{i % dirs}/file{i}_test.{ext}" for i in range(test_files)]
    paths += [f"vendor/x/v{i}.{ext}" for i in range(500)]
    paths += ["README.md", f"docs/guide.{ext}"]
    return paths


def row(name, *, stars=3000, license="mit", fork=False, language="Python"):
    return {
        "fullName": name, "stargazersCount": stars, "license": {"key": license}, "language": language,
        "pushedAt": "2026-11-01T00:00:00Z", "isFork": fork, "isArchived": False, "defaultBranch": "main",
    }


def fake_gh(search_rows, trees=None, issues=None, truncated=()):
    trees, issues = trees or {}, issues or {}
    calls: list[list[str]] = []

    def gh_json(args):
        calls.append(args)
        if args[:2] == ["search", "repos"]:
            return search_rows
        if args[0] == "api" and "/git/trees/" in args[1]:
            repo = args[1].split("/")[1] + "/" + args[1].split("/")[2]
            return {
                "tree": [{"path": path, "type": "blob"} for path in trees.get(repo, [])],
                "truncated": repo in truncated,
            }
        if args[:2] == ["api", "graphql"]:
            owner = next(arg for arg in args if arg.startswith("owner=")).split("=", 1)[1]
            return {"data": {"repository": {"issues": {"nodes": issues.get(owner, [])}}}}
        raise AssertionError(args)

    gh_json.calls = calls  # type: ignore[attr-defined]
    return gh_json


def star_queries(gh) -> list[str]:
    return [args[args.index("--stars") + 1] for args in gh.calls if args[:2] == ["search", "repos"]]


class DepthTests(unittest.TestCase):
    def test_measures_and_ignores_noise(self) -> None:
        depth = measure_depth(tree(300, 60, 6, ext="go"), "Go")
        self.assertEqual(depth.source_files, 300)
        self.assertEqual(depth.test_files, 60)
        self.assertEqual(depth.packages, 18)
        self.assertEqual(depth.subsystems, 6)
        self.assertIsNone(depth.too_thin())

    def test_single_root_layout_counts_second_level_areas(self) -> None:
        paths = [f"src/{area}/f{i}.rs" for area in ("parser", "planner", "exec") for i in range(20)]
        self.assertEqual(measure_depth(paths, "Rust").subsystems, 3)

    def test_thin_or_huge_repos_are_rejected(self) -> None:
        self.assertIn("source files", measure_depth(tree(50, 40, 5), "Python").too_thin())
        self.assertIn("test files", measure_depth(tree(400, 3, 8), "Python").too_thin())
        self.assertIn("too large", Depth(truncated=True).too_thin())

    def test_deeper_scores_higher_without_preferring_a_truncated_tree(self) -> None:
        shallow = measure_depth(tree(150, 20, 2), "Python").score
        deep = measure_depth(tree(1500, 300, 10), "Python").score
        self.assertLess(shallow, deep)
        self.assertLessEqual(deep, 100)
        self.assertLess(Depth(truncated=True).score, deep)

    def test_fewer_stars_rank_above_an_equally_deep_popular_repo(self) -> None:
        from contribute.discover import RepoCandidate

        depth = measure_depth(tree(1500, 300, 10), "Python")

        def cand(stars: int) -> RepoCandidate:
            return RepoCandidate(
                repo=f"acme/{stars}", language="Python", stars=stars, license="MIT",
                pushed_at="", default_branch="main", depth=depth,
            )

        quiet, popular = cand(600), cand(9_000)
        self.assertGreater(quiet.score, popular.score)
        self.assertLess(build_cost("Python", depth), build_cost("Rust", depth))
        self.assertEqual(build_cost("Rust", Depth(truncated=True)), 0.9)


class IssueTests(unittest.TestCase):
    def test_any_pr_state_rules_it_out(self) -> None:
        for state in ("OPEN", "MERGED", "CLOSED"):
            self.assertIsNone(classify_issue(issue("Support vertical fold", ["enhancement"], [(9, state)])))

    def test_feature_without_pr_kept(self) -> None:
        found = classify_issue(issue("Two-way sync", ["enhancement", "accepted"], reactions=48, comments=49))
        self.assertIsNotNone(found)
        self.assertTrue(found.accepted)

    def test_exclusions(self) -> None:
        for title, labels in [
            ("Crash on startup", ["bug"]),
            ("Add a helper", ["good first issue"]),
            ("Add X", ["wontfix"]),
            ("Support For Windows Containers", ["accepted"]),
            ("[Support]: Broken login page", ["accepted"]),
            ("[UX] UI: Real-time status", ["enhancement"]),
            ("Why is this slow?", []),
            ("QPS drop and duration Increased when full scan", ["enhancement"]),
            ("Apply duration becomes high after evicting entries", ["enhancement"]),
        ]:
            self.assertIsNone(classify_issue(issue(title, labels)), title)


class SearchTests(unittest.TestCase):
    def test_filters_blocklist_forks_licenses_and_other_languages(self) -> None:
        rows = [
            row("deep/engine"), row("apache/kafka"), row("x/fork", fork=True),
            row("x/gpl", license="gpl-3.0"), row("x/ruby", language="Ruby"), row("x/rust", language="Rust"),
        ]
        gh = fake_gh(rows)
        found = search_repos("Python", gh_json=gh, now=NOW)
        self.assertEqual([candidate.repo for candidate in found], ["deep/engine"])
        args = gh.calls[0]
        self.assertIn("pushed:>=2025-11-21", args)
        self.assertEqual(args[args.index("--stars") + 1], "500..12000")
        self.assertEqual(args[args.index("--sort") + 1], "updated")
        self.assertNotIn("help-wanted-issues", args)

    def test_a_request_for_famous_repos_is_clamped_to_the_ceiling(self) -> None:
        gh = fake_gh([row("famous/lib", stars=48_000), row("modest/lib", stars=1_800)])
        found = search_repos("Python", min_stars=500, max_stars=60_000, gh_json=gh, now=NOW)
        self.assertEqual([candidate.repo for candidate in found], ["modest/lib"])
        self.assertEqual(gh.calls[0][gh.calls[0].index("--stars") + 1], "500..12000")

    def test_star_bands_stop_at_the_ceiling(self) -> None:
        self.assertEqual(star_bands(), ((500, 2_000), (2_001, 5_000), (5_001, 8_000), (8_001, 12_000)))
        self.assertEqual(max_submittable_stars(), 12_000)
        with patch.dict(os.environ, {"CONTRIB_MAX_REPO_STARS": "20000"}):
            self.assertEqual(star_bands()[-1], (8_001, 20_000))


class FindTests(unittest.TestCase):
    def test_stops_in_the_least_popular_band_that_has_a_deep_repo(self) -> None:
        rows = [row("modest/engine", stars=900), row("known/tool", stars=9_000), row("famous/lib", stars=40_000)]
        gh = fake_gh(rows, {
            "modest/engine": tree(1500, 300, 10),
            "known/tool": tree(1500, 300, 10),
            "famous/lib": tree(1500, 300, 10),
        }, {"modest": [issue("Add distinct aggregations", ["enhancement", "accepted"], reactions=10)]})
        ranked = find_submittable_repos(["Python"], need=1, gh_json=gh, log=lambda _m: None, now=NOW)
        usable = [candidate for candidate in ranked if not candidate.rejected]
        self.assertEqual([candidate.repo for candidate in usable], ["modest/engine"])
        self.assertEqual(star_queries(gh), ["500..2000"])
        self.assertEqual(usable[0].opportunities[0].title, "Add distinct aggregations")
        trees = [args[1] for args in gh.calls if args[0] == "api" and "/git/trees/" in args[1]]
        self.assertEqual(trees, ["repos/modest/engine/git/trees/main?recursive=1"])

    def test_climbs_only_until_a_submittable_repo_appears(self) -> None:
        rows = [row("thin/lib", stars=800), row("mid/tool", stars=4_000), row("famous/lib", stars=20_000)]
        gh = fake_gh(rows, {"thin/lib": tree(40, 10, 2), "mid/tool": tree(800, 100, 8), "famous/lib": tree(1500, 300, 10)})
        ranked = find_submittable_repos(["Python"], need=1, gh_json=gh, log=lambda _m: None, now=NOW)
        self.assertEqual([candidate.repo for candidate in ranked if not candidate.rejected], ["mid/tool"])
        self.assertEqual(star_queries(gh), ["500..2000", "2001..5000"])
        self.assertIn("source files", next(candidate.rejected for candidate in ranked if candidate.repo == "thin/lib"))

    def test_never_measures_a_repo_above_the_ceiling(self) -> None:
        gh = fake_gh([row("famous/lib", stars=40_000)], {"famous/lib": tree(1500, 300, 10)})
        ranked = find_submittable_repos(["Python"], need=1, gh_json=gh, log=lambda _m: None, now=NOW)
        self.assertEqual(ranked, [])
        self.assertTrue(star_queries(gh))
        self.assertTrue(all(int(query.split("..")[1]) <= 12_000 for query in star_queries(gh)))
        self.assertFalse(any("/git/trees/" in args[1] for args in gh.calls if args[0] == "api"))

    def test_prefers_the_less_popular_repo_in_the_same_band(self) -> None:
        rows = [row("busier/lib", stars=1_800), row("quiet/lib", stars=600)]
        gh = fake_gh(rows, {"busier/lib": tree(1500, 300, 10), "quiet/lib": tree(1500, 300, 10)})
        ranked = find_submittable_repos(["Python"], need=2, gh_json=gh, log=lambda _m: None, now=NOW)
        self.assertEqual([candidate.repo for candidate in ranked if not candidate.rejected], ["quiet/lib", "busier/lib"])

    def test_skips_a_repository_already_used(self) -> None:
        rows = [row("mine/used", stars=900), row("other/engine", stars=1_100)]
        gh = fake_gh(rows, {"other/engine": tree(1500, 300, 10), "mine/used": tree(1500, 300, 10)})
        ranked = find_submittable_repos(
            ["Python"], need=1, exclude={"mine/used"}, gh_json=gh, log=lambda _m: None, now=NOW,
        )
        self.assertEqual([candidate.repo for candidate in ranked if not candidate.rejected], ["other/engine"])
        self.assertIn("already used", next(candidate.rejected for candidate in ranked if candidate.repo == "mine/used"))

    def test_a_truncated_tree_cannot_be_submitted(self) -> None:
        gh = fake_gh([row("giant/mono", stars=1_500)], {"giant/mono": tree(1500, 300, 10)}, truncated={"giant/mono"})
        ranked = find_submittable_repos(["Python"], need=1, gh_json=gh, log=lambda _m: None, now=NOW)
        self.assertEqual([candidate for candidate in ranked if not candidate.rejected], [])
        self.assertIn("too large", ranked[0].rejected)

    def test_repos_are_measured_side_by_side_and_logged_in_order(self) -> None:
        names = [f"deep/r{i}" for i in range(3)]
        gh = fake_gh(
            [row(name, stars=700 + index) for index, name in enumerate(names)],
            {name: tree(1500, 300, 10) for name in names},
        )
        barrier = threading.Barrier(3, timeout=5)

        def overlapping(args):
            if args[0] == "api" and "/git/trees/" in args[1]:
                barrier.wait()
            return gh(args)

        logs: list[str] = []
        find_submittable_repos(["Python"], need=3, gh_json=overlapping, log=logs.append, now=NOW)
        measured = [line.split(":")[0].strip() for line in logs if "depth" in line]
        self.assertEqual(measured, names)


if __name__ == "__main__":
    unittest.main()
