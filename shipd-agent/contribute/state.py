# Per-contribution workspace and resumable state (contributions/<id>/state.json).

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from auth import REPO_ROOT
from contribute.run_rules import RolloutRun

CONTRIBUTIONS_DIR = REPO_ROOT / "contributions"

# Set by the first Ctrl+C of a batch: every worker stops at its next model
# call, paid Shipd step or wait, and keeps what it saved so far.
STOP_REQUESTED = threading.Event()


class StopRequested(Exception):
    """The user asked the batch to stop; the interrupted step resumes next run."""


def raise_if_stopped() -> None:
    if STOP_REQUESTED.is_set():
        raise StopRequested("Stopped by request; resume to continue from the last saved step.")

# Workflow stages, in order. A contribution only moves forward, except that a
# failed gate or Shipd check sends it back to "building".
STAGES: tuple[str, ...] = (
    "created",  # repo cloned at the base commit
    "task_approved",  # the user picked a task idea
    "building",  # problem / solution / tests / harness being written
    "gates_passed",  # local gates A4–A7 passed
    "self_reviewed",  # review graph scored every band 3/high
    "probed",  # local difficulty probe passed
    "drafted",  # draft created on Shipd (`shipd problems create`)
    "checks_passed",  # Shipd prechecks, Scope Gate and quality checks passed
    "rollouts_done",  # rollout rules met
    "revising",  # returned after submit (revert / changes requested); being reworked
    "verifying",  # Shipd is verifying a submit request asynchronously
    "submitted",  # `shipd problems submit` done
    "accepted",
    "abandoned",
)

# Files a finished submission needs, kept in artifacts/ with the Shipd CLI's
# content-file names so one `shipd problems create|push -d artifacts/` fills
# every field of the editor (optional: hint.md, hint-justification.md).
ARTIFACT_FILES: tuple[str, ...] = (
    "task.json",
    "description.md",
    "Dockerfile",
    "test.patch",
    "solution.patch",
    "approach.md",
    "environment.md",
)

# The Olympus editor's Category options (read from the page on 2026-11-22). A
# label it does not list leaves Category empty, and the page then refuses to
# run any check ("Fill in required fields first").
CATEGORIES: tuple[str, ...] = ("Feature Request", "Bugfix", "Refactor")
DEFAULT_CATEGORY = "Feature Request"
_CATEGORY_ALIASES = {
    "feature": "Feature Request", "featurerequest": "Feature Request", "enhancement": "Feature Request",
    "bug": "Bugfix", "bugfix": "Bugfix", "fix": "Bugfix",
    "refactor": "Refactor", "refactoring": "Refactor",
}


def normalize_category(raw: object) -> str:
    """The page's label for ``raw`` ("Feature" → "Feature Request"); the default when unknown."""
    key = re.sub(r"[^a-z]", "", str(raw or "").lower())
    return _CATEGORY_ALIASES.get(key, DEFAULT_CATEGORY)


def task_defaults() -> dict[str, str]:
    """task.json fields the editor needs besides what the agents write.

    The Olympus editor has no Difficulty field, so one is sent only when
    CONTRIB_DIFFICULTY names it.
    """
    defaults = {"category": normalize_category(os.getenv("CONTRIB_CATEGORY", "").strip() or DEFAULT_CATEGORY)}
    difficulty = os.getenv("CONTRIB_DIFFICULTY", "").strip()
    if difficulty:
        defaults["difficulty"] = difficulty
    return defaults


def normalize_task(task: dict) -> dict:
    """``task`` with the labels the editor accepts (earlier versions wrote
    category "Feature" and a guessed difficulty "Hard")."""
    fixed = dict(task)
    defaults = task_defaults()
    fixed["category"] = normalize_category(fixed.get("category")) if fixed.get("category") else defaults["category"]
    if "difficulty" in defaults:
        fixed.setdefault("difficulty", defaults["difficulty"])
    else:
        fixed.pop("difficulty", None)
    return fixed


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def contributions_dir() -> Path:
    raw = os.getenv("CONTRIBUTIONS_DIR", "").strip()
    if not raw:
        return CONTRIBUTIONS_DIR
    path = Path(raw)
    return path if path.is_absolute() else REPO_ROOT / path


