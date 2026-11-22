# The browser backend (contribute/shipd_browser.py): the Convex tap, the
# payloads it assembles, the backend choice, and every click against a
# stand-in for the Shipd editor (tests/fake_shipd_site.py) in real Chromium.
#
# The Chromium tests skip when the browser is missing, unless
# SHIPD_REQUIRE_BROWSER=1 (CI), so a broken install cannot hide a regression.

from __future__ import annotations

import base64
import json
import os
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from contribute.backend import chosen_backend, make_shipd, normalize_backend, save_backend
from contribute.convex_tap import ConvexTap, function_name, refusal_text, started_call
from contribute.shipd_browser import (
    GitHubNotConnected,
    ShipdBrowser,
    ShipdBrowserError,
    active_jobs,
    content_from_challenge,
    page_updates,
    read_content_dir,
    submit_outcome,
)
from contribute.shipd_cli import draft_is_empty, field_differences, untitled_drafts

try:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as _pw:
        _pw.chromium.launch(headless=True).close()
    _NO_BROWSER = ""
except Exception as exc:  # pragma: no cover - environment without chromium
    _NO_BROWSER = f"chromium unavailable: {exc}"

from fake_shipd_site import CHECK_KEYS, OTP, FakeShipd  # noqa: E402

PATCH = """diff --git a/src/a.ts b/src/a.ts
--- a/src/a.ts
+++ b/src/a.ts
@@ -1 +1 @@
-old
+new
"""


def write_content(root: Path, **overrides) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    task = {
        "title": "Keep semantic names when rendering icons",
        "language": "TypeScript",
        "category": "Feature Request",
        "githubRepoUrl": "https://github.com/acme/widgets",
        "githubCommitHash": "75a8495a8c5654cc5bf6c93c08dc1778cb5a0098",
        "githubIssueUrl": "https://github.com/acme/widgets/issues/12",
        "testOutputMode": "junit_xml",
        "estimatedLOC": 55,
        **overrides,
    }
    (root / "task.json").write_text(json.dumps(task), encoding="utf-8")
    (root / "description.md").write_text("Make icon paths keep their names from source to render.\n", encoding="utf-8")
    (root / "Dockerfile").write_text(
        'FROM public.ecr.aws/d3j8x8q7/olympus-base-typescript:latest\nWORKDIR /app\nCOPY . .\nCMD ["/bin/bash"]\n',
        encoding="utf-8")
    (root / "test.patch").write_text(PATCH.replace("src/a.ts", "test.sh"), encoding="utf-8")
    (root / "solution.patch").write_text(PATCH, encoding="utf-8")
    (root / "approach.md").write_text("Not a field on the page.\n", encoding="utf-8")
    return root


# --- the tap -----------------------------------------------------------------------


