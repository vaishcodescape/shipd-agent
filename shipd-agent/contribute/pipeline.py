# Drive a contribution through Shipd with the Shipd CLI, one step at a time.
#
# Every round re-reads Shipd's own state (`checks view --json`) and takes the
# single next step, so a stopped or crashed run resumes by running it again:
#
#   push content (every editor field, checked with `problems pull`)
#   → prechecks + image build → Scope Gate (image still building) → quality
#   checks → rollouts (all owed runs in one `runs start`, or one at a time
#   with the token saver) → Trial QA → submit
#
# Paid steps go through SpendGate: interactive confirmation by default, or
# auto mode capped by a token budget. Submitting needs its own opt-in.

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from contribute.run_rules import (
    CHECK_STAGES,
    RolloutDecision,
    RolloutRun,
    format_tally,
    plan_next_rollout,
    rule_for,
    tokens_spent_on_runs,
    trial_qa_cost,
)
from contribute.gates import GateResult, format_gates, gates_passed, run_local_gates
from contribute.scout import is_blocked
from contribute.shipd_cli import (
    IMAGE_BUILD,
    SCOPE_GATE,
    ShipdCli,
    ParsedRuns,
    ShipdCliError,
    can_submit,
    challenge_status,
    extract_feedback,
    criterion_status,
    find_challenge_id,
    find_draft_by_title,
    image_status_word,
    normalize_status,
    parse_agent_runs,
    readiness_criteria,
    submit_verification,
    trial_qa_status,
    unsaved_fields,
)
from contribute.state import Contribution, StopRequested, raise_if_stopped

if TYPE_CHECKING:
    from contribute.create import CreateResult
    from contribute.run_review import RunReview

# Quality checks are not priced as one step; budget them as solution quality
# plus test quality (12 + 12), the two charged stages.
QUALITY_CHECKS_ESTIMATE = sum(
    cost or 0 for name, cost in CHECK_STAGES if name in {"solution quality", "test quality"}
)

# Readiness criteria that judge the rollouts; any of them failing on Shipd
# stops the run even if the local run parser disagrees.
# agentSolvable and agentCodenameCoverage are left out: more runs fix them.
ROLLOUT_CRITERIA = (
    "agentFair",
    "agentOrionPassRate",
    "agentPassSequenceLength",
    "agentNoCheating",
    "agentNoEnvBlocker",
)

DEFAULT_MAX_ROUNDS = 40
# Longest single `checks wait`; the wait loops until wait_timeout_min.
WAIT_CHUNK_MIN = 10
EXIT_WAIT_NOTES = {1: "something finished as failed", 124: "timed out"}


def artifacts_hash(contribution: Contribution) -> str:
    digest = hashlib.sha256()
    if contribution.artifacts_dir.is_dir():
        for path in sorted(contribution.artifacts_dir.iterdir()):
            if path.is_file():
                digest.update(path.name.encode())
                digest.update(path.read_bytes())
    return digest.hexdigest()


class SharedBudget:
    """One Shipd token budget shared by parallel workers (one account balance)."""

    def __init__(self, total: float) -> None:
        self.total = total
        self.spent = 0.0
        self._lock = threading.Lock()

    def try_reserve(self, tokens: float) -> bool:
        """Atomically reserve ``tokens``; False when that would exceed the total."""
        with self._lock:
            if self.spent + tokens > self.total:
                return False
            self.spent += tokens
            return True

    def release(self, tokens: float) -> None:
        with self._lock:
            self.spent = max(0.0, self.spent - tokens)