def make_contribution_id(repo: str, *, when: datetime | None = None) -> str:
    stamp = (when or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", repo.lower()).strip("-")
    return f"{slug}-{stamp}"


@dataclass
class Contribution:
    id: str
    repo: str
    base_commit: str = ""
    default_branch: str = ""
    stage: str = "created"
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    task_title: str = ""
    # Shipd challenge id once the draft exists (`shipd problems create`).
    challenge_id: str = ""
    # artifacts/ hash at the last create/push, so changed content is re-pushed.
    pushed_hash: str = ""
    verified_hash: str = ""
    last_blocker: str = ""
    # {"at", "stage", "message"} entries, oldest first.
    history: list[dict] = field(default_factory=list)
    # {"at", "step", "tokens"} — Shipd tokens actually spent.
    spends: list[dict] = field(default_factory=list)
    rollouts: list[dict] = field(default_factory=list)
    # Last local gate run: {"content": artifacts hash, "ok": bool,
    # "results": {gate name: status}}.
    gates: dict = field(default_factory=dict)
    # Last pre-Trial-QA review of the rollouts: {"key": run ids, "ok", "issues"}.
    run_review: dict = field(default_factory=dict)
    # Reviewer/revert feedback for each time the submission came back.
    revisions: list[dict] = field(default_factory=list)
    # Artifact hash at a repo-specific failure. An explicit create can retry it.
    batch_failure: str = ""
    # Set before `problems create`: when its answer is lost, a resume looks for
    # the draft it may have made instead of creating a second one.
    create_attempted: bool = False
    # Batches in a row that gave up on this after their resumes all failed.
    failed_batches: int = 0

    @property
    def root(self) -> Path:
        return contributions_dir() / self.id

    @property
    def repo_dir(self) -> Path:
        return self.root / "repo"

    @property
    def artifacts_dir(self) -> Path:
        return self.root / "artifacts"

    @property
    def state_path(self) -> Path:
        return self.root / "state.json"

    def artifact(self, name: str) -> Path:
        return self.artifacts_dir / name

    def missing_artifacts(self) -> list[str]:
        return [
            name
            for name in ARTIFACT_FILES
            if not self.artifact(name).is_file() or self.artifact(name).stat().st_size == 0
        ]

    def rollout_runs(self) -> list[RolloutRun]:
        return [RolloutRun.from_dict(raw) for raw in self.rollouts]

    def tokens_spent(self) -> float:
        # float: the image build costs 0.5 tokens.
        return sum(float(s.get("tokens", 0)) for s in self.spends)

    def advance(self, stage: str, message: str = "") -> None:
        if stage not in STAGES:
            raise ValueError(f"Unknown stage {stage!r}")
        self.stage = stage
        self.history.append({"at": _now(), "stage": stage, "message": message})

    def reach(self, stage: str, message: str = "") -> None:
        """Advance to ``stage`` unless the contribution is already past it."""
        if STAGES.index(stage) > STAGES.index(self.stage):
            self.advance(stage, message)

    def record_spend(self, step: str, tokens: float, *, content: str = "") -> None:
        # content: artifacts hash the step was paid for (see pipeline.SpendGate).
        self.spends.append(
            {"at": _now(), "step": step, "tokens": tokens, "content": content}
        )

    def record_rollout(self, run: RolloutRun) -> None:
        self.rollouts.append(run.to_dict())

    def save(self) -> Path:
        self.updated_at = _now()
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)
        return self.state_path


def repair_task_file(c: Contribution) -> bool:
    """Give artifacts/task.json the labels the editor accepts; True when it changed."""
    path = c.artifact("task.json")
    try:
        task = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(task, dict):
        return False
    fixed = normalize_task(task)
    if fixed == task:
        return False
    path.write_text(json.dumps(fixed, indent=2) + "\n", encoding="utf-8")
    return True


def load_contribution(contribution_id: str) -> Contribution:
    path = contributions_dir() / contribution_id / "state.json"
    if not path.is_file():
        raise FileNotFoundError(f"No contribution {contribution_id!r} (looked for {path}).")
    raw = json.loads(path.read_text(encoding="utf-8"))
    known = Contribution.__dataclass_fields__
    return Contribution(**{k: v for k, v in raw.items() if k in known})


def list_contributions() -> list[Contribution]:
    root = contributions_dir()
    if not root.is_dir():
        return []
    found = []
    for state in sorted(root.glob("*/state.json")):
        try:
            found.append(load_contribution(state.parent.name))
        except (OSError, ValueError, TypeError):
            continue
    return found