class ConvexTapTests(unittest.TestCase):
    def test_subscriptions_values_and_args_matching(self) -> None:
        tap = ConvexTap()
        tap.on_sent(json.dumps({"type": "ModifyQuerySet", "modifications": [
            {"type": "Add", "queryId": 1, "udfPath": "dynamicChecks/runDynamicChecks.js:getDynamicChecks",
             "args": [{"versionId": "v1"}]},
            {"type": "Add", "queryId": 2, "udfPath": "runDynamicChecks:getDynamicChecks", "args": [{"versionId": "v2"}]},
        ]}))
        self.assertFalse(tap.has("runDynamicChecks:getDynamicChecks"))  # not loaded yet
        tap.on_received(json.dumps({"type": "Transition", "modifications": [
            {"type": "QueryUpdated", "queryId": 1, "value": {"verifyTests": {"status": "completed"}}},
            {"type": "QueryUpdated", "queryId": 2, "value": {"verifyTests": {"status": "running"}}},
        ]}))
        self.assertEqual(tap.value("runDynamicChecks:getDynamicChecks", versionId="v1")["verifyTests"]["status"],
                         "completed")
        self.assertEqual(tap.value("runDynamicChecks:getDynamicChecks", versionId="v2")["verifyTests"]["status"],
                         "running")
        tap.on_sent(json.dumps({"type": "ModifyQuerySet", "modifications": [{"type": "Remove", "queryId": 2}]}))
        self.assertIsNone(tap.value("runDynamicChecks:getDynamicChecks", versionId="v2"))
        self.assertEqual(tap.subscribed(), ["runDynamicChecks:getDynamicChecks"])

    def test_failed_query_counts_as_loaded_with_no_value(self) -> None:
        tap = ConvexTap()
        tap.on_sent(json.dumps({"type": "ModifyQuerySet", "modifications": [
            {"type": "Add", "queryId": 7, "udfPath": "problems:getWithLatestVersion", "args": [{"problemId": "x"}]}]}))
        tap.on_received(json.dumps({"type": "Transition", "modifications": [
            {"type": "QueryFailed", "queryId": 7, "errorMessage": "Server Error"}]}))
        found = tap.find("problems:getWithLatestVersion", problemId="x")
        self.assertIsNotNone(found)
        self.assertIsNone(found.value)
        self.assertEqual(found.error, "Server Error")

    def test_chunked_transitions_are_joined(self) -> None:
        tap = ConvexTap()
        tap.on_sent(json.dumps({"type": "ModifyQuerySet", "modifications": [
            {"type": "Add", "queryId": 1, "udfPath": "fpReview:getFpCheckForVersion", "args": [{}]}]}))
        whole = json.dumps({"type": "Transition", "modifications": [
            {"type": "QueryUpdated", "queryId": 1, "value": {"state": "passed"}}]})
        half = len(whole) // 2
        tap.on_received(json.dumps({"type": "TransitionChunk", "transitionId": "t", "partNumber": 1,
                                    "totalParts": 2, "chunk": whole[half:]}))
        self.assertFalse(tap.has("fpReview:getFpCheckForVersion"))
        tap.on_received(json.dumps({"type": "TransitionChunk", "transitionId": "t", "partNumber": 0,
                                    "totalParts": 2, "chunk": whole[:half]}))
        self.assertEqual(tap.value("fpReview:getFpCheckForVersion"), {"state": "passed"})

    def test_calls_and_answers(self) -> None:
        tap = ConvexTap()
        mark = tap.mark()
        tap.on_sent(json.dumps({"type": "Mutation", "requestId": 3, "udfPath": "problems:updateDraft", "args": [{}]}))
        tap.on_sent(json.dumps({"type": "Action", "requestId": 4,
                                "udfPath": "contributorTokens:runAllChecksWithToken", "args": [{"versionId": "v"}]}))
        tap.on_received(json.dumps({"type": "ActionResponse", "requestId": 4, "success": False,
                                    "result": "Uncaught ConvexError: Not enough tokens\n  at handler"}))
        call = started_call(tap.calls_after(mark), ("contributorTokens:runAllChecksWithToken",))
        self.assertEqual(call.name, "contributorTokens:runAllChecksWithToken")
        self.assertTrue(call.answered)
        self.assertFalse(call.success)
        self.assertEqual(refusal_text(call), "Not enough tokens")
        # An autosave alone is not a paid step starting.
        self.assertIsNone(started_call(tap.calls_after(mark)[:1], ("x:y",)))

    def test_convex_json_wrappers_and_names(self) -> None:
        tap = ConvexTap()
        tap.on_sent(json.dumps({"type": "ModifyQuerySet", "modifications": [
            {"type": "Add", "queryId": 1, "udfPath": "a:b", "args": [{}]}]}))
        encoded = base64.b64encode(struct.pack("<q", 256_000)).decode()
        tap.on_received(json.dumps({"type": "Transition", "modifications": [
            {"type": "QueryUpdated", "queryId": 1, "value": {"n": {"$integer": encoded}}}]}))
        self.assertEqual(tap.value("a:b"), {"n": 256_000})
        self.assertEqual(function_name("dir/sub/module.js:fn"), "module:fn")
        tap.on_received(b"\xff not json")  # ignored, not raised


# --- payloads ----------------------------------------------------------------------


