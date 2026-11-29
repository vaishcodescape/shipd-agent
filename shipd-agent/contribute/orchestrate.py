"""Drive one submission from its description to an approved, verified bundle.

author() runs each missing stage, captures and verifies the patches, and
sends every failed finding back to the stage that owns it. Each step is
saved in the workspace, so a later call picks up where the last one stopped.

Outcomes:
- approved: verified locally and approved by a fresh review; ready to export.
- needs_changes: the round limit was reached with findings left.
- rethink: the idea itself is the problem (too easy, or upstream overlap); a
  repair round cannot fix it, so a person should choose a different idea.
- blocked: Docker or another tool failed; fix the machine and call again.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

from contribute import authoring, feedback, models
from contribute.outputs import Assessment
from contribute.scout import search_overlap
from contribute.state import Contribution, read_file, read_json, write_file, write_json

HISTORY_FILE = "authoring-history.json"
BRIEF_FILE = "brief.md"
REPAIR_ORDER = ("plan", "environment", "tests", "solution")
RETRY_DELAY_SECONDS = 20
MAX_SEARCHES = 5


def search_terms(c: Contribution, brief: str = "") -> list[str]:
    """The chosen idea's upstream search phrasings, then the task title."""
    try:
        title = str(read_json(c.artifact("task.json")).get("title", "")).strip()
    except (FileNotFoundError, ValueError):
        title = ""
    terms = []
    try:
        ideas = read_json(c.root / models.IDEAS_FILE).get("ideas", [])
    except (FileNotFoundError, ValueError):
        ideas = []
    for idea in ideas:
        name = str(idea.get("title", "")).strip().lower()
        if name and (name == title.lower() or name in brief.lower()):
            terms += [str(term) for term in idea.get("search_terms", [])]
    if title and title != authoring.PLACEHOLDER_TITLE:
        terms.append(title)
    unique = list(dict.fromkeys(" ".join(term.split())[:300] for term in terms if term.strip()))
    return unique[:MAX_SEARCHES]


def upstream_evidence(c: Contribution, brief: str = "", *, search=None) -> str:
    """GitHub issue and PR matches in every state, for a reviewer without network access."""
    search = search or search_overlap
    terms = search_terms(c, brief)
    if not terms:
        return ""
    lines = []
    for term in terms:
        try:
            hits = search(c.repo, term)
        except Exception as exc:  # gh missing, signed out, rate-limited, or a private repo
            lines.append(f'- "{term}": search failed ({str(exc)[:200]})')
            continue
        found = "; ".join(
            f"#{hit.get('number')} [{hit.get('state')}] {hit.get('title')} {hit.get('url')}" for hit in hits[:8]
        )
        lines.append(f'- "{term}": {found or "no matching issues or pull requests"}')
    return ("Upstream search of this repository's GitHub issues and pull requests in every state "
            "(Discussions and forks were not searched):\n" + "\n".join(lines))


