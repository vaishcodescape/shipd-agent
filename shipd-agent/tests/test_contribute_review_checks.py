# What a Shipd reviewer checks, applied before anything is pushed (the review
# agent's prompt and harness checks), the page's base-image rule, the Docker
# gate's out-of-memory retry, and the sign-in setup ./run.sh asks for.

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from contribute.backend import ask_sign_in
from contribute.gates import (
    description_gate,
    dockerfile_gate,
    mechanical_gate,
    reviewer_gate,
    tidy_prose,
)
from test_contribute_gates import GOOD_RUNS, GOOD_TEST_SH, FakeRunner, GateFixture, make_patch


def findings(result) -> str:
    return "\n".join(f"[{f.severity}] {f.finding}: {f.evidence}" for f in result.findings)


class ReviewerChecksTests(GateFixture):
    def test_good_content_passes_the_reviewer_checks(self) -> None:
        self.assertEqual(reviewer_gate(self.c).status, "PASS", findings(reviewer_gate(self.c)))

    def test_reviewer_flags_what_shipds_checks_let_through(self) -> None:
        test_sh = GOOD_TEST_SH.replace("go test -count=1 -v ./query/...", "pip install pytest; go test ./query/... 2>/dev/null")
        self.write({"test.patch": make_patch({
            "test.sh": test_sh,
            "query/distinct.spec.go": "package query",  # not a predictable test name
            "src/helpers.go": "package src",  # source in the test patch
        })})
        found = findings(reviewer_gate(self.c))
        self.assertIn("test.sh installs packages", found)
        self.assertIn("Tests hide failure diagnostics", found)
        self.assertIn("Test file name is not predictable", found)
        self.assertIn("Test patch contains solution code", found)
        self.assertEqual(reviewer_gate(self.c).status, "FAIL")

    def test_checks_the_patches_gate_already_makes_are_not_repeated(self) -> None:
        self.write({"test.patch": make_patch({"test.sh": "#!/bin/bash\npytest -x\n"})})
        found = findings(reviewer_gate(self.c))
        self.assertNotIn("base mode", found)
        self.assertNotIn("fail-fast", found)

    def test_olympus_dockerfiles_are_not_judged_by_other_quests_rules(self) -> None:
        # The reviewer's Dockerfile rules want pinned ubuntu/python bases and a
        # model user; Olympus requires olympus-base-*:latest.
        self.assertNotIn("pinned accepted image", findings(reviewer_gate(self.c)))

    def test_prompt_style_reviewers_flag(self) -> None:
        wall = " ".join(["word"] * 125)
        self.write({"description.md": f"Add distinct counts — like this — and that — and — more.\n\n{wall}\n"})
        found = findings(description_gate(self.c))
        self.assertIn("Reviewers flag this: Task prompt uses frequent em dashes", found)
        self.assertIn("wall-of-text paragraph", found)

    def test_tidy_prose_fixes_typography_without_touching_code(self) -> None:
        text = ("Count each value once — even across\npartitions, for “distinct” pages 1–3.\n\n\n\n"
                "Keep `a—b` as is.\n\n- one\n- two\n")
        tidy = tidy_prose(text)
        self.assertEqual(
            tidy,
            'Count each value once, even across partitions, for "distinct" pages 1-3.\n\n'
            "Keep `a—b` as is.\n\n- one\n- two\n",
        )
        self.write({"description.md": tidy})
        self.assertNotIn("non-ASCII", findings(description_gate(self.c)).replace("a—b", ""))