class PayloadTests(unittest.TestCase):
    def test_content_from_challenge_matches_the_cli_pull(self) -> None:
        problem = {"title": "T", "language": "Python"}
        version = {"language": "TypeScript", "category": "Bugfix", "estimatedLOC": 40, "dockerfile": "FROM x",
                   "testPatch": "", "githubRepoUrl": "https://github.com/a/b"}
        content = content_from_challenge(problem, version)
        self.assertEqual(content["task"], {"title": "T", "language": "TypeScript", "category": "Bugfix",
                                           "githubRepoUrl": "https://github.com/a/b", "estimatedLOC": 40})
        self.assertEqual(content["files"], {"dockerfile": "FROM x"})
        self.assertTrue(draft_is_empty(content_from_challenge({"title": "Untitled problem draft"}, {})))

    def test_page_updates_skip_saved_fields_and_keep_page_order(self) -> None:
        local = {"title": "T", "githubIssueUrl": "https://github.com/a/b/issues/1",
                 "githubRepoUrl": "https://github.com/a/b", "language": "TypeScript", "approach": "x"}
        saved = {"githubRepoUrl": "https://github.com/A/b.git", "language": "typescript"}
        self.assertEqual(list(page_updates(local, saved)), ["githubIssueUrl", "title"])

    def test_active_jobs_counts_like_checks_wait(self) -> None:
        idle = {"dynamicChecks": {"verifyTests": {"status": "completed"}}, "trialQa": {"state": "passed"},
                "prechecks": {"a": {"status": "passed"}}, "scopeGate": {"inFlight": False},
                "build": {"status": "completed", "completedAt": 0}, "image": {"harborStatus": "verified"},
                "agentRuns": [{"status": "completed"}]}
        self.assertEqual(active_jobs(idle, now_ms=10**13), 0)
        busy = {**idle, "dynamicChecks": {"verifyTests": {"status": "running"}, "_flags": {"status": "x"}},
                "scopeGate": {"inFlight": True}, "agentRuns": [{"status": "pending"}, {"status": "running"}]}
        self.assertEqual(active_jobs(busy, now_ms=10**13), 4)
        # A build that just finished is followed by the rebuild check.
        self.assertEqual(active_jobs({**idle, "image": {}, "build": {"status": "completed", "completedAt": 1000}},
                                     now_ms=2000), 1)

    def test_submit_outcome_and_content_dir(self) -> None:
        self.assertEqual(submit_outcome({"verifying": True, "intentId": "i"}), "verifying")
        self.assertEqual(submit_outcome(None), "submitted")
        with tempfile.TemporaryDirectory() as tmp:
            fields = read_content_dir(write_content(Path(tmp) / "c"))
        self.assertEqual(fields["solutionApproach"], "Not a field on the page.\n")
        self.assertEqual(fields["estimatedLOC"], 55)


class BackendChoiceTests(unittest.TestCase):
    def test_choice_override_env_and_default(self) -> None:
        self.assertEqual(normalize_backend("2"), "cli")
        self.assertEqual(normalize_backend("Browser"), "browser")
        self.assertIsNone(normalize_backend("maybe"))
        with patch.dict(os.environ, {"SHIPD_BACKEND": "cli"}):
            self.assertEqual(chosen_backend(), "cli")
            self.assertEqual(chosen_backend("browser"), "browser")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(chosen_backend(), "browser")
            self.assertEqual(type(make_shipd("olympus")).__name__, "ShipdBrowser")
            self.assertEqual(type(make_shipd("olympus", "cli")).__name__, "ShipdCli")

    def test_save_backend_writes_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            env = Path(tmp) / ".env"
            env.write_text("REVIEW_PROVIDER=anthropic\n", encoding="utf-8")
            save_backend(env, "browser")
            text = env.read_text(encoding="utf-8")
            self.assertIn("REVIEW_PROVIDER=anthropic", text)
            self.assertIn("SHIPD_BACKEND=browser", text)
            self.assertEqual(os.environ["SHIPD_BACKEND"], "browser")


# --- clicks against the stand-in editor ----------------------------------------------------