class SpendGate:
    """Approves Shipd token spends: ask on the terminal, or auto within a budget."""

    def __init__(
        self,
        contribution: Contribution,
        *,
        auto: bool,
        budget: float | None,
        confirm: Callable[[str], bool],
        log: Callable[[str], None],
        shared: SharedBudget | None = None,
    ) -> None:
        if auto and budget is None:
            raise ValueError("Auto mode needs a token budget (--token-budget N).")
        self.contribution = contribution
        self.auto = auto
        self.budget = budget
        self.confirm = confirm
        self.log = log
        self.shared = shared

    def approve(self, step: str, tokens: float) -> bool:
        spent = self.contribution.tokens_spent()
        if self.budget is not None and spent + tokens > self.budget:
            self.log(
                f"Budget stop: {step} needs {tokens:g} tokens; {spent:g} of "
                f"{self.budget:g} already spent."
            )
            return False
        if not self.auto and not self.confirm(
            f"{step} costs {tokens:g} Shipd tokens (spent so far {spent:g}). Run it?"
        ):
            return False
        if self.shared is not None and not self.shared.try_reserve(tokens):
            self.log(
                f"Shared budget stop: {step} needs {tokens:g} tokens; "
                f"{self.shared.spent:g} of {self.shared.total:g} used across all workers."
            )
            return False
        if self.auto:
            self.log(f"Auto-approved {step}: {tokens:g} tokens (spent {spent + tokens:g}/{self.budget:g}).")
        return True

    def refund(self, tokens: float) -> None:
        """Give back a reservation whose Shipd command failed before charging."""
        if self.shared is not None:
            self.shared.release(tokens)

    def record(self, step: str, tokens: float) -> None:
        self.contribution.record_spend(step, tokens, content=self.contribution.pushed_hash)
        self.contribution.save()

    def already_paid(self, step: str) -> bool:
        """Whether ``step`` was already paid for on the current content."""
        content = self.contribution.pushed_hash
        return any(
            s.get("step") == step and s.get("content") == content
            for s in self.contribution.spends
        )


@dataclass
class Outcome:
    # done: stop the loop. ok: finished successfully (submitted).
    done: bool
    ok: bool = False
    message: str = ""
    options: list[str] = field(default_factory=list)
    retry_repo: bool = False
    pending: bool = False
    # Docker, network or server trouble: resuming the same contribution can get past it.
    transient: bool = False


CONTINUE = Outcome(done=False)


