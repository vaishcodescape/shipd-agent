# Repo/task discovery and idea difficulty checks (fake `gh`, real response shapes).

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from contribute.create import assess_idea, auto_pick, rank_ideas
from contribute.discover import (
    Depth,
    cached_repo_ranking,
    classify_issue,
    discover,
    discover_enough,
    measure_depth,
    save_discovery,
    search_repos,
)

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


def go_tree(src_files: int, test_files: int, dirs: int, ext: str = "go") -> list[str]:
    paths = [f"pkg{i % dirs}/sub{(i // dirs) % 3}/file{i}.{ext}" for i in range(src_files)]
    paths += [f"pkg{i % dirs}/file{i}_test.{ext}" for i in range(test_files)]
    paths += [f"vendor/x/v{i}.{ext}" for i in range(500)]  # noise, never counted
    paths += ["README.md", f"docs/guide.{ext}"]
    return paths


def py_tree(src_files: int, test_files: int, dirs: int) -> list[str]:
    return go_tree(src_files, test_files, dirs, ext="py")


class DepthTests(unittest.TestCase):
    def test_measures_and_ignores_noise(self) -> None:
        depth = measure_depth(go_tree(300, 60, 6), "Go")
        self.assertEqual(depth.source_files, 300)
        self.assertEqual(depth.test_files, 60)
        self.assertEqual(depth.packages, 18)  # 6 top dirs × 3 sub dirs
        self.assertEqual(depth.subsystems, 6)
        self.assertIsNone(depth.too_thin())

    def test_single_root_layout_counts_second_level_areas(self) -> None:
        paths = [f"src/{area}/f{i}.rs" for area in ("parser", "planner", "exec") for i in range(20)]
        self.assertEqual(measure_depth(paths, "Rust").subsystems, 3)

    def test_thin_repos_rejected(self) -> None:
        self.assertIn("source files", measure_depth(go_tree(50, 40, 5), "Go").too_thin())
        self.assertIn("test files", measure_depth(go_tree(400, 3, 8), "Go").too_thin())
        self.assertIsNone(Depth(truncated=True).too_thin())

    def test_deeper_scores_higher(self) -> None:
        shallow = measure_depth(go_tree(150, 20, 2), "Go").score
        deep = measure_depth(go_tree(1500, 300, 10), "Go").score
        self.assertLess(shallow, deep)
        self.assertLessEqual(deep, 100)

    def test_slow_builds_rank_below_equally_deep_fast_ones(self) -> None:
        from contribute.discover import RepoCandidate, build_cost

        def cand(language: str, depth: Depth) -> RepoCandidate:
            return RepoCandidate(repo=f"a/{language}", language=language, stars=900, license="MIT",
                                 pushed_at="", default_branch="main", depth=depth)

        depth = measure_depth(go_tree(1500, 300, 10), "Go")
        python, rust = cand("Python", depth), cand("Rust", depth)
        self.assertLess(rust.score, python.score)
        self.assertLess(python.build_cost, 0.1 + 1e-9)
        # A huge (truncated) Rust workspace: the worst case, ~0.9.
        self.assertEqual(build_cost("Rust", Depth(truncated=True)), 0.9)
        self.assertLess(build_cost("Rust", Depth(source_files=150)), build_cost("Rust", depth))


class IssueTests(unittest.TestCase):
    def test_any_pr_state_rules_it_out(self) -> None:
        for state in ("OPEN", "MERGED", "CLOSED"):
            self.assertIsNone(classify_issue(issue("Support vertical fold", ["enhancement"], [(9, state)])))

    def test_feature_without_pr_kept(self) -> None:
        o = classify_issue(issue("Two-way sync", ["enhancement", "accepted"], reactions=48, comments=49))
        self.assertIsNotNone(o)
        self.assertTrue(o.accepted)

    def test_exclusions(self) -> None:
        for title, labels in [
            ("Crash on startup", ["bug"]),
            ("Add a helper", ["good first issue"]),
            ("Add X", ["wontfix"]),
            ("Support For Windows Containers", ["accepted"]),
            ("[Support]: Broken login page", ["accepted"]),
            ("[UX] UI: Real-time status", ["enhancement"]),
            ("Why is this slow?", []),  # not a feature request
            ("QPS drop and duration Increased when full scan", ["enhancement"]),  # perf: not deterministic
            ("Apply duration becomes high after evicting entries", ["enhancement"]),
        ]:
            self.assertIsNone(classify_issue(issue(title, labels)), title)

    def test_undecided_ranks_below_accepted(self) -> None:
        undecided = classify_issue(issue("Add fold", ["enhancement", "needs decision"], comments=30))
        accepted = classify_issue(issue("Add fold", ["enhancement", "accepted"], comments=30))
        self.assertLess(undecided.score, accepted.score)