@unittest.skipIf(_NO_BROWSER and os.getenv("SHIPD_REQUIRE_BROWSER") != "1", _NO_BROWSER)
class BrowserClickTests(unittest.TestCase):
    def setUp(self) -> None:
        self.site = FakeShipd()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.content = write_content(self.root / "content")
        self.logs: list[str] = []
        self.browser = ShipdBrowser(
            origin=self.site.origin, headless=True, lightweight=False, auth_state_path=self.root / "auth.json",
            sleep=lambda seconds: time.sleep(min(seconds, 0.2)), log=self.logs.append,
        )

    def tearDown(self) -> None:
        self.browser.close()
        self.site.close()
        self.tmp.cleanup()

    def called(self, name: str) -> list[dict]:
        return [args for fn, args in self.site.calls if fn == name]

    def test_fills_every_field_and_reads_them_back(self) -> None:
        draft = self.site.new_problem()
        self.assertTrue(draft_is_empty(self.browser.content(draft)))
        self.browser.push(draft, self.content)
        saved = self.site.problems[draft]
        self.assertEqual(saved["title"], "Keep semantic names when rendering icons")
        self.assertEqual(saved["latestVersion"]["language"], "TypeScript")
        self.assertEqual(saved["latestVersion"]["category"], "Feature Request")
        self.assertEqual(saved["latestVersion"]["solutionPatch"], PATCH)
        self.assertEqual(saved["latestVersion"]["githubIssueUrl"], "https://github.com/acme/widgets/issues/12")
        required, optional = field_differences(self.browser.content(draft), self.content)
        self.assertEqual(required, [])
        self.assertIn("approach.md", optional)  # not a field on the page
        # A second push of the same content changes nothing.
        before = len(self.called("problems:updateDraft"))
        self.assertTrue(self.browser.push(draft, self.content).get("unchanged"))
        self.assertEqual(len(self.called("problems:updateDraft")), before)

    def test_every_paid_button_through_submit(self) -> None:
        draft = self.site.new_problem()
        self.browser.push(draft, self.content)
        self.browser.run_prechecks(draft)
        self.assertEqual(len(self.called("contributorTokens:runAllChecksWithToken")), 1)
        view = self.browser.checks_view(draft)
        self.assertTrue(all(s["status"] == "passed" for s in view["prechecks"].values()))

        # Connect GitHub is the person's step: nothing is clicked or charged.
        self.assertFalse(self.browser.github_connected(draft))
        with self.assertRaises(GitHubNotConnected) as ctx:
            self.browser.run_scope_gate(draft, confirmed=True)
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertIn("connect-github", ctx.exception.hint)
        self.assertEqual(self.called("scopeGate:triggerScopeGate"), [])
        self.site.connect_github()
        self.browser.run_scope_gate(draft, confirmed=True)
        self.assertEqual(len(self.called("scopeGate:triggerScopeGate")), 1)

        self.browser.image_build(draft, confirmed=True)  # acts without a dialog
        self.assertTrue(self.browser.image_status(draft)["image"]["hasImage"])

        self.browser.run_all_checks(draft, confirmed=True)
        steps = [call["checkKeys"] for call in self.called("runDynamicChecks:triggerAllDynamicChecks")]
        self.assertEqual(steps, [list(CHECK_KEYS[:4]), list(CHECK_KEYS[4:6]), list(CHECK_KEYS[6:])])

        self.browser.runs_start(draft, {"Orion": 4, "Vega": 4}, confirmed=True)
        mix = self.called("runAgentRuns:triggerRuns")[0]["mix"]
        self.assertEqual({row["solver"]: row["count"] for row in mix}, {"Orion": 4, "Vega": 4})
        self.assertEqual(len(self.browser.runs_list(draft)), 8)

        self.browser.run_trial_qa(draft, confirmed=True)
        state = self.browser.wait(draft, timeout_min=1)
        self.assertTrue(state["readiness"]["canSubmit"])
        receipt = self.browser.submit(draft, as_quest="olympus", confirm_submit=True)
        self.assertEqual(receipt["outcome"], "submitted")
        self.assertEqual(self.browser.problems_view(draft)["status"], "pending_review")

    def test_a_refusal_is_exit_1_and_a_disabled_button_exit_2(self) -> None:
        draft = self.site.new_problem()
        with self.assertRaises(ShipdBrowserError) as ctx:
            self.browser.run_prechecks(draft)  # fields empty: the page disables it
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertIn("disabled", str(ctx.exception))
        self.browser.push(draft, self.content)
        self.site.refuse["contributorTokens:runAllChecksWithToken"] = "Not enough tokens"
        with self.assertRaises(ShipdBrowserError) as ctx:
            self.browser.run_prechecks(draft)
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertIn("Not enough tokens", str(ctx.exception))

    def test_quality_steps_wait_for_the_step_before(self) -> None:
        self.site.check_seconds = 1.0
        self.site.github_connected = True
        draft = self.site.new_problem()
        self.browser.push(draft, self.content)
        self.browser.run_prechecks(draft)
        self.browser.image_build(draft, confirmed=True)
        result = self.browser.run_all_checks(draft, confirmed=True)
        self.assertEqual(result["started"], ["step 1", "step 2", "step 3"])
        self.browser.wait(draft, timeout_min=1)
        status = {k: v["status"] for k, v in self.browser.checks_view(draft)["dynamicChecks"].items()}
        self.assertEqual(set(status.values()), {"completed"})

    def test_rollout_mix_is_checked_before_anything_is_clicked(self) -> None:
        self.site.github_connected = True
        draft = self.site.new_problem()
        self.browser.push(draft, self.content)
        self.browser.run_prechecks(draft)
        self.browser.image_build(draft, confirmed=True)
        self.browser.run_all_checks(draft, confirmed=True)
        with patch("contribute.shipd_browser._JS_SET_MIX", "() => ({ok: false, reason: 'no count inputs'})"):
            with self.assertRaises(ShipdBrowserError) as ctx:
                self.browser.runs_start(draft, {"Orion": 4, "Vega": 4}, confirmed=True)
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertEqual(self.called("runAgentRuns:triggerRuns"), [])

    def test_start_creating_opens_and_fills_a_new_draft(self) -> None:
        result = self.browser.create(self.content)
        draft = result["problemId"]
        self.assertIn(draft, self.site.problems)
        self.assertEqual(self.site.problems[draft]["latestVersion"]["dockerfile"].splitlines()[0],
                         "FROM public.ecr.aws/d3j8x8q7/olympus-base-typescript:latest")
        listed = self.browser.problems_list(status="draft")
        self.assertEqual([p["_id"] for p in listed], [draft])

    def test_untitled_drafts_are_listed_for_adoption(self) -> None:
        empty = self.site.new_problem()
        self.assertEqual(untitled_drafts(self.browser.problems_list(status="draft")), [empty])

    def test_probe_opens_dialogs_without_confirming(self) -> None:
        draft = self.site.new_problem()
        self.browser.push(draft, self.content)
        report = self.browser.probe(draft)
        self.assertEqual(set(report["fields"].values()), {True, "editor api"})
        actions = {a["action"]: a for a in report["actions"]}
        self.assertEqual(actions["prechecks"]["state"], "ok")
        self.assertIn("Run Checks", actions["prechecks"]["buttons"])
        self.assertEqual(actions["connect-github"]["state"], "disabled")
        self.assertEqual(actions["quality step 2"]["state"], "disabled")
        self.assertFalse(any(a.get("warning") for a in report["actions"]))
        calls = {fn for fn, _ in self.site.calls}
        self.assertNotIn("contributorTokens:runAllChecksWithToken", calls)

    def test_a_crashed_browser_is_replaced_on_the_next_call(self) -> None:
        draft = self.site.new_problem()
        self.browser.content(draft)
        self.browser._worker.call(lambda: self.browser._browser.close())  # Chromium goes away
        with self.assertRaises(ShipdBrowserError) as ctx:
            self.browser.content(draft)
        self.assertTrue(ctx.exception.transient)  # the batch resumes it
        self.assertTrue(draft_is_empty(self.browser.content(draft)))  # a fresh Chromium answers

    def test_headless_contributor_sign_in_reads_the_emailed_code(self) -> None:
        self.site.require_login = True
        env = {"AUTH_EMAIL": "me@example.com", "AUTH_PASSWORD": "app-password"}
        with patch.dict(os.environ, env), patch("auth.fetch_otp_from_imap", return_value=OTP) as fetch:
            who = self.browser.whoami()
        self.assertTrue(who["authenticated"])
        self.assertEqual(fetch.call_args.kwargs["mailbox_email"], "me@example.com")
        state = json.loads((self.root / "auth.json").read_text(encoding="utf-8"))
        self.assertIn("fake_session", {c["name"] for c in state["cookies"]})

    def test_headless_sign_in_without_mailbox_access_says_how_to_sign_in(self) -> None:
        self.site.require_login = True
        with patch.dict(os.environ, {"AUTH_EMAIL": "", "AUTH_PASSWORD": ""}), \
                patch("auth.load_dotenv", return_value=False):
            with self.assertRaises(ShipdBrowserError) as ctx:
                self.browser.whoami()
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertIn("login", ctx.exception.hint)

    def test_login_command_signs_in_headlessly_with_mailbox_access(self) -> None:
        self.site.require_login = True
        env = {"AUTH_EMAIL": "me@example.com", "AUTH_PASSWORD": "app-password"}
        with patch.dict(os.environ, env), patch("auth.fetch_otp_from_imap", return_value=OTP):
            self.assertTrue(self.browser.login())
            self.assertTrue(self.browser.whoami()["authenticated"])  # the saved session, no second sign-in


