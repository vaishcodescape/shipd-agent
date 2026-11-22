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


class UnexpectedShapeTests(unittest.TestCase):
    """Shapes the real CLI may print that the fakes never did."""

    ID = "a" * 32
    OTHER = "b" * 32

    def test_the_problems_own_id_wins_over_an_earlier_id_shaped_value(self) -> None:
        from contribute.shipd_cli import find_challenge_id

        self.assertEqual(find_challenge_id({"ok": True, "questId": self.OTHER, "problem": {"_id": self.ID}}), self.ID)
        self.assertEqual(find_challenge_id({"owner": {"id": self.OTHER}, "problem": {"id": self.ID}}), self.ID)
        self.assertEqual(find_challenge_id({"challengeId": self.ID, "userId": self.OTHER}), self.ID)
        self.assertEqual(find_challenge_id([{"data": {"problemId": self.ID}}]), self.ID)
        self.assertEqual(find_challenge_id(self.ID), self.ID)  # a bare id still reads
        self.assertEqual(find_challenge_id({"created": self.ID}), self.ID)
        self.assertIsNone(find_challenge_id({"ok": True}))
        self.assertIsNone(find_challenge_id(None))

    def run_payload(self, **fields) -> dict:
        return {"id": "r1", "taskAgentCodename": "Orion", "status": "completed", "verdict": "pass", **fields}

    def test_run_versions_compare_as_text(self) -> None:
        for run_version, current in ((3, "3"), ("3", 3), (3, 3), (None, 3)):
            parsed = parse_agent_runs({"runs": [self.run_payload(version=run_version)]}, current_version=current)
            self.assertEqual(len(parsed.runs), 1, (run_version, current))
        old = parse_agent_runs({"runs": [self.run_payload(version=2)]}, current_version="3")
        self.assertEqual(old.runs, [])

    def test_a_boolean_is_not_a_sequence_length(self) -> None:
        run = parse_agent_runs({"runs": [self.run_payload(meetsSequenceBar=True, sequenceLength=300000)]}).runs[0]
        self.assertEqual(run.sequence_tokens, 300000)
        run = parse_agent_runs({"runs": [self.run_payload(sequenceNumber=4, sequenceTokens=280000)]}).runs[0]
        self.assertEqual(run.sequence_tokens, 280000)
        run = parse_agent_runs({"runs": [self.run_payload(hasSequence=True)]}).runs[0]
        self.assertIsNone(run.sequence_tokens)

    def test_a_notice_after_the_json_is_skipped(self) -> None:
        self.assertEqual(parse_json_output('{"ok": true}\nUpdate available: 0.4.1\n'), {"ok": True})
        self.assertEqual(parse_json_output('notice\n[1, 2]\nbye\n'), [1, 2])

    def test_unreadable_output_is_a_shipd_error_the_batch_resumes(self) -> None:
        with self.assertRaises(ShipdCliError) as caught:
            ShipdCli(runner=FakeRunner(stdout="<html>502</html>"), sleep=lambda s: None).image_status("ch1")
        self.assertEqual(caught.exception.exit_code, 0)
        self.assertTrue(caught.exception.transient)

    def test_a_view_that_prints_nothing_is_an_error_not_an_empty_view(self) -> None:
        for stdout in ("", "null", "[]", '"ok"'):
            runner = FakeRunner(stdout=stdout)
            cli = ShipdCli(runner=runner, sleep=lambda s: None)
            for read in (cli.checks_view, cli.problems_view):
                with self.assertRaises(ShipdCliError, msg=stdout) as caught:
                    read("ch1")
                self.assertTrue(caught.exception.transient)
            self.assertEqual(len(runner.calls), 2)

    def test_a_paid_step_with_unreadable_output_is_not_resent(self) -> None:
        runner = FakeRunner(stdout="started\n{oops")
        with self.assertRaises(ShipdCliError) as caught:
            ShipdCli(runner=runner, sleep=lambda s: None).run_all_checks("ch1", confirmed=True)
        self.assertEqual(caught.exception.exit_code, 0)
        self.assertEqual(len(runner.calls), 1)


if __name__ == "__main__":
    unittest.main()


class DraftAndFieldTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, task: dict, **files: str) -> None:
        import json

        (self.dir / "task.json").write_text(json.dumps(task))
        for name, text in files.items():
            (self.dir / name.replace("_", ".")).write_text(text)

    def test_required_and_optional_differences_are_told_apart(self) -> None:
        from contribute.shipd_cli import field_differences, unsaved_fields

        self.write({"title": "T", "category": "Bugfix", "estimatedLOC": 40},
                   description_md="Prompt\n", approach_md="How\n")
        saved = {"task": {"title": "T"}, "files": {"description": "Prompt"}}
        required, optional = field_differences(saved, self.dir)
        self.assertEqual(required, ["category"])
        self.assertEqual(sorted(optional), ["approach.md", "estimatedLOC"])
        self.assertEqual(unsaved_fields(saved, self.dir), ["category"])

    def test_the_editors_normalised_values_count_as_saved(self) -> None:
        from contribute.shipd_cli import field_differences

        self.write({"title": "T", "language": "TypeScript", "githubRepoUrl": "https://github.com/Acme/DB.git",
                    "githubCommitHash": "ABC123"}, description_md="Line one\r\nLine two\n\n")
        saved = {"task": {"title": "T", "language": "typescript", "githubRepoUrl": "https://github.com/acme/db/",
                          "githubCommitHash": "abc123"},
                 "files": {"description": "Line one\nLine two"}}
        self.assertEqual(field_differences(saved, self.dir), ([], []))

    def test_unreadable_saved_content_reports_everything(self) -> None:
        from contribute.shipd_cli import unsaved_fields

        self.write({"title": "T"}, Dockerfile="FROM x\n")
        self.assertEqual(unsaved_fields(None, self.dir), ["title", "Dockerfile"])

    def test_untitled_drafts_are_found_oldest_first(self) -> None:
        from contribute.shipd_cli import untitled_drafts

        rows = [
            {"_id": "b" * 32, "title": "Untitled problem draft", "status": "draft", "_creationTime": 2},
            {"_id": "a" * 32, "title": "Untitled problem draft", "status": "draft", "_creationTime": 1},
            {"_id": "c" * 32, "title": "Untitled problem draft", "status": "draft", "archived": True},
            {"_id": "d" * 32, "title": "Real task", "status": "draft"},
            {"_id": "e" * 32, "title": "Untitled problem draft", "status": "submitted"},
            "junk",
        ]
        self.assertEqual(untitled_drafts(rows), ["a" * 32, "b" * 32])
        self.assertEqual(untitled_drafts({"problems": rows}), ["a" * 32, "b" * 32])
        self.assertEqual(untitled_drafts(None), [])

    def test_only_a_draft_nobody_wrote_into_is_empty(self) -> None:
        from contribute.shipd_cli import draft_is_empty

        self.assertTrue(draft_is_empty({"task": {"title": "Untitled problem draft"}, "files": {}}))
        self.assertTrue(draft_is_empty({"task": {"title": "x", "language": ""}}))
        self.assertFalse(draft_is_empty({"task": {"title": "x", "language": "Go"}, "files": {}}))
        self.assertFalse(draft_is_empty({"task": {}, "files": {"description": "words"}}))
        self.assertFalse(draft_is_empty(None))  # unreadable: never overwrite it

    def test_image_failure_reads_build_and_rebuild_errors(self) -> None:
        from contribute.shipd_cli import image_failure

        self.assertEqual(image_failure({"image": {"hasImage": True}, "build": None}), "")
        self.assertEqual(image_failure("nope"), "")
        build = image_failure({"image": {"lastBuildFailedForCurrentInputs": True},
                               "build": {"status": "failed", "error": "step 4 failed"}})
        self.assertIn("step 4 failed", build)
        # An error left over from a build of older inputs is not a failure of this content.
        self.assertEqual(image_failure({"image": {}, "build": {"status": "succeeded", "error": "old"}}), "")
        rebuild = image_failure({"image": {"harborStatus": "failed", "harborWarnings": ["unpinned pip"]}})
        self.assertIn("unpinned pip", rebuild)

    def test_wait_timeout_is_told_from_a_failed_job(self) -> None:
        timeout = ShipdCliError(["checks", "wait", "ch1"], 1, "Timed out waiting for checks.")
        failed = ShipdCliError(["checks", "wait", "ch1"], 1, "1 run failed")
        other = ShipdCliError(["problems", "push"], 1, "Timed out waiting for checks.")
        self.assertTrue(timeout.wait_timed_out)
        self.assertFalse(timeout.transient)
        self.assertFalse(failed.wait_timed_out)
        self.assertFalse(other.wait_timed_out)

    def test_general_tokens_flag_goes_on_paid_commands_only(self) -> None:
        runner = FakeRunner()
        cli = ShipdCli(runner=runner, use_general_tokens=True)
        cli.run_scope_gate("ch1", confirmed=True)
        cli.runs_start("ch1", {"Orion": 1}, confirmed=True)
        cli.checks_view("ch1")
        self.assertIn("--use-general-tokens", runner.calls[0])
        self.assertIn("--use-general-tokens", runner.calls[1])
        self.assertNotIn("--use-general-tokens", runner.calls[2])
        plain = FakeRunner()
        ShipdCli(runner=plain, use_general_tokens=False).run_scope_gate("ch1", confirmed=True)
        self.assertNotIn("--use-general-tokens", plain.calls[0])