class BaseImageRuleTests(GateFixture):
    def dockerfile(self, first: str) -> str:
        return findings(dockerfile_gate(self.c, text=f'{first}\nWORKDIR /app\nCOPY . .\nCMD ["/bin/bash"]\n'))

    def test_the_page_accepts_only_latest_as_the_first_instruction(self) -> None:
        image = "public.ecr.aws/d3j8x8q7/olympus-base-typescript"
        self.assertNotIn("Olympus base image", self.dockerfile(f"FROM {image}:latest"))
        self.assertNotIn("Olympus base image", self.dockerfile(f"# syntax=docker/dockerfile:1\nFROM {image}:latest AS build"))
        self.assertIn("Olympus base image", self.dockerfile(f"FROM {image}"))
        self.assertIn("Olympus base image", self.dockerfile(f"FROM {image}:2026.11"))
        self.assertIn("Olympus base image", self.dockerfile(f"ARG X=1\nFROM {image}:latest"))


class MemoryKillTests(GateFixture):
    class KilledOnce(FakeRunner):
        """Each listed job is OOM-killed on its first run only."""

        def __init__(self, script, killed: set, always: bool = False) -> None:
            super().__init__(script)
            self.killed = set(killed)
            self.always = always
            self.lock = threading.Lock()
            self.runs: list[tuple] = []

        def run(self, mode, *, with_solution, output):
            with self.lock:
                self.runs.append((mode, with_solution, output.name))
                key = (mode, with_solution)
                if key in self.killed:
                    if not self.always:
                        self.killed.discard(key)
                    return 137, "Killed"
            return super().run(mode, with_solution=with_solution, output=output)

    def test_a_container_killed_beside_others_runs_again_alone(self) -> None:
        runner = self.KilledOnce(GOOD_RUNS, {("base", True)})
        result = mechanical_gate(self.c, runner=runner, repeats=1, parallel=2)
        self.assertEqual(result.status, "PASS", findings(result))
        self.assertFalse(result.infrastructure_error)
        self.assertEqual(sum(1 for r in runner.runs if r[:2] == ("base", True)), 2)

    def test_killed_alone_too_is_for_the_content_not_a_resume(self) -> None:
        runner = self.KilledOnce(GOOD_RUNS, {("new", True)}, always=True)
        with patch("contribute.gates.docker_memory_gb", return_value=3.8):
            result = mechanical_gate(self.c, runner=runner, repeats=1, parallel=2)
        self.assertFalse(result.infrastructure_error)
        found = findings(result)
        self.assertIn("killed for memory (exit 137) running alone", found)
        self.assertIn("Docker has 3.8 GB", result.findings[0].suggested_fix)

    def test_small_docker_vms_run_one_container_at_a_time(self) -> None:
        from contribute.gates import gate_parallel

        with patch.dict(os.environ, {"SHIPD_GATE_PARALLEL": ""}), \
                patch("contribute.gates.docker_memory_gb", return_value=3.8):
            self.assertEqual(gate_parallel(), 1)
        with patch.dict(os.environ, {"SHIPD_GATE_PARALLEL": ""}), \
                patch("contribute.gates.docker_memory_gb", return_value=16.0):
            self.assertEqual(gate_parallel(), 2)
        with patch.dict(os.environ, {"SHIPD_GATE_PARALLEL": "3"}):
            self.assertEqual(gate_parallel(), 3)


class RunReviewWithoutDownloadsTests(GateFixture):
    def test_a_failed_download_does_not_stop_the_review(self) -> None:
        from contribute.run_review import collect_run_evidence
        from contribute.run_rules import RolloutRun
        from contribute.shipd_cli import ParsedRuns, ShipdCliError

        class NoDownloads:
            def runs_download(self, *args, **kwargs):
                raise ShipdCliError(["runs", "download"], 2, "not in the browser")

        self.c.challenge_id = "a" * 32
        parsed = ParsedRuns(runs=[RolloutRun(agent="Orion", passed=True, sequence_tokens=300_000)], ids=["r1"])
        sections = collect_run_evidence(self.c, NoDownloads(), parsed)
        self.assertEqual(len(sections), 1)
        self.assertIn("graded PASS", sections[0])
        self.assertIn("(not available)", sections[0])


class SignInSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env_file = Path(self.tmp.name) / ".env"
        self.environ = patch.dict(os.environ, {"AUTH_EMAIL": "", "AUTH_PASSWORD": "", "IMAP_HOST": "",
                                               "SHIPD_SIGN_IN": ""})
        self.environ.start()
        self.stored: dict[str, str] = {}
        self.patches = [
            patch("review.credentials.store_key",
                  side_effect=lambda k, v, **kw: self.stored.update({k: v}) or "Keychain"),
            patch("contribute.backend.stored_imap_password", side_effect=lambda: next(iter(self.stored.values()), "")),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.environ.stop()
        self.tmp.cleanup()

    def answers(self, *values):
        queue = list(values)
        return lambda prompt="": queue.pop(0)

    def test_email_to_env_and_password_to_the_keychain(self) -> None:
        checked = []
        saved = ask_sign_in(self.env_file, read=self.answers("me@gmail.com"),
                            secret=self.answers("abcd efgh ijkl mnop"),
                            check=lambda *a: checked.append(a) or "")
        self.assertTrue(saved)
        text = self.env_file.read_text(encoding="utf-8")
        self.assertIn("AUTH_EMAIL=me@gmail.com", text)
        self.assertNotIn("abcd", text)  # never in .env
        self.assertEqual(self.stored, {"shipd-imap-app-password": "abcdefghijklmnop"})
        self.assertEqual(checked[0], ("me@gmail.com", "abcdefghijklmnop", "imap.gmail.com"))
        # Asked once: both are set now.
        self.assertFalse(ask_sign_in(self.env_file, read=self.answers(), secret=self.answers()))

    def test_a_refused_password_is_not_saved(self) -> None:
        saved = ask_sign_in(self.env_file, read=self.answers("me@gmail.com"), secret=self.answers("bad", "worse"),
                            check=lambda *a: "AUTHENTICATIONFAILED")
        self.assertTrue(saved)  # the email was
        self.assertEqual(self.stored, {})
        self.assertIn("SHIPD_SIGN_IN=manual", self.env_file.read_text(encoding="utf-8"))

    def test_other_mail_providers_get_their_imap_server(self) -> None:
        ask_sign_in(self.env_file, read=self.answers("me@wundr.fun", ""), secret=self.answers("pw"),
                    check=lambda *a: "")
        self.assertIn("IMAP_HOST=imap.wundr.fun", self.env_file.read_text(encoding="utf-8"))

    def test_enter_skips_once_and_is_not_asked_again(self) -> None:
        self.assertTrue(ask_sign_in(self.env_file, read=self.answers(""), secret=self.answers()))
        self.assertIn("SHIPD_SIGN_IN=manual", self.env_file.read_text(encoding="utf-8"))
        self.assertFalse(ask_sign_in(self.env_file, read=self.answers(), secret=self.answers()))

    def test_auth_config_falls_back_to_the_stored_password(self) -> None:
        import auth

        with patch("auth.auth.stored_imap_password", return_value="secret"):
            self.assertEqual(auth.load_auth_config().auth_password, "secret")
        with patch.dict(os.environ, {"AUTH_PASSWORD": "from-env"}):
            self.assertEqual(auth.load_auth_config().auth_password, "from-env")


if __name__ == "__main__":
    unittest.main()


class RejectedKeyTests(unittest.TestCase):
    def test_a_rejected_llm_key_is_not_a_hiccup(self) -> None:
        from contribute.cli import llm_key_rejected

        class AuthenticationError(Exception):
            status_code = 401

        class OpenAIAuthenticationError(Exception):
            pass

        class RateLimitError(Exception):
            status_code = 429

        self.assertTrue(llm_key_rejected(AuthenticationError("Incorrect API key provided")))
        self.assertTrue(llm_key_rejected(OpenAIAuthenticationError("401")))
        self.assertFalse(llm_key_rejected(RateLimitError("slow down")))
        self.assertFalse(llm_key_rejected(OSError("docker")))