class Pipeline:
    def __init__(
        self,
        contribution: Contribution,
        cli: ShipdCli,
        gate: SpendGate,
        *,
        auto_submit: bool = False,
        token_saver: bool = True,
        gates: Callable[[Contribution], list[GateResult]] | None = None,
        run_reviewer: Callable[[Contribution, ParsedRuns], "RunReview"] | None = None,
        reviser: Callable[[Contribution, str], "CreateResult"] | None = None,
        cleanup: Callable[[Contribution], None] | None = None,
        wait_timeout_min: int = 180,
        confirm: Callable[[str], bool],
        log: Callable[[str], None] = print,
        progress: Callable[[str], None] = lambda step: None,
    ) -> None:
        self.c = contribution
        self.cli = cli
        self.gate = gate
        self.auto_submit = auto_submit
        # Token saver: launch rollouts one run at a time (each early stop saves
        # the runs not yet launched). Without it every owed run starts at once,
        # which takes one rollout's time instead of eight. Paid checks are
        # never paid twice on unchanged content either way.
        self.token_saver = token_saver
        self.gates = gates or run_local_gates
        # Pre-Trial-QA rollout review and post-submit revision (both need the
        # LLM; without them the pipeline stops and says what to run).
        self.run_reviewer = run_reviewer
        self.reviser = reviser
        # Frees the clone, dev image and caches once submitted (cleanup.release_disk).
        self.cleanup = cleanup
        self.wait_timeout_min = wait_timeout_min
        self.check_repair_attempted = False
        self.confirm = confirm
        self.log = log
        # Reports the step being worked on (contribute/tui.py STEPS).
        self.progress = progress

    # --- helpers ------------------------------------------------------------

    def _wait(self) -> None:
        self.log(f"Waiting for Shipd (up to {self.wait_timeout_min} min)…")
        # In chunks, so a stop request is noticed within WAIT_CHUNK_MIN.
        deadline = time.monotonic() + self.wait_timeout_min * 60
        while True:
            raise_if_stopped()
            chunk = max(1, min(WAIT_CHUNK_MIN, round((deadline - time.monotonic()) / 60)))
            started = time.monotonic()
            try:
                self.cli.wait(self.c.challenge_id, timeout_min=chunk)
                return
            except ShipdCliError as exc:
                # Only a wait that used its chunk is "still running"; a quick
                # 124 would otherwise poll Shipd in a tight loop.
                used_chunk = time.monotonic() - started >= chunk * 60 - 30
                if exc.exit_code == 124 and used_chunk and time.monotonic() < deadline - 30:
                    continue
                # 1: a check or run finished as failed (a failed rollout is often
                # the goal); 124: still running. Either way the next round reads
                # Shipd's verdicts instead of stopping on the exit code.
                if exc.exit_code not in (1, 124):
                    raise
                self.log(f"Wait ended ({EXIT_WAIT_NOTES[exc.exit_code]}); reading Shipd's verdicts.")
                return

    def _paid(
        self,
        step: str,
        tokens: float,
        action: Callable[[], object],
        *,
        once_per_content: bool = True,
    ) -> Outcome:
        # A check that already ran on this exact content would give the same
        # verdict: paying again only happens when a status was misread, so stop.
        if once_per_content and self.gate.already_paid(step):
            return Outcome(
                done=True,
                message=(
                    f"{step} was already paid for on this content and Shipd shows no "
                    "result for it; not paying again."
                ),
                options=[
                    f"Check it on Shipd: shipd checks view {self.c.challenge_id}",
                    "Change the content in artifacts/ to run it again.",
                ],
            )
        raise_if_stopped()
        if not self.gate.approve(step, tokens):
            return Outcome(done=True, message=f"Stopped before {step} (not approved).")
        try:
            action()
        except ShipdCliError as exc:
            # Exit 2 = nothing was dispatched; exit 1 = the quest refused it
            # (refusals print the page's message and charge nothing).
            if exc.exit_code in (1, 2):
                self.gate.refund(tokens)
            raise
        self.gate.record(step, tokens)
        self.log(f"Started {step}.")
        return CONTINUE

    def _failed(self, view: dict, criterion_id: str, what: str) -> Outcome:
        detail = next(
            (c.detail for c in readiness_criteria(view) if c.id == criterion_id), ""
        )
        if self.gate.auto and self.reviser and not self.check_repair_attempted and criterion_id in {
            "prechecks", "dynamicChecks",
        }:
            feedback = "\n".join(x for x in (detail, extract_feedback(view.get(criterion_id))) if x)
            if feedback:
                self.check_repair_attempted = True
                return self._revise_after_failure(criterion_id, feedback, f"{what} failed on Shipd")
        return Outcome(
            done=True,
            message=f"{what} failed on Shipd{': ' + detail if detail else ''}.",
            options=[
                f"Read the findings: shipd checks view {self.c.challenge_id}",
                "Fix the content in artifacts/, then run again (it pushes the changes).",
            ],
        )

    def _check_saved(self, *, allow_repush: bool = False) -> Outcome:
        """Read the draft back and re-push once if a field did not land."""
        c = self.c
        missing = unsaved_fields(self.cli.content(c.challenge_id), c.artifacts_dir)
        if missing and allow_repush:
            self.log(f"Draft differs in {', '.join(missing)}; pushing again.")
            self.cli.push(c.challenge_id, c.artifacts_dir)
            missing = unsaved_fields(self.cli.content(c.challenge_id), c.artifacts_dir)
        if missing:
            return Outcome(
                done=True,
                message=f"Shipd did not save matching values for {', '.join(missing)} on draft {c.challenge_id}.",
                options=[f"Compare: shipd problems pull {c.challenge_id} --json"],
            )
        c.verified_hash = c.pushed_hash
        c.save()
        return CONTINUE

    def _start_image_build(self) -> Outcome | None:
        """Start Shipd's image build next to the checks, unless built or building.

        Returns an Outcome only when the run must stop. An early build Shipd
        refuses (exit 1, refunded) is retried before the quality checks. Only
        in auto mode: asked by hand, it would be one more question per run.
        """
        c = self.c
        if not self.gate.auto:
            return None
        if image_status_word(self.cli.image_status(c.challenge_id)) in ("pass", "active"):
            return None
        if self.gate.already_paid("image build"):
            return None  # the quality-check round decides what an unreadable status means
        try:
            outcome = self._paid(
                "image build", IMAGE_BUILD.tokens, lambda: self.cli.image_build(c.challenge_id, confirmed=True)
            )
        except ShipdCliError as exc:
            if exc.exit_code != 1:
                raise
            self.log(f"Shipd will not build the image yet ({exc.output.strip()[:120]}); retrying later.")
            return None
        return outcome if outcome.done else None

    # --- one round ----------------------------------------------------------

    def step(self) -> Outcome:
        c = self.c
        if c.stage == "verifying" and c.challenge_id:
            return self._follow_verification()
        if c.stage == "submitted" and c.challenge_id:
            self.progress("submit")
            return self._after_submit()
        if is_blocked(c.repo) and c.stage != "revising":
            return Outcome(done=True, message=f"{c.repo} is on Shipd's blocklist.")

        missing = c.missing_artifacts()
        if missing:
            return Outcome(done=True, message=f"Content incomplete: {', '.join(missing)}.")

        current = artifacts_hash(c)
        if c.stage == "revising" and c.revisions and c.revisions[-1].get("content") == current:
            return Outcome(done=True, message="The returned draft needs a content revision before re-running checks.",
                           options=[f"Revise: ./run.sh --mode contributor revise {c.id}"])
        if not c.challenge_id or c.pushed_hash != current:
            self.progress("draft")
        # Free local gates, once per content version, before anything is pushed.
        if c.gates.get("content") != current or c.gates.get("infrastructure_error"):
            self.log("Running local gates (free) on the current content…")
            results = self.gates(c)
            # A Ctrl+C on the plain board also kills the gate's containers:
            # their exit codes are not a verdict to cache for this content.
            raise_if_stopped()
            infrastructure_error = any(r.infrastructure_error for r in results)
            c.gates = {
                "content": current,
                "ok": gates_passed(results),
                "infrastructure_error": infrastructure_error,
                "results": {r.name: r.status for r in results},
            }
            c.save()
            if not c.gates["ok"]:
                return Outcome(
                    done=True,
                    message="Local gates failed; nothing was pushed or spent.\n" + format_gates(results),
                    options=["Fix artifacts/ and run again."],
                    retry_repo=not infrastructure_error,
                    transient=infrastructure_error,
                )
            c.reach("gates_passed", "local gates passed")
            c.save()
        elif not c.gates.get("ok"):
            return Outcome(
                done=True,
                message="Local gates failed on this content; nothing was pushed or spent.",
                options=["Fix artifacts/ and run again."],
                retry_repo=True,
            )
        if not c.challenge_id:
            try:
                title = str(json.loads(c.artifact("task.json").read_text(encoding="utf-8")).get("title") or "")
            except (OSError, ValueError):
                title = ""
            if c.create_attempted:
                found = find_draft_by_title(self.cli.problems_list(status="draft"), title)
                if found:
                    self.log(f"Found the draft {found} an interrupted create made; using it.")
                    c.challenge_id = found
                    c.reach("drafted", f"draft {found} recovered")
                    c.save()
                    return CONTINUE  # the next round pushes the content and checks it
            c.create_attempted = True
            c.save()
            payload = self.cli.create(c.artifacts_dir)
            challenge_id = find_challenge_id(payload)
            if not challenge_id:
                return Outcome(done=True, message=f"Draft created but no id in {payload!r}.")
            c.challenge_id = challenge_id
            c.pushed_hash = current
            c.reach("drafted", f"draft {challenge_id} created")
            c.save()
            self.log(f"Created Shipd draft {challenge_id}.")
            return self._check_saved(allow_repush=True)
        if c.pushed_hash != current:
            # Editing any field stales every finished rollout (their tokens are
            # lost) and an edit during a batch stales it all. Results first,
            # edits second.
            parsed = parse_agent_runs(self.cli.runs_list(c.challenge_id))
            if parsed.in_flight:
                self.log(
                    f"Content changed, but {parsed.in_flight} agent run(s) are in flight; "
                    "waiting for them before pushing."
                )
                self._wait()
                return CONTINUE
            if parsed.runs and c.stage != "revising":
                lost = tokens_spent_on_runs(parsed.runs)
                question = (
                    f"Pushing the changed content makes {len(parsed.runs)} finished "
                    f"rollout(s) stale ({lost} tokens of runs stop counting). Push?"
                )
                if self.gate.auto or not self.confirm(question):
                    return Outcome(
                        done=True,
                        message=(
                            f"Content changed after {len(parsed.runs)} rollout(s); not "
                            f"pushed, since it would stale {lost} tokens of runs."
                        ),
                        options=[
                            "Revert artifacts/ to keep the runs, or",
                            f"run without --auto to confirm the push: run {c.id}",
                        ],
                    )
            self.cli.push(c.challenge_id, c.artifacts_dir)
            c.pushed_hash = current
            c.save()
            self.log("Pushed changed content to the Shipd draft.")
            return self._check_saved(allow_repush=True)
        if c.verified_hash != current:
            saved = self._check_saved()
            if saved.done:
                return saved

        self.progress("checks")
        view = self.cli.checks_view(c.challenge_id)
        if can_submit(view) and trial_qa_status(view) == "pass":
            return self._submit()

        status = criterion_status(view, "prechecks")
        if status == "fail":
            return self._failed(view, "prechecks", "Prechecks")
        if status != "pass":
            remote_prechecks = view.get("prechecks") or []
            if status != "active" and not any(
                item.get("status") in {"pending", "running"} for item in remote_prechecks if isinstance(item, dict)
            ):
                self.log("Running prechecks (free).")
                self.cli.run_prechecks(c.challenge_id)
            # The image builds while the checks run: 0.5 tokens, and the local
            # gates have already built this Dockerfile.
            stop = self._start_image_build()
            if stop is not None:
                return stop
            view = self.cli.checks_view(c.challenge_id)
            status = criterion_status(view, "prechecks")
            if status == "fail":
                return self._failed(view, "prechecks", "Prechecks")
            if status != "pass":
                self._wait()
            return CONTINUE

        status = criterion_status(view, "scopeGate")
        if (view.get("scopeGate") or {}).get("inFlight"):
            status = "active"
        if status == "fail":
            return self._failed(view, "scopeGate", "Scope Gate")
        if status not in ("pass", "active"):
            outcome = self._paid(
                "Scope Gate", SCOPE_GATE.tokens, lambda: self.cli.run_scope_gate(c.challenge_id, confirmed=True)
            )
            if outcome.done:
                return outcome
            status = "active"
        if status == "active":
            stop = self._start_image_build()
            if stop is not None:
                return stop
            self._wait()
            return CONTINUE

        quality = criterion_status(view, "dynamicChecks")
        if quality == "fail":
            return self._failed(view, "dynamicChecks", "Quality checks")
        if quality == "active":
            self._wait()
            return CONTINUE
        if quality != "pass":
            image = image_status_word(self.cli.image_status(c.challenge_id))
            if image == "active":
                self._wait()
                return CONTINUE
            if image != "pass":
                outcome = self._paid(
                    "image build", IMAGE_BUILD.tokens, lambda: self.cli.image_build(c.challenge_id, confirmed=True)
                )
                if not outcome.done:
                    self._wait()
                return outcome
            outcome = self._paid(
                "quality checks",
                QUALITY_CHECKS_ESTIMATE,
                lambda: self.cli.run_all_checks(c.challenge_id, confirmed=True),
            )
            if not outcome.done:
                self._wait()
            return outcome

        c.reach("checks_passed", "Shipd prechecks, Scope Gate and quality checks passed")
        c.save()

        return self._rollouts(view)

    def _rollouts(self, view: dict) -> Outcome:
        c = self.c
        self.progress("rollouts")
        parsed = parse_agent_runs(self.cli.runs_list(c.challenge_id), current_version=view.get("version"))
        if parsed.in_flight:
            self.log(f"{parsed.in_flight} agent run(s) still in flight.")
            self._wait()
            return CONTINUE
        if parsed.unreadable:
            self.log(
                f"Shipd returned {parsed.unreadable} finished run(s) with an unreadable model or verdict."
            )
        c.rollouts = [run.to_dict() for run in parsed.runs]
        c.save()
        runs: list[RolloutRun] = parsed.runs
        if runs:
            self.log(format_tally(runs))

        failed = [cid for cid in ROLLOUT_CRITERIA if criterion_status(view, cid) == "fail"]
        if failed:
            labels = [x.label for x in readiness_criteria(view) if x.id in failed]
            return Outcome(
                done=True,
                message="Shipd rollout criteria failed: " + ", ".join(labels) + ".",
                options=[f"Inspect the runs: shipd runs list {c.challenge_id}"],
            )

        decision = plan_next_rollout(runs)
        if (
            decision.outcome == "needs_sequence_check"
            and criterion_status(view, "agentPassSequenceLength") == "pass"
        ):
            # The run list hid a sequence length that Shipd itself has judged.
            decision = RolloutDecision(action="trial_qa", outcome="ok", reason="Shipd: long Orion runs.")
        if decision.action == "run":
            if parsed.unreadable:
                return Outcome(
                    done=True, message="Shipd returned unreadable finished rollouts. Resolve their verdicts before launching more.",
                    options=[f"Inspect: shipd runs list {c.challenge_id} --json"],
                )
            if self.token_saver:
                mix = {rule_for(decision.agent).name: 1}  # type: ignore[arg-type]
            else:
                mix = dict(decision.mix)
            label = " + ".join(f"{n} {agent}" for agent, n in mix.items())
            outcome = self._paid(
                f"{label} run(s)",
                sum(n * rule_for(agent).cost for agent, n in mix.items()),
                lambda: self.cli.runs_start(c.challenge_id, mix, confirmed=True),
                once_per_content=False,
            )
            if not outcome.done:
                self._wait()
            return outcome
        if decision.action == "stop":
            return Outcome(done=True, message=decision.reason, options=decision.options)

        c.reach("rollouts_done", "rollout rules met")
        c.save()

        self.progress("trial_qa")
        trial = trial_qa_status(view)
        if trial == "fail":
            return Outcome(
                done=True,
                message="Trial QA failed.",
                options=[f"Read its findings: shipd checks view {c.challenge_id}"],
            )
        if trial == "active":
            self._wait()
            return CONTINUE
        if trial != "pass":
            blocked = self._review_rollouts(parsed)
            if blocked is not None:
                return blocked
            cost = (view.get("trialQa") or {}).get("tokenCost")
            if type(cost) not in (int, float) or cost < 0:
                cost = trial_qa_cost(runs)
            outcome = self._paid("Trial QA", cost, lambda: self.cli.run_trial_qa(c.challenge_id, confirmed=True))
            if not outcome.done:
                self._wait()
            return outcome

        remaining = [
            x.label for x in readiness_criteria(view) if x.stale or normalize_status(x.status) != "pass"
        ]
        return Outcome(
            done=True,
            message="Shipd does not allow submitting yet: " + (", ".join(remaining) or "see checks view") + ".",
        )

    def _submit(self) -> Outcome:
        c = self.c
        self.progress("submit")
        saved = self._check_saved()
        if saved.done:
            return saved
        if not (self.auto_submit or self.confirm(f"Submit {c.challenge_id} to Olympus? This cannot be undone.")):
            return Outcome(done=True, message="Ready to submit; not submitted (not confirmed).")
        # Save the handoff before dispatch. A timeout can happen after Shipd
        # received the request, and restarting must check the receipt first.
        c.reach("verifying", "submit requested")
        c.save()
        try:
            receipt = self.cli.submit(c.challenge_id, as_quest="olympus", confirm_submit=True)
        except ShipdCliError as exc:
            if exc.exit_code in {1, 2, 3}:
                c.advance("rollouts_done", "Shipd refused the submit request")
                c.save()
            if exc.exit_code != 124:
                raise
            self.log("The submit command timed out. Checking whether Shipd received it…")
            return CONTINUE
        if isinstance(receipt, dict) and receipt.get("outcome") == "submitted":
            return self._submitted()
        self.log("Submit requested. Waiting for Shipd to confirm verification…")
        return CONTINUE

    def _submitted(self, *, accepted: bool = False) -> Outcome:
        c = self.c
        c.reach("accepted" if accepted else "submitted", "Shipd confirmed submission")
        c.save()
        if self.cleanup is not None:
            try:
                self.cleanup(c)
            except OSError as exc:
                self.log(f"Submitted successfully; local cleanup failed: {exc}")
        return Outcome(done=True, ok=True, message=f"Submitted {c.challenge_id}.")

    def _follow_verification(self, view=None) -> Outcome:
        c = self.c
        self.progress("submit")
        deadline = time.monotonic() + self.wait_timeout_min * 60
        reported = None
        while True:
            if view is None:
                view = self.cli.problems_view(c.challenge_id)
            verification, detail = submit_verification(view)
            status = challenge_status(view)
            if status == "accepted":
                return self._submitted(accepted=True)
            submitted_status = view.get("status") in {"submitted", "pending_review", "in_review", "under_review",
                                                        "finalizing_review"}
            if verification in {"failed", "errored", "voided"} or status == "returned":
                message = f"Shipd submission verification {verification or 'failed'}"
                if verification == "failed" or status == "returned":
                    feedback = detail or (extract_feedback(view) if status == "returned" else "")
                    return self._revise_after_failure(status, feedback, message)
                c.advance("rollouts_done", message)
                c.verified_hash = ""
                c.save()
                return Outcome(done=True, message=f"{message}: {detail}" if detail else message + ".",
                               options=[f"Inspect: shipd problems view {c.challenge_id}"])
            if verification == "submitted" or (not verification and submitted_status):
                return self._submitted()
            progress = (view.get("submitVerification") or {}).get("progressStep")
            if progress and progress != reported:
                self.log(f"Shipd verification: {progress}")
                reported = progress
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return Outcome(
                    done=True, pending=True,
                    message=f"Shipd has not confirmed submission of {c.challenge_id} yet.",
                    options=[f"Resume: ./run.sh --mode contributor run {c.id} --auto --auto-submit"],
                )
            raise_if_stopped()
            time.sleep(min(30, remaining))
            view = None

    def _review_rollouts(self, parsed: ParsedRuns) -> Outcome | None:
        """Judge every grade ourselves before Trial QA; stop on a misgraded run."""
        c = self.c
        if self.run_reviewer is None:
            self.log("Skipping the pre-Trial-QA rollout review (no review LLM configured).")
            return None
        key = ",".join(sorted(i for i in parsed.ids if i))
        if c.run_review.get("key") != key:
            self.log(f"Reviewing {len(parsed.runs)} rollout(s) before Trial QA…")
            review = self.run_reviewer(c, parsed)
            c.run_review = {
                "key": key,
                "ok": not review.misgraded,
                "summary": review.summary,
                "issues": [f"[{v.verdict}] run {v.run}: {v.explanation} → {v.fix}" for v in review.misgraded],
            }
            c.save()
        if c.run_review["ok"]:
            return None
        return Outcome(
            done=True,
            message=(
                "Our own review of the rollouts found misgraded runs, which Trial QA "
                "would fail; not paying for Trial QA yet."
            ),
            options=c.run_review["issues"]
            + ["Fix the prompt/tests in artifacts/, then run again (the edit stales the runs)."],
        )

    def _after_submit(self) -> Outcome:
        """Follow a submitted challenge: accepted, still processing, or returned."""
        c = self.c
        view = self.cli.problems_view(c.challenge_id)
        verification, _ = submit_verification(view)
        if verification == "verifying":
            c.advance("verifying", "Shipd is still verifying the submission")
            c.save()
            return self._follow_verification(view)
        status = challenge_status(view)
        if status == "accepted":
            c.reach("accepted", "accepted on Shipd")
            c.save()
            return Outcome(done=True, ok=True, message=f"{c.challenge_id} is accepted.")
        if status not in ("returned", "draft"):
            return Outcome(
                done=True,
                message=f"Submitted; Shipd is still processing it (status: {status}). Run again later.",
            )
        feedback = extract_feedback(view) or extract_feedback(self.cli.checks_view(c.challenge_id))
        return self._revise_after_failure(status, feedback, "The submission came back from review")

    def _revise_after_failure(self, status: str, feedback: str, message: str) -> Outcome:
        c = self.c
        c.revisions.append({"status": status, "feedback": feedback, "content": c.pushed_hash})
        c.advance("revising", message)
        c.save()
        self.log(message + (":\n" + feedback[:1500] if feedback else "."))
        if self.reviser is None or not feedback:
            return Outcome(
                done=True,
                message=f"{message}. Revise the draft, then resume." + (f"\n{feedback}" if feedback else ""),
                options=[f"./run.sh --mode contributor revise {c.id} --feedback-file <file with the reviewer's notes>"],
            )
        result = self.reviser(c, feedback)
        if not result.ok:
            return Outcome(done=True, message=f"Revision did not pass the self-check: {result.message}",
                           transient=result.transient)
        self.log("Revision ready; re-running the Shipd steps on the new content.")
        return CONTINUE

    def run(self, *, max_rounds: int = DEFAULT_MAX_ROUNDS) -> Outcome:
        for _ in range(max_rounds):
            try:
                raise_if_stopped()
                outcome = self.step()
            except StopRequested as exc:
                outcome = Outcome(done=True, message=str(exc))
            except ShipdCliError as exc:
                hint = ["Sign in again: shipd login"] if exc.exit_code == 2 else []
                outcome = Outcome(done=True, message=str(exc), options=hint, transient=exc.transient)
            if outcome.done:
                break
        else:
            outcome = Outcome(done=True, message=f"Stopped after {max_rounds} rounds without finishing.")
        self.c.last_blocker = "" if outcome.ok else outcome.message
        self.c.save()
        return outcome
