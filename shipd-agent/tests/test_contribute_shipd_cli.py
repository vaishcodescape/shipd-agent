# Unit tests for the Shipd CLI wrapper (mocked subprocess; never runs `shipd`).

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from contribute.shipd_cli import (
    ShipdCli,
    ShipdCliError,
    ShipdCliMissing,
    UnconfirmedSpend,
    can_submit,
    challenge_status,
    extract_feedback,
    format_mix,
    parse_agent_runs,
    parse_json_output,
    readiness_criteria,
)


class FakeRunner:
    def __init__(self, stdout: str = "{}", returncode: int = 0, stderr: str = "") -> None:
        self.calls: list[list[str]] = []
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


class ShipdCliTests(unittest.TestCase):
    def test_read_command_adds_quest_and_json(self) -> None:
        runner = FakeRunner('{"version": 3}')
        cli = ShipdCli(binary="shipd", runner=runner)
        self.assertEqual(cli.checks_view("ch1"), {"version": 3})
        self.assertEqual(
            runner.calls[0],
            ["shipd", "checks", "view", "ch1", "--quest", "olympus", "--json"],
        )

    def test_paid_steps_refuse_without_confirmation(self) -> None:
        runner = FakeRunner()
        cli = ShipdCli(runner=runner)
        for call in (
            lambda: cli.run_scope_gate("ch1"),
            lambda: cli.image_build("ch1"),
            lambda: cli.run_all_checks("ch1"),
            lambda: cli.run_check("ch1", "solutionQuality"),
            lambda: cli.runs_start("ch1", {"Nova": 1}),
            lambda: cli.run_trial_qa("ch1"),
            lambda: cli.submit("ch1"),
        ):
            with self.assertRaises(UnconfirmedSpend):
                call()
        self.assertEqual(runner.calls, [])

    def test_confirmed_runs_start_builds_mix(self) -> None:
        runner = FakeRunner()
        ShipdCli(runner=runner).runs_start("ch1", {"Nova": 1}, confirmed=True)
        self.assertIn("Nova:1", runner.calls[0])

    def test_submit_always_passes_yes(self) -> None:
        runner = FakeRunner()
        ShipdCli(runner=runner).submit("ch1", as_quest="olympus", confirm_submit=True)
        argv = runner.calls[0]
        self.assertIn("--yes", argv)
        self.assertEqual(argv[argv.index("--as") + 1], "olympus")

    def test_unknown_check_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ShipdCli(runner=FakeRunner()).run_check("ch1", "vibes", confirmed=True)

    def test_nonzero_exit_raises_with_meaning(self) -> None:
        runner = FakeRunner(stdout="", returncode=1, stderr="Run and pass the Scope Gate first")
        with self.assertRaises(ShipdCliError) as ctx:
            ShipdCli(runner=runner).run_all_checks("ch1", confirmed=True)
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertIn("Scope Gate", str(ctx.exception))

    def test_missing_binary(self) -> None:
        def missing(argv, **kwargs):
            raise FileNotFoundError(argv[0])

        with self.assertRaises(ShipdCliMissing) as ctx:
            ShipdCli(runner=missing).whoami()
        self.assertIn("npm install -g @shipd-ai/cli", str(ctx.exception))

    def test_pull_passes_directory(self) -> None:
        runner = FakeRunner()
        ShipdCli(runner=runner).pull("ch1", Path("/tmp/x"))
        self.assertEqual(runner.calls[0][:6], ["shipd", "problems", "pull", "ch1", "-d", "/tmp/x"])

    def test_readiness_criteria_from_checks_view(self) -> None:
        # Shape captured from `shipd checks view --json` on a fresh draft.
        view = {
            "readiness": {
                "canSubmit": False,
                "criteria": [
                    {"id": "prechecks", "label": "Prechecks", "status": "pending",
                     "detail": "not run yet", "stale": False},
                    {"id": "agentPassSequenceLength", "label": "Long Orion solves",
                     "status": "pending"},
                ],
            }
        }
        criteria = readiness_criteria(view)
        self.assertEqual([c.id for c in criteria], ["prechecks", "agentPassSequenceLength"])
        self.assertEqual(criteria[0].detail, "not run yet")
        self.assertEqual(criteria[1].detail, "")
        self.assertFalse(can_submit(view))
        self.assertEqual(readiness_criteria({}), [])

    def test_challenge_status(self) -> None:
        cases = {"draft": "draft", "submitted": "pending", "verifying": "pending",
                 "accepted": "accepted", "reverted": "returned", "changes_requested": "returned",
                 "Request Changes": "returned", "weird": "unknown"}
        for raw, expected in cases.items():
            self.assertEqual(challenge_status({"status": raw}), expected, raw)

    def test_extract_feedback_under_feedback_keys_only(self) -> None:
        payload = {
            "title": "A long title that is not feedback at all, honestly",
            "review": {"notes": "Tests pin the exact error string; the prompt never states it."},
            "revert": [{"reason": "Duplicate of an existing submission on the same repo."}],
        }
        text = extract_feedback(payload)
        self.assertIn("exact error string", text)
        self.assertIn("Duplicate", text)
        self.assertNotIn("title", text)

    def test_parse_runs_skips_stale_hinted_and_old_versions(self) -> None:
        payload = {"runs": [
            {"id": "a", "codename": "Nova", "status": "completed", "verdict": "fail", "version": 3},
            {"id": "b", "codename": "Nova", "status": "completed", "verdict": "pass", "version": 2},
            {"id": "c", "codename": "Orion", "status": "completed", "verdict": "pass", "stale": True},
            {"id": "d", "codename": "Vega", "status": "completed", "verdict": "fail", "hinted": True},
            {"id": "e", "codename": "Orion", "status": "running"},
        ]}
        parsed = parse_agent_runs(payload, current_version=3)
        self.assertEqual(parsed.ids, ["a"])
        self.assertEqual(parsed.in_flight, 1)

    def test_format_mix(self) -> None:
        self.assertEqual(format_mix({"Nova": 1, "Orion": 4}), "Nova:1,Orion:4")
        with self.assertRaises(ValueError):
            format_mix({"Nova": 0})
        with self.assertRaises(ValueError):
            format_mix({})


