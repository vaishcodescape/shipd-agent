# Pipeline tests against a simulated Shipd (no `shipd` binary, no tokens).

from __future__ import annotations

import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from contribute.gates import GateResult
from contribute.pipeline import WAIT_CHUNK_MIN, Pipeline, SharedBudget, SpendGate, artifacts_hash
from contribute.shipd_cli import CONTENT_FIELDS, ShipdCliError
from contribute.state import ARTIFACT_FILES, STOP_REQUESTED, Contribution, load_contribution

CHALLENGE = "a" * 32
LONG = 300_000


class FakeShipd:
    """Simulated Shipd: jobs start pending/active and finish on wait()."""

    def __init__(self, *, run_script: dict[str, list[bool]] | None = None) -> None:
        self.calls: list[tuple] = []
        self.criteria = {"prechecks": "pending", "scopeGate": "pending", "dynamicChecks": "pending"}
        self.image = "none"
        self.trial = "not_run"
        self.quality_verdict = "pass"
        self.image_status_override: str | None = None
        # Per-agent pass/fail for each successive run.
        self.run_script = {k: list(v) for k, v in (run_script or {}).items()}
        self.runs: list[dict] = []
        self.submitted = False
        self.status = "draft"
        self.feedback = ""
        self.saved: dict = {"task": {}, "files": {}}
        # Content files the next create/push drops (a field that does not land).
        self.drop_once: set[str] = set()

    def available(self) -> bool:
        return True

    # content
    def _save(self, content_dir):
        try:
            task = json.loads((content_dir / "task.json").read_text())
        except ValueError:
            task = {}
        files = {
            field: (content_dir / name).read_text()
            for field, name in CONTENT_FIELDS.items()
            if (content_dir / name).is_file() and name not in self.drop_once
        }
        self.drop_once = set()
        self.saved = {"task": {k: v for k, v in task.items() if v}, "files": files}

    def create(self, content_dir):
        self.calls.append(("create",))
        self._save(content_dir)
        return {"challengeId": CHALLENGE}

    def push(self, challenge_id, content_dir):
        self.calls.append(("push",))
        self._save(content_dir)

    def content(self, challenge_id):
        return self.saved

    # reads
    def checks_view(self, challenge_id):
        criteria = [{"id": k, "label": k, "status": v, "stale": False} for k, v in self.criteria.items()]
        return {
            "readiness": {"canSubmit": self.trial == "passed", "criteria": criteria},
            "trialQa": {"state": self.trial},
        }

    def image_status(self, challenge_id):
        return {"image": {"state": self.image_status_override or self.image}}

    def runs_list(self, challenge_id):
        return {"runs": list(self.runs)}

    # actions
    def run_prechecks(self, challenge_id):
        self.calls.append(("prechecks",))
        self.criteria["prechecks"] = "passed"

    def run_scope_gate(self, challenge_id, *, confirmed=False):
        assert confirmed
        self.calls.append(("scope_gate",))
        self.criteria["scopeGate"] = "running"

    def image_build(self, challenge_id, *, confirmed=False):
        assert confirmed
        self.calls.append(("image_build",))
        self.image = "building"

    def run_all_checks(self, challenge_id, *, confirmed=False):
        assert confirmed
        self.calls.append(("run_all",))
        self.criteria["dynamicChecks"] = "running"

    def problems_view(self, challenge_id):
        view = {"status": self.status}
        if self.feedback:
            view["review"] = {"feedback": self.feedback}
        return view

    def runs_start(self, challenge_id, mix, *, confirmed=False):
        assert confirmed
        self.calls.append(("runs_start", dict(mix)))
        for agent, count in mix.items():
            for _ in range(count):
                self.runs.append({"id": f"run{len(self.runs)}", "taskAgentCodename": agent, "status": "running"})

    def run_trial_qa(self, challenge_id, *, confirmed=False):
        assert confirmed
        self.calls.append(("trial_qa",))
        self.trial = "running"

    def wait(self, challenge_id, *, timeout_min=180):
        if self.criteria["scopeGate"] == "running":
            self.criteria["scopeGate"] = "passed"
        if self.image == "building":
            self.image = "ready"
        if self.criteria["dynamicChecks"] == "running":
            self.criteria["dynamicChecks"] = "passed" if self.quality_verdict == "pass" else "failed"
        for run in self.runs:
            if run["status"] == "running":
                results = self.run_script.get(run["taskAgentCodename"], [])
                passed = results.pop(0) if results else False
                run.update(status="completed", verdict="pass" if passed else "fail")
                if passed:
                    run["sequenceLength"] = LONG
        if self.trial == "running":
            self.trial = "passed"

    def submit(self, challenge_id, *, as_quest=None, confirm_submit=False):
        assert confirm_submit
        self.calls.append(("submit",))
        self.submitted = True
        self.status = "submitted"

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]


# Orion solves once (first run), everything else fails: meets every rule.
GOOD_SCRIPT = {"Orion": [True, False, False, False]}


class PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"CONTRIBUTIONS_DIR": self.tmp.name})
        self.env.start()
        self.c = Contribution(id="acme-widgets-1", repo="acme/widgets", base_commit="abc")
        self.c.artifacts_dir.mkdir(parents=True)
        for name in ARTIFACT_FILES:
            self.c.artifact(name).write_text(f"{name} content\n", encoding="utf-8")
        self.c.artifact("task.json").write_text(json.dumps({"title": "t"}), encoding="utf-8")
        self.c.save()
        self.logs: list[str] = []
        self.asked: list[str] = []
        # The pause after a wait that returned at once.
        self.no_pause = patch("contribute.pipeline.QUICK_WAIT_PAUSE_SEC", 0)
        self.no_pause.start()

    def tearDown(self) -> None:
        self.no_pause.stop()
        self.env.stop()
        self.tmp.cleanup()

    def make(self, shipd, *, auto=True, budget=500.0, answer=True, auto_submit=False, saver=True,
             run_reviewer=None, reviser=None, cleanup=None):
        def confirm(question: str) -> bool:
            self.asked.append(question)
            return answer

        gate = SpendGate(self.c, auto=auto, budget=budget, confirm=confirm, log=self.logs.append)
        return Pipeline(
            self.c, shipd, gate, auto_submit=auto_submit, token_saver=saver,
            gates=lambda c: [], run_reviewer=run_reviewer, reviser=reviser, cleanup=cleanup,
            confirm=confirm, log=self.logs.append,
        )

    def test_full_auto_run_one_rollout_at_a_time(self) -> None:
        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertTrue(shipd.submitted)
        launches = [call[1] for call in shipd.calls if call[0] == "runs_start"]
        self.assertEqual(len(launches), 8)
        self.assertTrue(all(sum(mix.values()) == 1 for mix in launches))
        self.assertEqual(launches[0], {"Orion": 1})
        self.assertEqual(launches[-1], {"Vega": 1})
        # 0.5 prechecks + 4 scope + 0.5 image + 30 quality + 104 rollouts + 30 Trial QA
        self.assertEqual(self.c.tokens_spent(), 170.5)
        self.assertEqual(load_contribution(self.c.id).stage, "submitted")
        self.assertEqual(self.asked, [])  # auto: nothing asked

    def test_without_token_saver_every_run_starts_at_once(self) -> None:
        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, auto_submit=True, saver=False).run()
        self.assertTrue(outcome.ok, outcome.message)
        launches = [call[1] for call in shipd.calls if call[0] == "runs_start"]
        self.assertEqual(launches, [{"Orion": 4, "Vega": 4}])
        self.assertEqual(self.c.tokens_spent(), 170.5)

    def test_image_builds_alongside_prechecks(self) -> None:
        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        self.make(shipd, auto_submit=True).run()
        names = shipd.names()
        self.assertEqual(names[:4], ["create", "prechecks", "image_build", "scope_gate"])
        self.assertEqual(names.count("image_build"), 1)

    def test_every_field_is_saved_on_the_draft(self) -> None:
        shipd = FakeShipd()
        shipd.drop_once = {"approach.md"}
        self.make(shipd, budget=4.5).run()
        self.assertEqual(shipd.names()[:2], ["create", "push"])  # re-pushed once
        self.assertIn("solutionApproach", shipd.saved["files"])

    def test_field_that_never_saves_stops(self) -> None:
        class Lossy(FakeShipd):
            def content(self, challenge_id):
                return {"task": self.saved["task"], "files": {}}

        shipd = Lossy()
        outcome = self.make(shipd).run()
        self.assertIn("did not save", outcome.message)
        self.assertIn("solution.patch", outcome.message)
        self.assertNotIn("approach.md", outcome.message)  # optional: reported, not blocking
        self.c = load_contribution(self.c.id)
        outcome = self.make(shipd).run()
        self.assertIn("solution.patch", outcome.message)
        self.assertEqual(shipd.names(), ["create", "push"])

    def test_submit_waits_for_confirmation_and_resumes_without_resubmitting(self) -> None:
        class VerifyingShipd(FakeShipd):
            verification = "verifying"

            def submit(self, challenge_id, *, as_quest=None, confirm_submit=False):
                assert confirm_submit
                self.calls.append(("submit",))
                return {"problemId": challenge_id, "outcome": "verifying", "status": "draft"}

            def problems_view(self, challenge_id):
                return {"status": "draft" if self.verification == "verifying" else "pending_review",
                        "submitVerification": {"status": self.verification}}

        shipd = VerifyingShipd(run_script=GOOD_SCRIPT)
        cleaned = []
        pipeline = self.make(shipd, auto_submit=True, cleanup=lambda c: cleaned.append(c.stage))
        pipeline.wait_timeout_min = 0
        pending = pipeline.run()
        self.assertTrue(pending.pending, pending.message)
        self.assertEqual(cleaned, [])
        self.c = load_contribution(self.c.id)
        self.assertEqual(self.c.stage, "verifying")

        shipd.verification = "submitted"
        finished = self.make(shipd, auto_submit=True, cleanup=lambda c: cleaned.append(c.stage)).run()
        self.assertTrue(finished.ok, finished.message)
        self.assertEqual(shipd.names().count("submit"), 1)
        self.assertEqual(cleaned, ["submitted"])

    def test_failed_verification_is_blocked_until_content_is_revised(self) -> None:
        self.submitted(FakeShipd())
        self.c.advance("verifying")
        shipd = FakeShipd()
        shipd.problems_view = lambda _: {
            "status": "draft",
            "submitVerification": {"status": "failed", "failureSummary": "Harbor rebuild did not pass."},
        }
        failure = self.make(shipd, auto_submit=True).run()
        self.assertFalse(failure.ok)
        self.assertIn("Harbor rebuild", failure.message)
        self.assertEqual(load_contribution(self.c.id).stage, "revising")
        self.assertIn("needs a content revision", self.make(shipd, auto_submit=True).run().message)
        self.assertEqual(shipd.names(), [])

    def test_auto_repairs_one_failed_check_using_shipds_feedback(self) -> None:
        from contribute.create import CreateResult

        class PrecheckFeedback(FakeShipd):
            def checks_view(self, challenge_id):
                view = super().checks_view(challenge_id)
                for criterion in view["readiness"]["criteria"]:
                    if criterion["id"] == "prechecks" and criterion["status"] == "failed":
                        criterion["detail"] = "The prompt contains prohibited list formatting."
                return view

        shipd = PrecheckFeedback(run_script=GOOD_SCRIPT)
        shipd.criteria["prechecks"] = "failed"
        feedback_received = []

        def revise(c, feedback):
            feedback_received.append(feedback)
            c.artifact("description.md").write_text("A revised task written in prose.\n")
            shipd.criteria["prechecks"] = "pending"
            return CreateResult(True, "revised")

        outcome = self.make(shipd, auto_submit=True, reviser=revise).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(feedback_received, ["The prompt contains prohibited list formatting."])
        self.assertEqual(shipd.names().count("create"), 1)
        self.assertEqual(shipd.names().count("push"), 1)
        self.assertEqual(shipd.names().count("submit"), 1)

    def test_auto_still_asks_before_submit(self) -> None:
        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, answer=False).run()
        self.assertFalse(outcome.ok)
        self.assertFalse(shipd.submitted)
        self.assertEqual(len(self.asked), 1)
        self.assertIn("cannot be undone", self.asked[0])

    def test_budget_stops_before_overspending(self) -> None:
        shipd = FakeShipd()
        outcome = self.make(shipd, budget=10).run()
        self.assertIn("not approved", outcome.message)
        self.assertNotIn("run_all", shipd.names())
        self.assertEqual(self.c.tokens_spent(), 5)  # prechecks, Scope Gate, image build

    def test_second_orion_pass_stops_early(self) -> None:
        shipd = FakeShipd(run_script={"Orion": [True, True]})
        outcome = self.make(shipd).run()
        self.assertIn("Orion passed 2/2", outcome.message)
        orion = [c for c in shipd.calls if c[0] == "runs_start" and "Orion" in c[1]]
        self.assertEqual(len(orion), 2)  # runs 3 and 4 never paid for

    def test_never_pays_twice_for_unreadable_image(self) -> None:
        shipd = FakeShipd()
        shipd.image_status_override = "???"
        outcome = self.make(shipd).run()
        self.assertEqual(shipd.names().count("image_build"), 1)
        self.assertIn("already paid", outcome.message)

    def test_quality_check_failure_stops(self) -> None:
        shipd = FakeShipd()
        shipd.quality_verdict = "fail"
        outcome = self.make(shipd).run()
        self.assertIn("Quality checks failed", outcome.message)
        self.assertNotIn("runs_start", shipd.names())

    def test_interactive_decline_spends_nothing(self) -> None:
        shipd = FakeShipd()
        outcome = self.make(shipd, auto=False, budget=None, answer=False).run()
        self.assertIn("prechecks", outcome.message)
        self.assertEqual(self.c.tokens_spent(), 0)
        self.assertIn("0.5 Shipd tokens", self.asked[0])
        self.assertEqual(shipd.names(), ["create"])

    def test_changed_content_is_pushed_and_rechecked(self) -> None:
        shipd = FakeShipd()
        pipeline = self.make(shipd, budget=4.5)
        pipeline.run()
        self.assertEqual(shipd.names().count("create"), 1)
        self.c.artifact("description.md").write_text("revised\n", encoding="utf-8")
        pipeline.step()
        self.assertEqual(shipd.names().count("push"), 1)
        self.assertEqual(self.c.pushed_hash, artifacts_hash(self.c))

    def test_parallel_workers_never_exceed_shared_budget(self) -> None:
        shared = SharedBudget(10)  # room for two Scope Gates (4 each), not three
        contributions = []
        for i in range(3):
            c = Contribution(id=f"acme-widgets-p{i}", repo="acme/widgets")
            c.artifacts_dir.mkdir(parents=True)
            for name in ARTIFACT_FILES:
                c.artifact(name).write_text(f"{name} {i}\n", encoding="utf-8")
            c.save()
            contributions.append(c)

        def work(c: Contribution):
            gate = SpendGate(c, auto=True, budget=500, confirm=lambda q: True,
                             log=lambda m: None, shared=shared)
            return Pipeline(c, FakeShipd(), gate, gates=lambda c: [],
                            confirm=lambda q: True, log=lambda m: None).run()

        with ThreadPoolExecutor(max_workers=3) as pool:
            outcomes = list(pool.map(work, contributions))

        self.assertLessEqual(shared.spent, 10)
        self.assertLessEqual(sum(c.tokens_spent() for c in contributions), 10)
        self.assertTrue(all(o.done and not o.ok for o in outcomes))

    def test_refused_command_refunds_shared_reservation(self) -> None:
        shared = SharedBudget(100)
        shipd = FakeShipd()

        def refuse(challenge_id, *, confirmed=False):
            raise ShipdCliError(["checks", "run-scope-gate"], 1, "Connect a GitHub account first")

        shipd.run_scope_gate = refuse
        gate = SpendGate(self.c, auto=True, budget=500, confirm=lambda q: True,
                         log=self.logs.append, shared=shared)
        outcome = Pipeline(self.c, shipd, gate, gates=lambda c: [], confirm=lambda q: True,
                           log=self.logs.append).run()
        self.assertIn("GitHub account", outcome.message)
        # Only the prechecks and the image build that started next to them are spent.
        self.assertEqual(shared.spent, 1)
        self.assertEqual(self.c.tokens_spent(), 1)

    def test_failed_local_gate_stops_before_shipd(self) -> None:
        failing = GateResult("Dockerfile")
        failing.add("BLOCKER", "WORKDIR must be /app", "WORKDIR /src")
        shipd = FakeShipd()
        gate = SpendGate(self.c, auto=True, budget=500, confirm=lambda q: True, log=self.logs.append)
        outcome = Pipeline(self.c, shipd, gate, gates=lambda c: [failing],
                           confirm=lambda q: True, log=self.logs.append).run()
        self.assertIn("WORKDIR must be /app", outcome.message)
        self.assertEqual(shipd.calls, [])
        # Same content again: gates are not re-run, still blocked.
        again = Pipeline(self.c, shipd, gate, gates=lambda c: self.fail("re-ran gates"),
                         confirm=lambda q: True, log=self.logs.append).run()
        self.assertIn("nothing was pushed", again.message)

    def test_edit_after_rollouts_is_not_pushed_in_auto(self) -> None:
        shipd = FakeShipd(run_script={"Orion": [False]})
        self.make(shipd, budget=0.5 + 4 + 0.5 + 31.5 + 16).run()  # stops after the first Orion run
        self.assertEqual(len(shipd.runs), 1)
        self.c.artifact("description.md").write_text("tweaked\n", encoding="utf-8")
        outcome = self.make(shipd).run()
        self.assertIn("would stale 16 tokens", outcome.message)
        self.assertNotIn("push", shipd.names())

    def test_edit_waits_for_runs_in_flight(self) -> None:
        shipd = FakeShipd()
        self.c.challenge_id = CHALLENGE
        self.c.pushed_hash = "old"
        self.c.gates = {"content": artifacts_hash(self.c), "ok": True}
        shipd.runs.append({"taskAgentCodename": "Orion", "status": "running"})
        self.make(shipd).step()
        self.assertNotIn("push", shipd.names())
        self.assertEqual(shipd.runs[0]["status"], "completed")  # waited

    # --- accepted on the first try: review rollouts before Trial QA -------------

    def test_misgraded_rollout_stops_before_trial_qa_and_is_cached(self) -> None:
        from contribute.run_review import RunReview, RunVerdict

        reviews = []

        def reviewer(c, parsed):
            reviews.append(list(parsed.ids))
            return RunReview(
                verdicts=[RunVerdict(run=parsed.ids[1], verdict="unfair_fail",
                                     explanation="test pins the error text", fix="assert the error type only")],
                summary="one unfair fail",
            )

        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, run_reviewer=reviewer).run()
        self.assertIn("misgraded", outcome.message)
        self.assertIn("unfair_fail", " ".join(outcome.options))
        self.assertNotIn("trial_qa", shipd.names())
        self.assertEqual(len(reviews[0]), 8)
        self.make(shipd, run_reviewer=reviewer).run()
        self.assertEqual(len(reviews), 1)  # same runs: not reviewed (or paid for) twice

    def test_clean_rollout_review_proceeds_to_trial_qa(self) -> None:
        from contribute.run_review import RunReview

        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, auto_submit=True,
                            run_reviewer=lambda c, p: RunReview(verdicts=[], summary="all fair")).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertIn("trial_qa", shipd.names())

    def test_stale_runs_do_not_count(self) -> None:
        shipd = FakeShipd()
        for i in range(4):
            shipd.runs.append({"id": f"old{i}", "codename": "Orion", "status": "completed",
                               "verdict": "fail", "stale": True})
        self.make(shipd, budget=0.5 + 4 + 0.5 + 31.5 + 16).run()
        launches = [c[1] for c in shipd.calls if c[0] == "runs_start"]
        self.assertEqual(launches, [{"Orion": 1}])  # starts over: stale runs ignored

    # --- after submit: accepted, pending, returned ------------------------------

    def test_disk_is_freed_only_after_submit(self) -> None:
        cleaned = []
        outcome = self.make(FakeShipd(run_script=GOOD_SCRIPT), auto_submit=True,
                            cleanup=lambda c: cleaned.append(c.stage)).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(cleaned, ["submitted"])

        cleaned.clear()
        self.c = Contribution(id="acme-widgets-2", repo="acme/widgets", base_commit="abc")
        self.c.artifacts_dir.mkdir(parents=True)
        for name in ARTIFACT_FILES:
            self.c.artifact(name).write_text(f"{name} content\n", encoding="utf-8")
        self.c.save()
        outcome = self.make(FakeShipd(run_script=GOOD_SCRIPT), answer=False,
                            cleanup=lambda c: cleaned.append(c.stage)).run()
        self.assertFalse(outcome.ok)
        self.assertEqual(cleaned, [])  # not submitted: keep everything to resume

    def submitted(self, shipd) -> None:
        self.c.challenge_id = CHALLENGE
        self.c.pushed_hash = artifacts_hash(self.c)
        self.c.gates = {"content": self.c.pushed_hash, "ok": True}
        self.c.advance("submitted")
        self.c.save()

    def test_accepted_after_submit(self) -> None:
        shipd = FakeShipd()
        self.submitted(shipd)
        shipd.status = "accepted"
        outcome = self.make(shipd).run()
        self.assertTrue(outcome.ok)
        self.assertEqual(load_contribution(self.c.id).stage, "accepted")

    def test_still_processing_after_submit(self) -> None:
        shipd = FakeShipd()
        self.submitted(shipd)
        shipd.status = "verifying"
        outcome = self.make(shipd).run()
        self.assertFalse(outcome.ok)
        self.assertIn("still processing", outcome.message)
        self.assertEqual(shipd.calls, [])

    def test_returned_without_reviser_says_how_to_revise(self) -> None:
        shipd = FakeShipd()
        self.submitted(shipd)
        shipd.status = "reverted"
        shipd.feedback = "Test test_null_group pins the exact error message; the prompt never states it."
        outcome = self.make(shipd).run()
        self.assertIn("revise", outcome.options[0])
        saved = load_contribution(self.c.id)
        self.assertEqual(saved.stage, "revising")
        self.assertIn("pins the exact error", saved.revisions[0]["feedback"])

    def test_returned_is_revised_and_resubmitted(self) -> None:
        from contribute.create import CreateResult

        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        self.submitted(shipd)
        shipd.status = "changes_requested"
        shipd.feedback = "The prompt never says how empty groups behave; state it or drop that test."
        shipd.runs = [{"id": f"r{i}", "codename": "Nova", "status": "completed", "verdict": "fail"} for i in range(4)]
        shipd.criteria = {"prechecks": "passed", "scopeGate": "passed", "dynamicChecks": "passed"}
        shipd.image = "ready"
        revisions = []

        def reviser(c, feedback):
            revisions.append(feedback)
            c.artifact("description.md").write_text("Revised prompt that states empty groups.\n")
            shipd.runs = []  # Shipd stales the old runs once the edit lands
            shipd.status = "draft"
            return CreateResult(True, "revised")

        outcome = self.make(shipd, auto_submit=True, reviser=reviser).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(len(revisions), 1)
        self.assertIn("push", shipd.names())  # revision pushed despite earlier finished runs
        self.assertTrue(shipd.submitted)

    def test_wait_exit_1_reads_the_verdicts_instead_of_stopping(self) -> None:
        class FailingWait(FakeShipd):
            # `checks wait` exits 1 when a run finishes as failed.
            def wait(self, challenge_id, *, timeout_min=180):
                super().wait(challenge_id, timeout_min=timeout_min)
                if any(r.get("verdict") == "fail" for r in self.runs):
                    raise ShipdCliError(["checks", "wait"], 1, "1 run failed")

        shipd = FailingWait(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertTrue(shipd.submitted)

    def test_wait_auth_error_still_stops(self) -> None:
        class BrokenWait(FakeShipd):
            def wait(self, challenge_id, *, timeout_min=180):
                raise ShipdCliError(["checks", "wait"], 2, "not signed in")

        outcome = self.make(BrokenWait()).run()
        self.assertIn("exit 2", outcome.message)

    def test_a_stop_request_ends_the_run_before_the_next_paid_step(self) -> None:
        class StopWhileWaiting(FakeShipd):
            def wait(self, challenge_id, *, timeout_min=180):
                super().wait(challenge_id, timeout_min=timeout_min)
                STOP_REQUESTED.set()

        shipd = StopWhileWaiting(run_script=GOOD_SCRIPT)
        try:
            outcome = self.make(shipd, auto_submit=True).run()
        finally:
            STOP_REQUESTED.clear()
        self.assertFalse(outcome.ok)
        self.assertIn("Stopped by request", outcome.message)
        self.assertFalse(shipd.submitted)
        self.assertFalse(outcome.transient)

    def test_wait_is_chunked_and_a_quick_timeout_does_not_spin(self) -> None:
        waits = []

        class QuickTimeout(FakeShipd):
            def wait(self, challenge_id, *, timeout_min=180):
                waits.append(timeout_min)
                raise ShipdCliError(["checks", "wait"], 124, "still running")

        pipeline = self.make(QuickTimeout())
        pipeline.c.challenge_id = "ch1"
        pipeline._wait()
        self.assertEqual(waits, [WAIT_CHUNK_MIN])  # returned instead of re-asking at once

    def test_a_stopped_gate_run_is_not_cached_as_a_failure(self) -> None:
        def interrupted_gates(c):
            STOP_REQUESTED.set()  # the Ctrl+C also killed the gate's containers
            return [GateResult("tests in Docker")]

        pipeline = self.make(FakeShipd())
        pipeline.gates = interrupted_gates
        try:
            outcome = pipeline.run()
        finally:
            STOP_REQUESTED.clear()
        self.assertIn("Stopped by request", outcome.message)
        self.assertEqual(self.c.gates, {})

    def test_a_lost_create_answer_reuses_the_draft_it_made(self) -> None:
        class LostAnswer(FakeShipd):
            def __init__(self):
                super().__init__(run_script=GOOD_SCRIPT)
                self.creates = 0

            def create(self, content_dir):
                self.creates += 1
                if self.creates == 1:
                    super().create(content_dir)  # the draft exists on Shipd…
                    raise ShipdCliError(["problems", "create"], 1, "socket hang up")  # …the answer is lost
                return super().create(content_dir)

            def problems_list(self, *, status=None, limit=None):
                return {"problems": [{"id": CHALLENGE, "title": "t", "status": "draft"},
                                     {"id": "b" * 32, "title": "another task", "status": "draft"}]}

        shipd = LostAnswer()
        first = self.make(shipd, auto_submit=True).run()
        self.assertTrue(first.transient, first.message)
        outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(shipd.creates, 1)  # no second draft
        self.assertEqual(load_contribution(self.c.id).challenge_id, CHALLENGE)

    def test_running_prechecks_are_waited_for_not_rerun(self) -> None:
        class AsyncPrechecks(FakeShipd):
            def run_prechecks(self, challenge_id):
                self.calls.append(("prechecks",))
                self.criteria["prechecks"] = "running"

            def wait(self, challenge_id, *, timeout_min=180):
                if self.criteria["prechecks"] == "running":
                    self.criteria["prechecks"] = "passed"
                super().wait(challenge_id, timeout_min=timeout_min)

        shipd = AsyncPrechecks(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(shipd.names().count("prechecks"), 1)

    def test_failed_trial_qa_is_not_reviewed_again(self) -> None:
        from contribute.run_review import RunReview

        class FailingTrial(FakeShipd):
            def wait(self, challenge_id, *, timeout_min=180):
                trial_ran = self.trial == "running"
                super().wait(challenge_id, timeout_min=timeout_min)
                if trial_ran:
                    self.trial = "failed"

        reviews = []

        def reviewer(c, parsed):
            reviews.append(parsed.ids)
            return RunReview(verdicts=[], summary="all fair")

        shipd = FailingTrial(run_script=GOOD_SCRIPT)
        self.make(shipd, run_reviewer=reviewer).run()
        self.assertEqual(len(reviews), 1)  # before paying for Trial QA
        self.c.run_review = {}
        outcome = self.make(shipd, run_reviewer=reviewer).run()
        self.assertEqual(outcome.message, "Trial QA failed.")
        self.assertEqual(len(reviews), 1)  # a known failure costs no LLM review

    def test_revision_round_trip_fits_in_one_run(self) -> None:
        # Accepted flow, then returned → revised → full re-run → resubmitted.
        from contribute.create import CreateResult

        shipd = FakeShipd(run_script={"Orion": [True, False, False, False] * 2})

        def reviser(c, feedback):
            c.artifact("description.md").write_text("Revised prompt.\n")
            shipd.runs = []
            shipd.criteria = {"prechecks": "pending", "scopeGate": "pending", "dynamicChecks": "pending"}
            shipd.image, shipd.trial, shipd.status, shipd.submitted = "none", "not_run", "draft", False
            return CreateResult(True, "revised")

        outcome = self.make(shipd, auto_submit=True, budget=1000).run()
        self.assertTrue(outcome.ok, outcome.message)
        shipd.status, shipd.feedback = "changes_requested", "State how empty groups behave in the prompt."
        outcome = self.make(shipd, auto_submit=True, budget=1000, reviser=reviser).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertTrue(shipd.submitted)

    def test_auto_requires_budget(self) -> None:
        with self.assertRaises(ValueError):
            SpendGate(self.c, auto=True, budget=None, confirm=lambda q: True, log=print)

    def test_blocked_repo_stops_before_anything(self) -> None:
        self.c.repo = "apache/kafka"
        shipd = FakeShipd()
        outcome = self.make(shipd).run()
        self.assertIn("blocklist", outcome.message)
        self.assertEqual(shipd.calls, [])


    # --- fill a draft, run every check, wait, verify, submit ---------------------

    def test_old_labels_are_fixed_before_the_draft_is_filled(self) -> None:
        self.c.artifact("task.json").write_text(
            json.dumps({"title": "t", "category": "Feature", "difficulty": "Hard"}), encoding="utf-8")
        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(shipd.saved["task"], {"title": "t", "category": "Feature Request"})

    def test_relabelling_does_not_rerun_the_local_gates(self) -> None:
        self.c.artifact("task.json").write_text(json.dumps({"title": "t", "category": "Bug"}), encoding="utf-8")
        self.c.gates = {"content": artifacts_hash(self.c), "ok": True}
        self.c.save()
        ran = []
        pipeline = self.make(FakeShipd(run_script=GOOD_SCRIPT), auto_submit=True)
        pipeline.gates = lambda c: ran.append(1) or []
        self.assertTrue(pipeline.run().ok)
        self.assertEqual(ran, [])
        self.assertEqual(json.loads(self.c.artifact("task.json").read_text())["category"], "Bugfix")

    def test_an_empty_draft_is_filled_instead_of_creating_another(self) -> None:
        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        pipeline = self.make(shipd, auto_submit=True)
        pipeline.adopt_draft = lambda: "d" * 32
        outcome = pipeline.run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertNotIn("create", shipd.names())
        self.assertEqual(shipd.names()[0], "push")
        self.assertEqual(load_contribution(self.c.id).challenge_id, "d" * 32)
        self.assertIn("solutionPatch", shipd.saved["files"])
        self.assertTrue(shipd.submitted)

    def test_no_draft_to_adopt_creates_one(self) -> None:
        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        pipeline = self.make(shipd, auto_submit=True)
        pipeline.adopt_draft = lambda: None
        self.assertTrue(pipeline.run().ok)
        self.assertEqual(shipd.names()[0], "create")

    def test_a_wait_that_times_out_keeps_waiting_in_the_same_round(self) -> None:
        # The CLI reports its own timeout as exit 1 ("Timed out waiting for checks.").
        clock = [0.0]
        waits = []

        class SlowChecks(FakeShipd):
            def wait(self, challenge_id, *, timeout_min=180):
                waits.append(timeout_min)
                clock[0] += timeout_min * 60
                if len(waits) < 3:
                    raise ShipdCliError(["checks", "wait"], 1, "Timed out waiting for checks.")

        pipeline = self.make(SlowChecks())
        pipeline.c.challenge_id = CHALLENGE
        with patch("contribute.pipeline.time.monotonic", lambda: clock[0]):
            pipeline._wait()
        self.assertEqual(len(waits), 3)

    def test_a_wait_stops_asking_at_its_overall_limit(self) -> None:
        clock = [0.0]
        waits = []

        class NeverDone(FakeShipd):
            def wait(self, challenge_id, *, timeout_min=180):
                waits.append(timeout_min)
                clock[0] += timeout_min * 60
                raise ShipdCliError(["checks", "wait"], 1, "Timed out waiting for checks.")

        pipeline = self.make(NeverDone())
        pipeline.c.challenge_id = CHALLENGE
        pipeline.wait_timeout_min = 2 * WAIT_CHUNK_MIN
        with patch("contribute.pipeline.time.monotonic", lambda: clock[0]):
            pipeline._wait()
        self.assertEqual(sum(waits), 2 * WAIT_CHUNK_MIN)

    def test_prechecks_reported_per_stage_are_waited_for(self) -> None:
        class StagedPrechecks(FakeShipd):
            started = False

            def run_prechecks(self, challenge_id):
                self.calls.append(("prechecks",))
                self.started = True

            def checks_view(self, challenge_id):
                view = super().checks_view(challenge_id)
                if self.started and self.criteria["prechecks"] == "pending":
                    view["prechecks"] = {"descriptionLint": {"status": "running"}, "patchApply": {"status": "passed"}}
                return view

            def wait(self, challenge_id, *, timeout_min=180):
                if self.started:
                    self.criteria["prechecks"] = "passed"
                super().wait(challenge_id, timeout_min=timeout_min)

        shipd = StagedPrechecks(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(shipd.names().count("prechecks"), 1)  # paid once, not once per round

    def test_a_failed_image_build_is_repaired_from_shipds_build_error(self) -> None:
        from contribute.create import CreateResult

        class BrokenImage(FakeShipd):
            broken = True

            def image_status(self, challenge_id):
                if self.broken and self.image != "none":
                    return {"image": {"hasImage": False, "lastBuildFailedForCurrentInputs": True},
                            "build": {"status": "failed", "error": "apt-get: unable to locate package libfoo"}}
                return super().image_status(challenge_id)

        shipd = BrokenImage(run_script=GOOD_SCRIPT)
        feedback = []

        def revise(c, text):
            feedback.append(text)
            c.artifact("Dockerfile").write_text("FROM fixed\n", encoding="utf-8")
            shipd.broken = False
            shipd.image = "none"
            return CreateResult(True, "revised")

        outcome = self.make(shipd, auto_submit=True, reviser=revise).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(len(feedback), 1)
        self.assertIn("libfoo", feedback[0])
        self.assertEqual(shipd.names().count("image_build"), 2)

    def test_a_failed_image_build_without_a_reviser_names_the_error(self) -> None:
        class BrokenImage(FakeShipd):
            def image_status(self, challenge_id):
                if self.image != "none":
                    return {"image": {"lastBuildFailedForCurrentInputs": True},
                            "build": {"status": "failed", "error": "no space left on device"}}
                return super().image_status(challenge_id)

        outcome = self.make(BrokenImage()).run()
        self.assertFalse(outcome.ok)
        self.assertIn("no space left", outcome.message)

    def test_a_failed_rebuild_check_stops_before_the_rollouts_are_paid(self) -> None:
        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        shipd.criteria["rebuildSafe"] = "failed"
        outcome = self.make(shipd, auto_submit=True).run()
        self.assertFalse(outcome.ok)
        self.assertIn("rebuild check", outcome.message)
        self.assertNotIn("runs_start", shipd.names())
        self.assertEqual(self.c.tokens_spent(), 36.5)  # checks only

    def test_shipds_rollout_verdicts_win_over_the_local_run_list(self) -> None:
        class OddVerdicts(FakeShipd):
            # Runs whose verdict words this agent cannot read.
            def runs_list(self, challenge_id):
                return {"runs": [dict(r, verdict="resolved-ish") if r["status"] == "completed" else r
                                 for r in self.runs]}

        shipd = OddVerdicts(run_script=GOOD_SCRIPT)
        for cid in ("agentSolvable", "agentCodenameCoverage", "agentPassSequenceLength", "agentPassRate"):
            shipd.criteria[cid] = "passed"
        from contribute.pipeline import ROLLOUT_CRITERIA
        for cid in ROLLOUT_CRITERIA:
            shipd.criteria[cid] = "passed"
        outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertNotIn("runs_start", shipd.names())  # nothing more bought

    def test_a_default_budget_grows_by_what_a_repair_must_recheck(self) -> None:
        from contribute.create import CreateResult

        shipd = FakeShipd(run_script=GOOD_SCRIPT)
        shipd.quality_verdict = "fail"
        shipd.checks_view_base = shipd.checks_view

        def view(challenge_id):
            v = shipd.checks_view_base(challenge_id)
            v["dynamicChecks"] = {"feedback": "Tests do not cover the null case."}
            return v

        shipd.checks_view = view

        def revise(c, text):
            c.artifact("test.patch").write_text("better tests\n", encoding="utf-8")
            shipd.quality_verdict = "pass"
            for key in shipd.criteria:
                shipd.criteria[key] = "pending"
            shipd.image = "none"
            return CreateResult(True, "revised")

        shared = SharedBudget(170.5)
        gate = SpendGate(self.c, auto=True, budget=170.5, confirm=lambda q: True, log=self.logs.append,
                         shared=shared, flexible=True)
        outcome = Pipeline(self.c, shipd, gate, auto_submit=True, gates=lambda c: [], reviser=revise,
                           confirm=lambda q: True, log=self.logs.append).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(gate.budget, 170.5 + 36.5)  # prechecks, Scope Gate, image, quality once more
        self.assertEqual(shared.total, 170.5 + 36.5)
        self.assertEqual(self.c.tokens_spent(), 170.5 + 36.5)

    def test_a_budget_the_user_named_is_never_raised(self) -> None:
        self.c.pushed_hash = "h"
        self.c.record_spend("Scope Gate", 4, content="h")
        gate = SpendGate(self.c, auto=True, budget=50, confirm=lambda q: True, log=self.logs.append)
        self.assertEqual(gate.allow_recheck(), 0)
        self.assertEqual(gate.budget, 50)


    # --- things Shipd, the CLI or the disk can do that must not block a submit ---

    def test_a_stray_file_in_artifacts_does_not_change_the_content_hash(self) -> None:
        from contribute.pipeline import artifacts_hash

        before = artifacts_hash(self.c)
        for name in (".DS_Store", "task.json.tmp", "description.md~", "test.patch.orig"):
            self.c.artifact(name).write_text("junk")
        self.assertEqual(artifacts_hash(self.c), before)
        self.c.artifact("description.md").write_text("changed\n")
        self.assertNotEqual(artifacts_hash(self.c), before)

    def test_a_ds_store_after_the_rollouts_does_not_block_the_submit(self) -> None:
        class Finder(FakeShipd):
            def run_trial_qa(inner, challenge_id, *, confirmed=False):
                self.c.artifact(".DS_Store").write_text("finder")
                super().run_trial_qa(challenge_id, confirmed=confirmed)

        shipd = Finder(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(shipd.names().count("run_all"), 1)  # nothing paid twice
        self.assertTrue(shipd.submitted)

    def test_a_submit_that_never_reached_shipd_is_sent_again(self) -> None:
        class LostSubmit(FakeShipd):
            def submit(self, challenge_id, *, as_quest=None, confirm_submit=False):
                self.calls.append(("submit",))
                if self.names().count("submit") == 1:
                    raise ShipdCliError(["problems", "submit"], 124, "no answer after 300s")
                self.status = "submitted"
                return {"outcome": "submitted"}

        shipd = LostSubmit(run_script=GOOD_SCRIPT)
        with patch("contribute.pipeline.time.sleep") as sleep:
            outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(shipd.names().count("submit"), 2)
        self.assertEqual(sleep.call_count, 2)  # three looks at the untouched draft, then resend
        self.assertEqual(load_contribution(self.c.id).stage, "submitted")

    def test_a_submit_shipd_is_still_verifying_is_not_sent_again(self) -> None:
        class Verifying(FakeShipd):
            looks = 0

            def submit(self, challenge_id, *, as_quest=None, confirm_submit=False):
                self.calls.append(("submit",))
                return {"outcome": "verifying"}

            def problems_view(self, challenge_id):
                self.looks += 1
                if self.looks <= 5:
                    return {"status": "draft", "submitVerification": {"status": "verifying"}}
                # A finished verification word this code has not seen before.
                return {"status": "pending_review", "submitVerification": {"status": "passed"}}

        shipd = Verifying(run_script=GOOD_SCRIPT)
        with patch("contribute.pipeline.time.sleep"):
            outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(shipd.names().count("submit"), 1)

    def test_waits_that_answer_at_once_do_not_use_up_the_rounds(self) -> None:
        class OldFailure(FakeShipd):
            # An earlier failed job makes every wait exit 1 immediately; the
            # jobs still running finish only on every 30th look.
            waits = 0

            def wait(self, challenge_id, *, timeout_min=180):
                self.waits += 1
                if self.waits % 30 == 0:
                    super().wait(challenge_id, timeout_min=timeout_min)
                raise ShipdCliError(["checks", "wait"], 1, "1 run failed")

        shipd = OldFailure(run_script=GOOD_SCRIPT)
        outcome = self.make(shipd, auto_submit=True).run()
        self.assertTrue(outcome.ok, outcome.message)
        self.assertGreater(shipd.waits, 40)  # more looks than rounds
        self.assertEqual(shipd.names().count("trial_qa"), 1)

    def test_quick_waits_are_bounded_by_the_wait_limit(self) -> None:
        class Stuck(FakeShipd):
            def wait(self, challenge_id, *, timeout_min=180):
                raise ShipdCliError(["checks", "wait"], 1, "1 run failed")

        pipeline = self.make(Stuck(run_script=GOOD_SCRIPT), auto_submit=True)
        pipeline.wait_timeout_min = 1
        outcome = pipeline.run()
        self.assertFalse(outcome.ok)
        self.assertIn("rounds without finishing", outcome.message)

    def test_a_quick_wait_pauses_and_a_slow_one_does_not(self) -> None:
        class Failing(FakeShipd):
            def wait(self, challenge_id, *, timeout_min=180):
                raise ShipdCliError(["checks", "wait"], 1, "1 run failed")

        pipeline = self.make(Failing())
        with patch("contribute.pipeline.QUICK_WAIT_PAUSE_SEC", 30), \
                patch("contribute.pipeline.STOP_REQUESTED") as stop:
            stop.wait.return_value = False
            stop.is_set.return_value = False
            pipeline._wait()
            stop.wait.assert_called_once_with(30)
            stop.wait.reset_mock()
            with patch("contribute.pipeline.time.monotonic", side_effect=[0, 0, 0, 400, 400, 400]):
                pipeline._wait()  # the failure came after a real wait
            stop.wait.assert_not_called()

    def test_a_paid_step_with_unreadable_output_is_recorded_not_paid_again(self) -> None:
        class Garbled(FakeShipd):
            def run_scope_gate(self, challenge_id, *, confirmed=False):
                super().run_scope_gate(challenge_id, confirmed=confirmed)
                if self.names().count("scope_gate") == 1:
                    raise ShipdCliError(["checks", "run-scope-gate"], 0, "unreadable --json output")

        shipd = Garbled(run_script=GOOD_SCRIPT)
        first = self.make(shipd, auto_submit=True).run()
        self.assertFalse(first.ok)
        self.assertTrue(first.transient)  # the batch resumes it
        self.c = load_contribution(self.c.id)
        self.assertGreater(self.c.tokens_spent(), 0)
        second = self.make(shipd, auto_submit=True).run()
        self.assertTrue(second.ok, second.message)
        self.assertEqual(shipd.names().count("scope_gate"), 1)


if __name__ == "__main__":
    unittest.main()