def fake_gh(search_rows, trees, issues):
    calls = []

    def gh_json(args):
        calls.append(args)
        if args[:2] == ["search", "repos"]:
            return search_rows
        if args[0] == "api" and "/git/trees/" in args[1]:
            repo = args[1].split("/")[1] + "/" + args[1].split("/")[2]
            return {"tree": [{"path": p, "type": "blob"} for p in trees[repo]], "truncated": False}
        if args[:2] == ["api", "graphql"]:
            owner = next(a for a in args if a.startswith("owner=")).split("=", 1)[1]
            return {"data": {"repository": {"issues": {"nodes": issues.get(owner, [])}}}}
        raise AssertionError(args)

    gh_json.calls = calls  # type: ignore[attr-defined]
    return gh_json


def row(name, *, license="mit", fork=False, language="Python"):
    return {"fullName": name, "stargazersCount": 3000, "license": {"key": license}, "language": language,
            "pushedAt": "2026-11-01T00:00:00Z", "isFork": fork, "isArchived": False, "defaultBranch": "main"}


class SearchTests(unittest.TestCase):
    def test_filters_blocklist_forks_licenses_languages(self) -> None:
        rows = [row("deep/engine"), row("apache/kafka"), row("x/fork", fork=True),
                row("x/gpl", license="gpl-3.0"), row("x/ruby", language="Ruby"), row("x/rust", language="Rust")]
        gh = fake_gh(rows, {}, {})
        found = search_repos("Python", gh_json=gh, now=NOW)
        self.assertEqual([c.repo for c in found], ["deep/engine"])
        args = gh.calls[0]
        self.assertIn("pushed:>=2025-11-21", args)
        self.assertEqual(args[args.index("--stars") + 1], "500..60000")

    def test_discover_ranks_by_depth_and_rejects_thin(self) -> None:
        rows = [row("deep/engine"), row("thin/lib"), row("mid/tool"), row("mine/used")]
        trees = {
            "deep/engine": py_tree(1500, 300, 10),
            "thin/lib": py_tree(40, 10, 2),
            "mid/tool": py_tree(200, 30, 4),
        }
        issues = {"deep": [issue("Add distinct aggregations", ["enhancement", "accepted"], reactions=10)]}
        gh = fake_gh(rows, trees, issues)
        ranked = discover(["Python"], exclude={"mine/used"}, gh_json=gh, log=lambda m: None)
        kept = [c.repo for c in ranked if not c.rejected]
        self.assertEqual(kept, ["deep/engine", "mid/tool"])
        rejected = {c.repo: c.rejected for c in ranked if c.rejected}
        self.assertIn("source files", rejected["thin/lib"])
        self.assertIn("already used", rejected["mine/used"])
        self.assertEqual(ranked[0].opportunities[0].title, "Add distinct aggregations")

    def test_repos_are_measured_side_by_side_and_logged_in_order(self) -> None:
        import threading

        names = [f"deep/r{i}" for i in range(3)]
        trees = {n: py_tree(1500, 300, 10) for n in names}
        inner = fake_gh([row(n) for n in names], trees, {})
        barrier = threading.Barrier(3, timeout=5)  # only passes if 3 tree fetches overlap

        def gh(args):
            if args[0] == "api" and "/git/trees/" in args[1]:
                barrier.wait()
            return inner(args)

        logs: list[str] = []
        discover(["Python"], gh_json=gh, log=logs.append)
        measured = [line.split(":")[0].strip() for line in logs if "depth" in line]
        self.assertEqual(measured, names)


def paged_gh(search_rows, trees):
    """Fake `gh` whose search honours --limit, like GitHub's ranked pages."""
    calls = []

    def gh_json(args):
        calls.append(args)
        if args[:2] == ["search", "repos"]:
            return search_rows[: int(args[args.index("--limit") + 1])]
        if args[0] == "api" and "/git/trees/" in args[1]:
            repo = args[1].split("/")[1] + "/" + args[1].split("/")[2]
            return {"tree": [{"path": p, "type": "blob"} for p in trees[repo]], "truncated": False}
        if args[:2] == ["api", "graphql"]:
            return {"data": {"repository": {"issues": {"nodes": []}}}}
        raise AssertionError(args)

    gh_json.calls = calls  # type: ignore[attr-defined]
    return gh_json


