# Contributor CLI parsing and offline commands (no Shipd, no network).

from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

import subprocess

from contribute.cli import build_parser, find_challenge_id, main
from contribute.state import Contribution


class ParserTests(unittest.TestCase):
    def test_every_command_parses(self) -> None:
        parser = build_parser()
        for argv in (
            ["doctor"],
            ["check-repo", "acme/widgets"],
            ["new", "acme/widgets"],
            ["list"],
            ["status", "x"],
            ["push", "x"],
            ["gates", "x", "--skip-docker-gate", "--flaky-repeats", "2"],
            ["run", "x", "--auto", "--token-budget", "200", "--fast", "--skip-docker-gate"],
            ["batch", "--count", "3", "--parallel", "2", "--auto", "--auto-submit"],
            ["batch", "--count", "2", "--repos", "a/b,c/d", "--critic-rounds", "1"],
            ["create", "x", "--auto", "--critic-rounds", "3", "--skip-docker-gate"],
            ["discover", "--language", "TypeScript", "--language", "Python", "--per-language", "5", "--max-stars", "20000"],
            ["revise", "x", "--feedback-file", "notes.txt", "--critic-rounds", "1"],
            ["rollout-plan", "x"],
            ["record-run", "x", "--agent", "orion", "--result", "pass", "--sequence", "300000"],
        ):
            parser.parse_args(argv)

    def test_run_defaults_ask_and_launch_rollouts_at_once(self) -> None:
        args = build_parser().parse_args(["run", "x"])
        self.assertFalse(args.auto)
        self.assertFalse(args.token_saver)  # all rollouts in one launch
        self.assertFalse(args.auto_submit)
        self.assertFalse(args.skip_docker_gate)
        self.assertIsNone(args.token_budget)

    def test_find_challenge_id(self) -> None:
        cid = "kh7b08cv3dvbrctshpd7d0cbq98jm3dp"
        self.assertEqual(find_challenge_id({"challengeId": cid}), cid)
        self.assertEqual(find_challenge_id({"data": [{"x": 1}, {"problem": {"id": cid}}]}), cid)
        self.assertIsNone(find_challenge_id({"id": "short"}))


class OfflineCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"CONTRIBUTIONS_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv: str) -> tuple[int, str]:
        out = StringIO()
        with redirect_stdout(out):
            code = main(list(argv))
        return code, out.getvalue()

    def test_blocked_repo_rejected_offline(self) -> None:
        code, out = self.run_cli("check-repo", "https://github.com/apache/kafka")
        self.assertEqual(code, 1)
        self.assertIn("blocklist", out)

    def test_record_run_then_plan(self) -> None:
        Contribution(id="c1", repo="acme/widgets").save()
        code, out = self.run_cli("record-run", "c1", "--agent", "nova", "--result", "fail")
        self.assertEqual(code, 0)
        self.assertIn("Next: 1 Orion run (16 tokens)", out)

    def test_batch_without_count_or_terminal_fails_cleanly(self) -> None:
        with patch("contribute.cli.ask", return_value=""):
            code, out = self.run_cli("batch")
        self.assertEqual(code, 1)
        self.assertIn("--count", out)

    def test_no_command_asks_only_the_count_then_runs_unattended(self) -> None:
        with patch("contribute.cli.ask", return_value="2") as ask, \
                patch("contribute.cli.cmd_batch", return_value=0) as batch:
            code, _ = self.run_cli()
        self.assertEqual(code, 0)
        ask.assert_called_once()
        self.assertIn("How many submissions", ask.call_args.args[0])
        args = batch.call_args.args[0]
        self.assertEqual(args.count, 2)
        self.assertTrue(args.auto)
        self.assertTrue(args.auto_submit)
        self.assertEqual(args.repos, "")
        self.assertEqual(args.critic_rounds, 2)

    def test_no_command_without_terminal_fails_cleanly(self) -> None:
        with patch("contribute.cli.ask", return_value=""), \
                patch("contribute.cli.cmd_batch") as batch:
            code, out = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("--count", out)
        batch.assert_not_called()

    def test_batch_needing_content_stops_without_llm(self) -> None:
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value="no API key"), \
                patch("contribute.cli.discovered_repos") as discover:
            code, out = self.run_cli("batch", "--count", "1", "--auto")
        self.assertEqual(code, 1)
        self.assertIn("need the LLM", out)
        discover.assert_not_called()

    def test_discovered_repos_searches_github_when_cache_runs_short(self) -> None:
        from contribute.cli import discovered_repos
        from contribute.discover import RepoCandidate

        found = [RepoCandidate(repo=r, language="Python", stars=3000, license="MIT",
                               pushed_at="2026-11-01T00:00:00Z", default_branch="main")
                 for r in ("acme/a", "acme/b", "acme/c")]
        with patch("contribute.discover.cached_repo_ranking", return_value=["acme/used", "acme/a"]), \
                patch("contribute.discover.discover_enough", return_value=found) as search, \
                patch("contribute.discover.save_discovery") as save, \
                redirect_stdout(StringIO()):
            repos = discovered_repos(2, used={"acme/used"})
        self.assertEqual(repos, ["acme/a", "acme/b", "acme/c"])  # the rest are spares
        self.assertEqual(search.call_args.args[0], 2)
        self.assertEqual(search.call_args.kwargs["exclude"], {"acme/used"})
        save.assert_called_once()

    def test_discovered_repos_reuses_a_cache_with_enough(self) -> None:
        from contribute.cli import discovered_repos

        with patch("contribute.discover.cached_repo_ranking", return_value=["acme/a", "acme/b"]), \
                patch("contribute.discover.discover_enough") as search:
            self.assertEqual(discovered_repos(2, used=set()), ["acme/a", "acme/b"])
        search.assert_not_called()

    def test_auto_budget_is_one_more_attempt_after_earlier_spend(self) -> None:
        c = Contribution(id="acme-widgets-1", repo="acme/widgets")
        c.record_spend("first attempt", 194.5)
        c.save()
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.Pipeline") as pipeline:
            pipeline.return_value.run.return_value.ok = True
            pipeline.return_value.run.return_value.options = []
            self.run_cli("run", c.id, "--auto")
        gate = pipeline.call_args.args[2]
        self.assertEqual(gate.budget, 194.5 + 162.5)

    def test_batch_runs_one_agent_per_contribution(self) -> None:
        from contribute.create import CreateResult

        for i, language in enumerate(("Python", "TypeScript", "Rust")):
            c = Contribution(id=f"acme-widgets-{i}", repo=f"acme/w{i}", stage="created")
            c.artifacts_dir.mkdir(parents=True)
            c.artifact("task.json").write_text(json.dumps({"language": language}))
            c.save()
        seen: list[str] = []

        def creator(c, **kwargs):
            seen.append(c.id)
            done = type("Run", (), {})()
            done.run = lambda: CreateResult(True, "content ready")
            return done

        outcome = type("Outcome", (), {"ok": True, "message": "submitted", "options": []})()
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.prefetch_base_images"), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.make_creator", side_effect=creator), \
                patch("contribute.cli.Pipeline") as pipeline:
            pipeline.return_value.run.return_value = outcome
            code, out = self.run_cli("batch", "--count", "2", "--auto", "--auto-submit")
        self.assertEqual(code, 0, out)
        # The unfinished Rust contribution is not resumed.
        self.assertEqual(sorted(seen), ["acme-widgets-0", "acme-widgets-1"])
        self.assertEqual(pipeline.call_count, 2)
        repos = {call.args[0].repo for call in pipeline.call_args_list}
        self.assertEqual(repos, {"acme/w0", "acme/w1"})

    def test_batch_skips_a_repo_that_fails_to_clone(self) -> None:
        clone_error = subprocess.CalledProcessError(128, ["git", "clone", "x"])
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.prefetch_base_images"), \
                patch("contribute.cli.start_contribution", side_effect=[clone_error, None]) as start:
            code, out = self.run_cli("batch", "--count", "2", "--auto", "--repos", "a/broken,b/fine")
        self.assertEqual(start.call_count, 2)  # kept going after the failed clone
        self.assertIn("Skipping a/broken", out)
        self.assertEqual(code, 1)

    def test_missing_contribution_is_an_error_not_a_crash(self) -> None:
        code, out = self.run_cli("status", "nope")
        self.assertEqual(code, 1)
        self.assertIn("No contribution", out)


if __name__ == "__main__":
    unittest.main()