class Flaky:
    """Fails with ``errors`` first, then answers ``stdout``."""

    def __init__(self, errors: list[tuple[int, str]], stdout: str = "{}") -> None:
        self.errors = list(errors)
        self.stdout = stdout
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if self.errors:
            code, stderr = self.errors.pop(0)
            return subprocess.CompletedProcess(argv, code, "", stderr)
        return subprocess.CompletedProcess(argv, 0, self.stdout, "")


class RetryTests(unittest.TestCase):
    def test_reads_retry_network_errors(self) -> None:
        runner, slept = Flaky([(1, "TypeError: fetch failed"), (1, "HTTP 503 Service Unavailable")], '{"v": 1}'), []
        cli = ShipdCli(runner=runner, sleep=slept.append)
        self.assertEqual(cli.checks_view("ch1"), {"v": 1})
        self.assertEqual(len(runner.calls), 3)
        self.assertEqual(slept, [5, 20])

    def test_a_verdict_is_not_retried(self) -> None:
        runner = Flaky([(1, "Prechecks failed: URL in description")])
        with self.assertRaises(ShipdCliError) as caught:
            ShipdCli(runner=runner, sleep=lambda s: None).checks_view("ch1")
        self.assertFalse(caught.exception.transient)
        self.assertEqual(len(runner.calls), 1)

    def test_paid_steps_are_never_resent(self) -> None:
        # A lost answer may still have dispatched (and charged) the step.
        runner = Flaky([(1, "socket hang up")])
        with self.assertRaises(ShipdCliError) as caught:
            ShipdCli(runner=runner, sleep=lambda s: None).run_all_checks("ch1", confirmed=True)
        self.assertTrue(caught.exception.transient)  # the batch resumes it after re-reading Shipd
        self.assertEqual(len(runner.calls), 1)

    def test_wait_timeout_is_a_result_not_a_glitch(self) -> None:
        self.assertFalse(ShipdCliError(["checks", "wait", "ch1"], 124, "still running").transient)
        self.assertTrue(ShipdCliError(["checks", "view", "ch1"], 124, "no answer after 300s").transient)

    def test_json_after_a_notice_line(self) -> None:
        self.assertEqual(parse_json_output('Update available: 0.4.1\n{"id": "ch1"}\n'), {"id": "ch1"})
        self.assertIsNone(parse_json_output("  "))
        with self.assertRaises(ValueError):
            parse_json_output("not json")


class TimeoutTests(unittest.TestCase):
    def test_timeout_is_a_shipd_error(self) -> None:
        def slow(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 1))

        with self.assertRaises(ShipdCliError) as caught:
            ShipdCli(runner=slow).wait("ch1", timeout_min=1)
        self.assertEqual(caught.exception.exit_code, 124)


if __name__ == "__main__":
    unittest.main()