class DiscoverEnoughTests(unittest.TestCase):
    def test_searches_wider_until_enough_usable_repos(self) -> None:
        rows = [row(f"thin/lib{i}") for i in range(4)] + [row("deep/a"), row("deep/b")]
        trees = {f"thin/lib{i}": py_tree(40, 10, 2) for i in range(4)}
        trees |= {"deep/a": py_tree(1500, 300, 10), "deep/b": py_tree(800, 100, 8)}
        gh = paged_gh(rows, trees)
        ranked = discover_enough(2, ["Python"], per_language=2, gh_json=gh, log=lambda m: None)
        self.assertEqual([c.repo for c in ranked if not c.rejected], ["deep/a", "deep/b"])
        limits = [a[a.index("--limit") + 1] for a in gh.calls if a[:2] == ["search", "repos"]]
        self.assertEqual(limits, ["2", "4", "8"])
        # Each repo's tree is fetched once, not once per round.
        trees_fetched = [a[1] for a in gh.calls if a[0] == "api" and "/git/trees/" in a[1]]
        self.assertEqual(len(trees_fetched), len(set(trees_fetched)))
        self.assertEqual(len(ranked), 6)

    def test_stops_when_github_has_no_more(self) -> None:
        gh = paged_gh([row("thin/lib")], {"thin/lib": py_tree(40, 10, 2)})
        ranked = discover_enough(3, ["Python"], per_language=1, max_per_language=64,
                                 gh_json=gh, log=lambda m: None)
        self.assertEqual([c.repo for c in ranked if not c.rejected], [])
        self.assertEqual(sum(1 for a in gh.calls if a[:2] == ["search", "repos"]), 2)


class CacheTests(unittest.TestCase):
    def test_cache_fresh_then_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CONTRIBUTIONS_DIR": tmp}):
            gh = fake_gh([row("deep/engine")], {"deep/engine": py_tree(1500, 300, 10)}, {})
            save_discovery(discover(["Python"], gh_json=gh, log=lambda m: None), ["Python"])
            self.assertEqual(cached_repo_ranking(), ["deep/engine"])
            self.assertIsNone(cached_repo_ranking(now=datetime.now(timezone.utc) + timedelta(days=2)))

    def test_cached_ranking_drops_languages_no_longer_submitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CONTRIBUTIONS_DIR": tmp}):
            gh = fake_gh([row("deep/engine"), row("old/rust", language="Rust")],
                         {"deep/engine": py_tree(1500, 300, 10)}, {})
            candidates = discover(["Python"], gh_json=gh, log=lambda m: None)
            rust = candidates[0].__class__(repo="old/rust", stars=3000, license="MIT", language="Rust",
                                           default_branch="main", pushed_at="2026-11-01T00:00:00Z")
            save_discovery(candidates + [rust], ["Python", "Rust"])
            self.assertEqual(cached_repo_ranking(), ["deep/engine"])

    def test_cache_from_other_languages_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CONTRIBUTIONS_DIR": tmp}):
            save_discovery([], ["Rust"])
            self.assertEqual(cached_repo_ranking(), [])
            self.assertIsNone(cached_repo_ranking(languages=["TypeScript", "Python"]))


class IdeaDifficultyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        for path in ("query/logicalplan", "query/physicalplan", "sqlparse"):
            (self.repo / path).mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def idea(self, **overrides) -> dict:
        base = {"title": "t", "difficulty": 5, "files_touched": 10, "duplicate_hits": 0,
                "subsystems": ["query/logicalplan", "query/physicalplan", "sqlparse"]}
        return {**base, **overrides}

    def test_verified_cross_cutting_idea_keeps_rating(self) -> None:
        assessed = assess_idea(self.repo, self.idea())
        self.assertEqual(assessed["effective_difficulty"], 5)
        self.assertEqual(assessed["areas"], ["query", "sqlparse"])
        self.assertEqual(assessed["difficulty_notes"], [])

    def test_unverifiable_or_narrow_claims_rated_down(self) -> None:
        narrow = assess_idea(self.repo, self.idea(subsystems=["sqlparse"], files_touched=2))
        self.assertEqual(narrow["effective_difficulty"], 3)
        invented = assess_idea(self.repo, self.idea(subsystems=["planner/", "executor/", "sqlparse"]))
        self.assertEqual(invented["effective_difficulty"], 3)
        self.assertIn("don't exist", invented["difficulty_notes"][0])

    def test_ranking_and_auto_pick_bar(self) -> None:
        ideas = rank_ideas([
            {"effective_difficulty": 3, "duplicate_hits": 0},
            {"effective_difficulty": 5, "duplicate_hits": 4},
            {"effective_difficulty": 5, "duplicate_hits": 1},
        ])
        self.assertEqual([(i["effective_difficulty"], i["duplicate_hits"]) for i in ideas], [(5, 1), (5, 4), (3, 0)])
        self.assertEqual(auto_pick(ideas), 0)
        self.assertIsNone(auto_pick([{"effective_difficulty": 3, "duplicate_hits": 0}]))
        with patch.dict(os.environ, {"CONTRIB_MIN_DIFFICULTY": "3"}):
            self.assertEqual(auto_pick([{"effective_difficulty": 3, "duplicate_hits": 0}]), 0)


if __name__ == "__main__":
    unittest.main()
