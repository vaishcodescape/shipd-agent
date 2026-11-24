# Contributor CLI parsing and offline commands (no Shipd, no network).

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from contribute.state import STOP_REQUESTED, StopRequested

import subprocess

from contribute.cli import batch_preflight, build_parser, find_challenge_id, main
from contribute.create import CreateResult
from contribute.pipeline import Outcome
from contribute.state import Contribution, load_contribution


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
        # A low host disk would make batch prune the real Docker build cache.
        self.disk = patch("contribute.cli.free_disk_warning", return_value=None)
        self.disk.start()
        # Batch preflight would run the real docker, gh and shipd.
        self.preflight = patch("contribute.cli.batch_preflight", return_value=[])
        self.preflight.start()

    def tearDown(self) -> None:
        self.preflight.stop()
        self.disk.stop()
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
        self.assertEqual(gate.budget, 194.5 + 170.5)

    def test_batch_runs_one_agent_per_contribution(self) -> None:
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
                patch("contribute.cli.start_contribution", side_effect=[clone_error, None]) as start:
            code, out = self.run_cli("batch", "--count", "2", "--auto", "--repos", "a/broken,b/fine")
        self.assertEqual(start.call_count, 2)  # kept going after the failed clone
        self.assertIn("Skipping a/broken", out)
        self.assertEqual(code, 1)

    def test_batch_replaces_a_broken_repo_while_the_other_worker_is_running(self) -> None:
        replacement_started = threading.Event()

        def start(repo, **kwargs):
            c = Contribution(id=repo.replace("/", "-"), repo=repo)
            c.save()
            return c

        def create(c, **kwargs):
            def run():
                if c.repo == "a/broken":
                    return CreateResult(False, "build failed", retry_repo=True)
                if c.repo == "a/slow" and not replacement_started.wait(5):
                    return CreateResult(False, "replacement did not start while the slow job was running")
                if c.repo == "a/spare":
                    replacement_started.set()
                return CreateResult(True, "ready")
            return SimpleNamespace(run=run)

        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.discovered_repos", side_effect=[
                    ["a/broken", "a/slow"], ["a/spare"],
                ]) as discover, \
                patch("contribute.cli.start_contribution", side_effect=start), \
                patch("contribute.cli.make_creator", side_effect=create), \
                patch("contribute.cli.Pipeline") as pipeline:
            pipeline.return_value.run.return_value = Outcome(done=True, ok=True, message="submitted")
            code, out = self.run_cli("batch", "--count", "2", "--auto", "--repo-retries", "1")
        self.assertEqual(code, 0, out)
        self.assertIn("2/2 submitted", out)
        self.assertIn("of 341 shared tokens used", out)
        self.assertEqual(discover.call_args.kwargs["used"], {"a/broken", "a/slow"})
        self.assertTrue(load_contribution("a-broken").batch_failure)
        self.assertEqual(len({id(call.args[2].shared) for call in pipeline.call_args_list}), 1)

    def test_batch_reports_the_original_target_when_repos_run_out(self) -> None:
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.discovered_repos") as discover, \
                patch("contribute.cli.start_contribution", return_value=Contribution(id="one", repo="a/one")) as start, \
                patch("contribute.cli.make_creator") as creator, \
                patch("contribute.cli.Pipeline") as pipeline:
            creator.return_value.run.return_value = CreateResult(True, "ready")
            pipeline.return_value.run.return_value = Outcome(done=True, ok=True)
            code, out = self.run_cli("batch", "--count", "2", "--auto", "--repos", "A/One,https://github.com/a/one")
        self.assertEqual(code, 1, out)
        self.assertIn("1/2 submitted", out)
        start.assert_called_once()
        discover.assert_not_called()

    def test_batch_preserves_drafts_and_respects_the_retry_limit(self) -> None:
        for options, draft in ((["--repo-retries", "0"], ""), ([], "existing-draft")):
            with self.subTest(options=options, draft=draft):
                c = Contribution(id="one", repo="a/one", challenge_id=draft)
                with patch("contribute.cli.ShipdCli.available", return_value=True), \
                        patch("contribute.cli.follow_up_submitted", return_value=[]), \
                        patch("contribute.cli.llm_setup_error", return_value=None), \
                        patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                        patch("contribute.cli.start_contribution", return_value=c) as start, \
                        patch("contribute.cli.make_creator") as creator:
                    creator.return_value.run.return_value = CreateResult(False, "local failure", retry_repo=True)
                    code, out = self.run_cli("batch", "--count", "1", "--auto", "--repos", "a/one,a/spare", *options)
                self.assertEqual(code, 1, out)
                start.assert_called_once()

    def test_batch_resumes_the_same_contribution_after_transient_trouble(self) -> None:
        failures = (
            CreateResult(False, "Docker build interrupted; resume to retry", transient=True),
            RuntimeError("anthropic.InternalServerError: overloaded"),
        )
        for failure in failures:
            with self.subTest(failure=failure):
                c = Contribution(id=f"one-{type(failure).__name__}", repo="a/one")
                with patch("contribute.cli.ShipdCli.available", return_value=True), \
                        patch("contribute.cli.follow_up_submitted", return_value=[]), \
                        patch("contribute.cli.llm_setup_error", return_value=None), \
                        patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                        patch("contribute.cli.free_disk_warning", return_value=None), \
                        patch("contribute.cli.pause", return_value=False) as sleep, \
                        patch("contribute.cli.start_contribution", return_value=c) as start, \
                        patch("contribute.cli.make_creator") as creator:
                    creator.return_value.run.side_effect = [failure, CreateResult(False, "local failure", retry_repo=True)]
                    code, out = self.run_cli("batch", "--count", "1", "--auto", "--repos", "a/one",
                                             "--repo-retries", "0")
                self.assertEqual(code, 1, out)
                start.assert_called_once()  # same clone, resumed
                self.assertEqual(creator.return_value.run.call_count, 2)
                sleep.assert_called_once_with(60)

    def test_batch_gives_up_after_the_transient_retries(self) -> None:
        c = Contribution(id="one", repo="a/one")
        stuck = CreateResult(False, "Docker build interrupted; resume to retry", transient=True)
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.free_disk_warning", return_value=None), \
                patch("contribute.cli.pause", return_value=False), \
                patch("contribute.cli.start_contribution", return_value=c) as start, \
                patch("contribute.cli.make_creator") as creator:
            creator.return_value.run.return_value = stuck
            code, out = self.run_cli("batch", "--count", "1", "--auto", "--repos", "a/one,a/two")
        self.assertEqual(code, 1, out)
        self.assertEqual(creator.return_value.run.call_count, 3)  # first try + 2 resumes
        start.assert_called_once()  # Docker trouble does not burn the next repo

    def test_a_stop_during_the_resume_wait_does_not_start_the_work_again(self) -> None:
        c = Contribution(id="one", repo="a/one")
        stuck = CreateResult(False, "Docker build interrupted; resume to retry", transient=True)

        def stop_while_waiting(seconds):
            STOP_REQUESTED.set()
            return True

        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.free_disk_warning", return_value=None), \
                patch("contribute.cli.pause", side_effect=stop_while_waiting), \
                patch("contribute.cli.start_contribution", return_value=c), \
                patch("contribute.cli.make_creator") as creator:
            creator.return_value.run.return_value = stuck
            try:
                code, out = self.run_cli("batch", "--count", "1", "--auto", "--repos", "a/one,a/two")
            finally:
                STOP_REQUESTED.clear()
        self.assertEqual(creator.return_value.run.call_count, 1)
        self.assertEqual(code, 130, out)
        self.assertEqual(c.failed_batches, 0)  # a stop is not a failure

    def test_resumes_that_all_fail_are_remembered_and_progress_clears_them(self) -> None:
        c = Contribution(id="one", repo="a/one")
        stuck = CreateResult(False, "Docker build interrupted; resume to retry", transient=True)
        for result, expected in ((stuck, 1), (stuck, 2), (CreateResult(False, "local failure", retry_repo=True), 2)):
            with patch("contribute.cli.ShipdCli.available", return_value=True), \
                    patch("contribute.cli.follow_up_submitted", return_value=[]), \
                    patch("contribute.cli.llm_setup_error", return_value=None), \
                    patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                    patch("contribute.cli.free_disk_warning", return_value=None), \
                    patch("contribute.cli.pause", return_value=False), \
                    patch("contribute.cli.start_contribution", return_value=c), \
                    patch("contribute.cli.make_creator") as creator:
                creator.return_value.run.return_value = result
                self.run_cli("batch", "--count", "1", "--auto", "--repos", "a/one", "--repo-retries", "0")
            self.assertEqual(load_contribution("one").failed_batches, expected)

    def test_a_discovery_error_is_retried_before_the_batch_runs_out_of_repos(self) -> None:
        c = Contribution(id="one", repo="a/one")
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.pause", return_value=False) as waited, \
                patch("contribute.cli.discovered_repos", side_effect=[RuntimeError("gh: HTTP 502"), ["a/one"]]), \
                patch("contribute.cli.start_contribution", return_value=c) as start, \
                patch("contribute.cli.make_creator") as creator, \
                patch("contribute.cli.Pipeline") as pipeline:
            creator.return_value.run.return_value = CreateResult(True, "Content ready")
            pipeline.return_value.run.return_value = Outcome(done=True, ok=True)
            code, out = self.run_cli("batch", "--count", "1", "--auto")
        self.assertEqual(code, 0, out)
        start.assert_called_once_with("a/one", log=unittest.mock.ANY)
        waited.assert_called_once()
        self.assertIn("GitHub discovery failed", out)

    def test_a_resume_keeps_its_budget_and_its_one_repair(self) -> None:
        c = Contribution(id="one", repo="a/one")
        runs = []

        def run():
            runs.append(pipeline.return_value.check_repair_attempted)
            if len(runs) == 1:
                c.record_spend("prechecks", 40, content="h")
                pipeline.return_value.check_repair_attempted = True  # the run used its repair
                return Outcome(done=True, message="socket hang up", transient=True)
            return Outcome(done=True, ok=True)

        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.free_disk_warning", return_value=None), \
                patch("contribute.cli.pause", return_value=False), \
                patch("contribute.cli.start_contribution", return_value=c), \
                patch("contribute.cli.make_creator") as creator, \
                patch("contribute.cli.SpendGate") as gate, \
                patch("contribute.cli.Pipeline") as pipeline:
            creator.return_value.run.return_value = CreateResult(True, "Content ready")
            pipeline.return_value.run.side_effect = run
            code, out = self.run_cli("batch", "--count", "1", "--auto", "--repos", "a/one")
        self.assertEqual(code, 0, out)
        budgets = [call.kwargs["budget"] for call in gate.call_args_list]
        self.assertEqual(len(budgets), 2)
        self.assertEqual(budgets[0], budgets[1])  # not raised by the 40 tokens already spent
        self.assertEqual(runs, [False, True])  # the resume knows the repair was used

    def test_batch_stops_before_cloning_when_the_disk_stays_full(self) -> None:
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.free_disk_warning", return_value="Only 2.0 GB free"), \
                patch("contribute.cli.free_gb", return_value=2.0), \
                patch("contribute.cli.reclaim_disk") as reclaim, \
                patch("contribute.cli.start_contribution") as start:
            code, out = self.run_cli("batch", "--count", "1", "--auto", "--repos", "a/one")
        self.assertEqual(code, 1)
        reclaim.assert_called_once()
        start.assert_not_called()
        self.assertIn("Still under 5 GB free", out)

    def test_a_stop_request_ends_the_batch_without_resuming_or_new_repos(self) -> None:
        c = Contribution(id="one", repo="a/one")

        def stopped():
            STOP_REQUESTED.set()
            raise StopRequested("Stopped by request; resume to continue from the last saved step.")

        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.pause", return_value=False) as sleep, \
                patch("contribute.cli.start_contribution", return_value=c) as start, \
                patch("contribute.cli.make_creator") as creator:
            creator.return_value.run.side_effect = stopped
            try:
                code, out = self.run_cli("batch", "--count", "2", "--parallel", "1", "--auto",
                                         "--repos", "a/one,a/two")
            finally:
                STOP_REQUESTED.clear()
        self.assertEqual(code, 130, out)
        start.assert_called_once()  # the second slot never started a repo
        sleep.assert_not_called()
        self.assertIn("Run the batch again to resume", out)

    def test_preflight_reports_what_would_stop_the_batch_midway(self) -> None:
        self.preflight.stop()
        try:
            cli = SimpleNamespace(whoami=lambda: {"daysLeft": 0.4})
            with patch("contribute.cli._tool_ok", side_effect=lambda argv: argv[0] != "docker"):
                problems = batch_preflight(cli)
        finally:
            self.preflight.start()
        self.assertEqual(len(problems), 2)
        self.assertIn("Docker is not running", problems[0])
        self.assertIn("expires within a day", problems[1])

    def test_batch_stops_before_cloning_when_preflight_fails(self) -> None:
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.batch_preflight", return_value=["Docker is not running: start it."]), \
                patch("contribute.cli.start_contribution") as start:
            code, out = self.run_cli("batch", "--count", "1", "--auto", "--repos", "a/one")
        self.assertEqual(code, 1)
        start.assert_not_called()
        self.assertIn("Docker is not running", out)

    def test_missing_contribution_is_an_error_not_a_crash(self) -> None:
        code, out = self.run_cli("status", "nope")
        self.assertEqual(code, 1)
        self.assertIn("No contribution", out)

    # --- drafts and replacements -------------------------------------------------

    def test_draft_ids_accept_ids_and_page_urls(self) -> None:
        from contribute.cli import draft_ids

        self.assertEqual(
            draft_ids("abc, https://shipd.ai/quests/olympus/challenges/kh7ay0v5/ ,,def"),
            ["abc", "kh7ay0v5", "def"],
        )
        self.assertEqual(draft_ids(""), [])
        self.assertEqual(draft_ids(None), [])

    def test_draft_pool_hands_out_each_empty_draft_once(self) -> None:
        from contribute.cli import DraftPool
        from contribute.shipd_cli import ShipdCliError

        empty, full, broken, claimed = "a" * 32, "b" * 32, "c" * 32, "d" * 32
        Contribution(id="mine", repo="a/mine", challenge_id=claimed).save()

        class Cli:
            listed = 0

            def problems_list(self, *, status=None, limit=None):
                self.listed += 1
                return [{"_id": i, "title": "Untitled problem draft", "status": "draft", "_creationTime": n}
                        for n, i in enumerate((full, broken, claimed, empty))]

            def content(self, draft):
                if draft == broken:
                    raise ShipdCliError(["problems", "pull"], 1, "not found")
                return {"task": {"title": "Untitled problem draft", "language": "Go" if draft == full else ""},
                        "files": {}}

        cli, logs = Cli(), []
        pool = DraftPool(cli, log=logs.append)
        self.assertEqual(pool.take(), empty)  # the written, unreadable and already-used ones are skipped
        self.assertIsNone(pool.take())
        self.assertEqual(cli.listed, 1)  # discovered once per batch
        self.assertTrue(any("already has content" in line for line in logs))

    def test_draft_pool_named_drafts_come_first_and_listing_can_fail(self) -> None:
        from contribute.cli import DraftPool
        from contribute.shipd_cli import ShipdCliError

        class Cli:
            def problems_list(self, *, status=None, limit=None):
                raise ShipdCliError(["problems", "list"], 1, "socket hang up")

            def content(self, draft):
                return {"task": {"title": "x"}, "files": {}}

        pool = DraftPool(Cli(), ["named"], log=lambda m: None)
        self.assertEqual(pool.take(), "named")
        self.assertIsNone(pool.take())
        self.assertIsNone(DraftPool(Cli(), discover=False, log=lambda m: None).take())

    def test_repos_with_no_idea_do_not_use_up_the_retries(self) -> None:
        made = []

        def start(repo, log=None):
            made.append(repo)
            return Contribution(id=repo.replace("/", "-"), repo=repo)

        results = [CreateResult(False, "No idea reached the bar", retry_repo=True, early=True)] * 2 + \
                  [CreateResult(False, "The solution agent changed no files.", retry_repo=True)]
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.start_contribution", side_effect=start), \
                patch("contribute.cli.make_creator") as creator:
            creator.return_value.run.side_effect = results
            code, out = self.run_cli("batch", "--count", "1", "--auto", "--repos", "a/one,a/two,a/three,a/four",
                                     "--repo-retries", "0")
        self.assertEqual(code, 1, out)
        # Two free replacements for the idea-less repos; the real failure used the only attempt.
        self.assertEqual(made, ["a/one", "a/two", "a/three"])
        self.assertIn("no task worth building", out)

    def test_free_replacements_are_capped(self) -> None:
        from contribute.cli import MAX_EARLY_DROPS

        repos = [f"a/r{i}" for i in range(MAX_EARLY_DROPS + 4)]
        with patch("contribute.cli.ShipdCli.available", return_value=True), \
                patch("contribute.cli.follow_up_submitted", return_value=[]), \
                patch("contribute.cli.llm_setup_error", return_value=None), \
                patch("contribute.cli.llm_hooks", return_value=(None, None)), \
                patch("contribute.cli.start_contribution",
                      side_effect=lambda repo, log=None: Contribution(id=repo.replace("/", "-"), repo=repo)) as start, \
                patch("contribute.cli.make_creator") as creator:
            creator.return_value.run.return_value = CreateResult(False, "No idea reached the bar",
                                                                 retry_repo=True, early=True)
            code, out = self.run_cli("batch", "--count", "1", "--auto", "--repos", ",".join(repos),
                                     "--repo-retries", "1")
        self.assertEqual(code, 1, out)
        self.assertEqual(start.call_count, MAX_EARLY_DROPS + 2)  # free ones, then the paid attempts


class BatchResilienceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"CONTRIBUTIONS_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def contribution(self, **fields) -> Contribution:
        c = Contribution(id="acme-db-1", repo="acme/db", **fields)
        c.artifacts_dir.mkdir(parents=True, exist_ok=True)
        c.artifact("task.json").write_text(json.dumps({"language": "Python"}))
        c.save()
        return c

    def test_a_contribution_two_batches_gave_up_on_is_not_picked_up_again(self) -> None:
        from contribute.cli import MAX_FAILED_BATCHES, resumable

        self.assertTrue(resumable(self.contribution()))
        self.assertTrue(resumable(self.contribution(failed_batches=MAX_FAILED_BATCHES - 1)))
        self.assertFalse(resumable(self.contribution(failed_batches=MAX_FAILED_BATCHES)))

    def test_failed_batches_survive_a_save_and_older_states_load(self) -> None:
        from contribute.state import load_contribution

        c = self.contribution(failed_batches=1)
        self.assertEqual(load_contribution(c.id).failed_batches, 1)
        state = c.root / "state.json"
        raw = json.loads(state.read_text())
        del raw["failed_batches"]
        state.write_text(json.dumps(raw))
        self.assertEqual(load_contribution(c.id).failed_batches, 0)

    def test_a_clone_that_fails_leaves_no_directory_behind(self) -> None:
        from contribute.cli import start_contribution
        eligibility = SimpleNamespace(repo="acme/db", eligible=True, language="Python", default_branch="main",
                                      clone_url="file:///nonexistent/repo.git", format=lambda: "eligible")
        with patch("contribute.cli.check_repo_eligibility", return_value=eligibility):
            with self.assertRaises(subprocess.CalledProcessError):
                start_contribution("acme/db", log=lambda m: None)
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