class Author:
    def __init__(self, root: Path, workspace_id: str, *, providers: dict[str, tuple[str, str | None]],
                 brief: str = "", max_rounds: int = 3, stage_timeout: int = 1800, use_sandbox: bool = True,
                 log: Callable[[str], None] | None = None, cancel: threading.Event | None = None) -> None:
        self.root = root
        self.workspace_id = workspace_id
        self.providers = providers
        self.max_rounds = max_rounds
        self.stage_timeout = stage_timeout
        self.use_sandbox = use_sandbox
        self.log = log or (lambda _message: None)
        self.cancel = cancel
        c = self.load()
        self.history_path = c.root / HISTORY_FILE
        brief_path = c.root / BRIEF_FILE
        if brief.strip():
            write_file(brief_path, (brief.strip() + "\n").encode())
        try:
            self.brief = read_file(brief_path, limit=64_000).decode().strip()
        except FileNotFoundError:
            self.brief = ""
        try:
            self.history = read_json(self.history_path).get("steps", [])
        except FileNotFoundError:
            self.history = []

    def load(self):
        return authoring.load(self.root, self.workspace_id)

    def record(self, **step) -> None:
        self.history.append({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **step})
        write_json(self.history_path, {"steps": self.history[-200:]})

    def stopped(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    # --- steps -----------------------------------------------------------

    def stage(self, name: str, *, reason: str, extra: str = "") -> dict:
        provider, model = self.providers[name]
        brief = "\n\n".join(part for part in (self.brief, extra) if part)
        last: Exception | None = None
        for attempt in range(2):
            if self.stopped():
                raise InterruptedError("Authoring was cancelled.")
            self.log(f"{name}: running with {provider} ({reason}).")
            try:
                result = models.run_stage(
                    self.load(), provider, name, model, brief=brief, timeout_seconds=self.stage_timeout,
                    use_sandbox=self.use_sandbox, log=self.log, cancel=self.cancel,
                )
            except InterruptedError:
                raise
            except ValueError as exc:
                last = exc
                self.record(step=name, provider=provider, reason=reason, ok=False, error=str(exc)[:1500])
                # Busy workspaces and missing prerequisites will not fix themselves.
                if "busy" in str(exc) or "before the" in str(exc) or "Install and sign in" in str(exc):
                    raise
                if attempt == 0:
                    self.log(f"{name}: {str(exc)[:300]} Retrying once in {RETRY_DELAY_SECONDS}s.")
                    time.sleep(RETRY_DELAY_SECONDS)
                continue
            extra = {"built_in_sandbox": result["built_in_sandbox"]} if "built_in_sandbox" in result else {}
            self.record(step=name, provider=provider, reason=reason, ok=True, logs=result["logs"],
                        sandbox=result.get("sandbox"), **extra)
            return result
        raise ValueError(f"The {name} stage failed twice. Last error: {last}")

    def verify(self) -> dict:
        self.log("Capturing patches.")
        authoring.capture(self.load())
        self.log("Verifying: static gates, then the offline Docker matrix with repeats.")
        receipt = authoring.verify(self.load(), log=self.log)
        failing = feedback.verification_findings(receipt)
        self.record(step="verify", ok=receipt["passed"], digest=receipt["digest"],
                    failing={stage: len(items) for stage, items in failing.items()})
        return receipt

    def review(self) -> dict:
        self.log("Searching upstream issues and pull requests for the reviewer.")
        evidence = upstream_evidence(self.load(), self.brief)
        result = self.stage("review", reason="fresh review of the verified digest", extra=evidence)
        provider, _ = self.providers["review"]
        assessment = Assessment.model_validate(result["assessment"])
        receipt = authoring.record_review(self.load(), result["digest"], assessment.receipt(provider))
        self.record(step="review-verdict", ok=receipt["verdict"] == "approve", verdict=receipt["verdict"],
                    scores={band: receipt[band]["score"] for band in ("problem", "tests", "solution", "difficulty")},
                    upstream_overlap=receipt["upstream_overlap"])
        return receipt

    # --- flow ------------------------------------------------------------

    def missing_stages(self) -> list[tuple[str, str]]:
        c = self.load()
        files, _ = authoring.content_files(c)
        todo = []
        if "description.md" not in files:
            if not self.brief:
                raise ValueError("Give the chosen idea in brief, or write description.md with the plan stage.")
            todo.append(("plan", "no description.md yet"))
        if "Dockerfile" not in files or "environment.md" not in files:
            todo.append(("environment", "no Dockerfile or environment.md yet"))
        if not (c.root / "tests" / "test.sh").is_file():
            todo.append(("tests", "no test.sh in the tests checkout yet"))
        if "approach.md" not in files or not authoring.checkout_diff(c, "solution"):
            todo.append(("solution", "no solution yet"))
        return todo

    def result(self, status: str, rounds: int, detail: str = "") -> dict:
        self.record(step="outcome", ok=status == "approved", status=status, detail=detail[:1500])
        return {
            "status": status, "rounds": rounds, "detail": detail,
            "steps": self.history[-30:], "submission": authoring.status(self.load()),
        }

    def run(self) -> dict:
        for name, reason in self.missing_stages():
            self.stage(name, reason=reason)
        rounds = 0
        while True:
            if self.stopped():
                raise InterruptedError("Authoring was cancelled.")
            receipt = self.verify()
            infrastructure = feedback.infrastructure_failure(receipt)
            if infrastructure:
                return self.result("blocked", rounds, f"Local verification could not run: {infrastructure}")
            if receipt["passed"]:
                review = self.review()
                if review["verdict"] == "approve":
                    return self.result("approved", rounds, "Verified and approved. Export or publish this digest.")
                if review["difficulty"]["score"] == 1:
                    return self.result("rethink", rounds, "The review rates the task too easy for Shipd's "
                                       "rollout bar: " + review["difficulty"]["evidence"])
                if review["upstream_overlap"] != "clear":
                    return self.result("rethink", rounds, "Upstream overlap is " + review["upstream_overlap"] +
                                       ": " + review["upstream_evidence"])
                stages = feedback.review_findings(review)
            else:
                stages = feedback.verification_findings(receipt)
                stages.pop("infrastructure", None)
            todo = [name for name in REPAIR_ORDER if name in stages]
            if not todo:
                return self.result("needs_changes", rounds, "Findings remain that no stage owns. "
                                   "Inspect submission_status.")
            if rounds >= self.max_rounds:
                return self.result("needs_changes", rounds, "Round limit reached. Still failing: " + ", ".join(todo))
            rounds += 1
            for name in todo:
                self.stage(name, reason=f"repair round {rounds}")


def author(root: Path, workspace_id: str, **options) -> dict:
    return Author(root, workspace_id, **options).run()