@unittest.skipIf(_NO_BROWSER and os.getenv("SHIPD_REQUIRE_BROWSER") != "1", _NO_BROWSER)
class BrowserPipelineTests(unittest.TestCase):
    """The real Pipeline, adopting an empty draft and driving it to submit."""

    def setUp(self) -> None:
        from contribute.state import Contribution

        self.site = FakeShipd()
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"CONTRIBUTIONS_DIR": self.tmp.name})
        self.env.start()
        self.no_pause = patch("contribute.pipeline.QUICK_WAIT_PAUSE_SEC", 0)
        self.no_pause.start()
        self.c = Contribution(id="acme-widgets-1", repo="acme/widgets", base_commit="abc")
        write_content(self.c.artifacts_dir)
        (self.c.artifacts_dir / "environment.md").write_text("Node 24.\n", encoding="utf-8")
        self.c.save()
        self.logs: list[str] = []
        self.browser = ShipdBrowser(
            origin=self.site.origin, headless=True, lightweight=False, auth_state_path=Path(self.tmp.name) / "auth.json",
            sleep=lambda seconds: time.sleep(min(seconds, 0.2)), log=self.logs.append,
        )

    def tearDown(self) -> None:
        self.browser.close()
        self.no_pause.stop()
        self.env.stop()
        self.site.close()
        self.tmp.cleanup()

    def pipeline(self, draft: str):
        from contribute.pipeline import Pipeline, SpendGate

        gate = SpendGate(self.c, auto=True, budget=500, confirm=lambda q: True, log=self.logs.append)
        adopt = iter([draft])
        return Pipeline(self.c, self.browser, gate, auto_submit=True, token_saver=False, gates=lambda c: [],
                        confirm=lambda q: True, log=self.logs.append, wait_timeout_min=1,
                        adopt_draft=lambda: next(adopt, None))

    def test_stops_for_github_then_resumes_to_submit(self) -> None:
        draft = self.site.new_problem()
        outcome = self.pipeline(draft).run()
        self.assertFalse(outcome.ok)
        self.assertIn("GitHub", outcome.message)
        self.assertTrue(any("connect-github" in option for option in outcome.options))
        spent = self.c.tokens_spent()
        self.assertEqual(spent, 0.5 + 0.5)  # prechecks + the early image build; the Scope Gate was refunded

        self.site.connect_github()
        outcome = self.pipeline(draft).run()
        self.assertTrue(outcome.ok, outcome.message + "\n" + "\n".join(self.logs[-15:]))
        self.assertEqual(self.site.problems[draft]["status"], "pending_review")
        self.assertEqual(self.c.tokens_spent(), 0.5 + 4 + 0.5 + 31.5 + 104 + 30)

    def test_waiting_for_github_in_the_persons_own_browser(self) -> None:
        from contribute.cli import attach_github_prompt

        draft = self.site.new_problem()
        logged: list[str] = []

        def log(message: str) -> None:
            logged.append(message)
            if len(logged) == 1:
                # The person reads the link and connects it in their own browser.
                threading.Timer(1.0, self.site.connect_github).start()

        attach_github_prompt(self.browser, confirm=lambda q: False, log=log, wait=True)
        outcome = self.pipeline(draft).run()
        self.assertTrue(outcome.ok, outcome.message + "\n" + "\n".join(self.logs[-15:]))
        self.assertIn(self.browser.challenge_url(draft), logged[0])
        self.assertIn("GitHub connected", logged[-1])

    def test_github_approval_window_lets_the_same_run_continue(self) -> None:
        draft = self.site.new_problem()
        asked: list[str] = []

        def approve(challenge_id: str) -> bool:
            asked.append(challenge_id)
            self.site.connect_github()
            return True

        self.browser.on_github_needed = approve
        outcome = self.pipeline(draft).run()
        self.assertTrue(outcome.ok, outcome.message + "\n" + "\n".join(self.logs[-15:]))
        self.assertEqual(asked, [draft])


if __name__ == "__main__":
    unittest.main()
