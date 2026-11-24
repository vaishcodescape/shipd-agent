# Create a submission's content with LLM agents, then self-check it:
#
#   ideas → pick → environment (Dockerfile) → description → solution → tests
#   → package patches → local gates + Trial-QA-style critic → fix rounds
#
# Each phase saves its result in contributions/<id>/notes.json, so a stopped
# run resumes at the phase it was in instead of paying for earlier LLM work.

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from contribute.agents import (
    CRITIC_SYSTEM,
    DIFFICULTY_CALIBRATION,
    DESCRIPTION_SYSTEM,
    ENVIRONMENT_SYSTEM,
    IDEATION_SYSTEM,
    LLM,
    REPAIR_SYSTEM,
    SOLUTION_SYSTEM,
    TESTS_SYSTEM,
    Critique,
    IdeaList,
    TaskDescription,
    TaskIdea,
    REVISION_SYSTEM,
    SUBMISSION_DOCS_SYSTEM,
    SubmissionDocs,
    step_budget,
)
from contribute.cleanup import ensure_clone
from contribute.discover import fetch_opportunities
from contribute.gates import (
    GateResult, description_gate, docker_infrastructure_error, dockerfile_gate, format_gates, gates_passed,
    make_test_sh_executable, run_local_gates, run_static_gates, tidy_prose,
)
from contribute.scout import ALLOWED_LANGUAGES
from contribute.state import Contribution, normalize_task
from contribute.workspace import Workspace, github_search, is_test_path, search_failed

PATCH_EXCERPT_CHARS = 40_000
DEFAULT_CRITIC_ROUNDS = 2
# Rewrites of a prompt that fails the description gate before the repo is dropped.
PROMPT_REPAIRS = 2
# Auto mode never builds an idea below this checked difficulty (1–5): a task
# Nova solves on its first run wastes every token spent before it.
DEFAULT_MIN_DIFFICULTY = 4
SEED_COUNT = 8
# Wall-clock budget for writing one submission (idea → patches → self-check),
# split across the agent phases. CONTRIB_CREATE_MINUTES overrides it.
DEFAULT_CREATE_MINUTES = 30
PHASE_TIME_SHARES = {
    "ideation": 0.12,
    "environment": 0.15,
    "solution": 0.30,
    "tests": 0.20,
    "fix": 0.12,
}
# An agent always gets this long, even once the budget is spent.
MIN_PHASE_SECONDS = 120
# Kept back from fix rounds for the gate run that judges the last fix.
FINAL_GATE_RESERVE_SEC = 240
MAX_FIX_SECONDS = 600
# The budget is a target, not a cliff: giving up on a submission whose
# solution and tests exist costs far more than finishing it late. Fix rounds
# may run this far past it (CONTRIB_OVERTIME_MINUTES).
DEFAULT_OVERTIME_MINUTES = 20
# Docker work is never cut short by the budget either: an image build and the
# gate's test runs always get at least this long.
MIN_BUILD_SECONDS = 900
MIN_GATE_SECONDS = 900
DOCKER_GATE = "tests in Docker"  # GateResult name of gates.mechanical_gate
# Runs of an agent that ended without the file its phase exists to produce.
PHASE_ATTEMPTS = 2
# What a fix round may change; a round that leaves the checks failing where
# they passed before is undone from a copy of these.
SNAPSHOT_ARTIFACTS = ("description.md", "Dockerfile", "task.json", "test.patch", "solution.patch")
SNAPSHOT_NOTES = ("idea", "test_files", "solution_files")


def create_minutes() -> float:
    raw = os.getenv("CONTRIB_CREATE_MINUTES", "").strip()
    return float(raw) if raw else DEFAULT_CREATE_MINUTES


def overtime_seconds() -> float:
    raw = os.getenv("CONTRIB_OVERTIME_MINUTES", "").strip()
    return (float(raw) if raw else DEFAULT_OVERTIME_MINUTES) * 60


def min_difficulty() -> int:
    raw = os.getenv("CONTRIB_MIN_DIFFICULTY", "").strip()
    return int(raw) if raw else DEFAULT_MIN_DIFFICULTY


def assess_idea(repo_dir: Path, idea: dict) -> dict:
    """Check an idea's difficulty claims against the clone; adjust its rating.

    Claimed paths must exist, span at least two areas of the codebase, and the
    solution must touch enough files — otherwise the idea is rated down.
    """
    claimed = [str(p).strip().strip("/") for p in idea.get("subsystems", []) if str(p).strip()]
    existing = [p for p in claimed if p and (repo_dir / p).exists()]
    areas = {p.split("/")[0] for p in existing}
    if len(areas) <= 1:
        # Single-root layouts (src/, pkg/, lib/): areas are second-level dirs.
        areas = {"/".join(p.split("/")[:2]) for p in existing}
    rating = int(idea.get("difficulty", 3))
    notes = []
    missing = len(claimed) - len(existing)
    if missing:
        notes.append(f"{missing} of {len(claimed)} claimed path(s) don't exist")
        if missing * 2 > len(claimed):
            rating -= 1
    if len(areas) < 2:
        notes.append("touches only one area of the codebase")
        rating -= 1
    if int(idea.get("files_touched", 0)) < 5:
        notes.append(f"estimated {idea.get('files_touched', 0)} files touched (< 5)")
        rating -= 1
    return {
        **idea,
        "verified_paths": existing,
        "areas": sorted(areas),
        "effective_difficulty": max(1, min(5, rating)),
        "difficulty_notes": notes,
    }


def rank_ideas(ideas: list[dict]) -> list[dict]:
    """Hardest (checked) first; fewer existing PRs/issues breaks ties."""
    return sorted(ideas, key=lambda i: (-i["effective_difficulty"], i["duplicate_hits"]))


def auto_pick(ideas: list[dict]) -> int | None:
    """The top-ranked idea that reaches the difficulty bar and whose duplicate
    searches all ran (a failed search proves nothing about existing PRs)."""
    for i, idea in enumerate(ideas):
        if idea["effective_difficulty"] >= min_difficulty() and not idea.get("duplicate_check_failed"):
            return i
    return None


def format_seeds(opportunities: list) -> str:
    if not opportunities:
        return "(no open feature requests without PRs were found; find your own)"
    lines = []
    for o in opportunities[:SEED_COUNT]:
        body = " ".join(o.body.split())[:400]
        lines.append(f"- #{o.number} {o.title} ({o.url}; {o.reactions} reactions, {o.comments} comments)\n  {body}")
    return "\n".join(lines)


@dataclass
class CreateResult:
    ok: bool
    message: str
    retry_repo: bool = False
    # Docker or network trouble, not the content: resume it.
    transient: bool = False
    # Stopped before anything was built (no idea worth building).
    early: bool = False


def _count_hits(search_output: str) -> int:
    return sum(1 for line in search_output.splitlines() if line.startswith(("pr #", "issue #")))


def _excerpt(text: str, limit: int = PATCH_EXCERPT_CHARS) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n… [{len(text) - limit:,} chars omitted] …\n{text[-half:]}"


def build_exit_code(message: str) -> int | None:
    """The exit code on the first line of a build_image result, if it has one."""
    first = message.splitlines()[0].strip() if message else ""
    match = re.fullmatch(r"docker build exit (\d+)", first)
    return int(match.group(1)) if match else None


def solution_loc(patch: str) -> int:
    """Added non-blank lines in a patch (a rough estimatedLOC)."""
    return sum(
        1
        for line in patch.splitlines()
        if line.startswith("+") and not line.startswith("+++") and line[1:].strip()
    )


class Creator:
    def __init__(
        self,
        c: Contribution,
        *,
        llm: LLM,
        workspace: Workspace | None = None,
        pick: Callable[[list[dict]], int | None],
        gates: Callable[..., list[GateResult]] = run_local_gates,
        critic_rounds: int = DEFAULT_CRITIC_ROUNDS,
        log: Callable[[str], None] = print,
        progress: Callable[[str], None] = lambda step: None,
        rescout_on_reject: bool = False,
    ) -> None:
        self.c = c
        self.llm = llm
        # Auto mode: rejected ideas are set aside so a resume scouts again. By
        # hand they stay, to pick from next time without paying for ideation.
        self.rescout_on_reject = rescout_on_reject
        self.ws = workspace or Workspace(c, log=log)
        self.pick = pick
        self.gates = gates
        self.critic_rounds = critic_rounds
        self.log = log
        # Reports the step being worked on (contribute/tui.py STEPS).
        self.progress = progress
        self.notes_path = c.root / "notes.json"
        self.notes: dict = (
            json.loads(self.notes_path.read_text(encoding="utf-8")) if self.notes_path.is_file() else {}
        )
        # time.monotonic() when this run's time budget ends (set by run/revise).
        self.deadline: float | None = None
        # The prompt is written while the environment agent works.
        self._files_lock = threading.RLock()
        # The Docker gate's passing result and the content it ran on: a round
        # that changed only the prompt reuses it instead of 12 emulated runs.
        self._docker_pass: tuple[str, GateResult] | None = None

    # --- time budget ------------------------------------------------------------

    def _start_clock(self) -> None:
        if self.deadline is None:
            self.deadline = time.monotonic() + create_minutes() * 60
            self.ws.deadline = self.deadline

    def time_left(self) -> float:
        return float("inf") if self.deadline is None else self.deadline - time.monotonic()

    def phase_seconds(self, phase: str) -> float:
        """An agent's time: its full share of the budget, whatever earlier
        phases (or a slow image build) used up, and Docker stays usable for
        that long."""
        seconds = max(MIN_PHASE_SECONDS, PHASE_TIME_SHARES[phase] * create_minutes() * 60)
        self._keep_docker(seconds)
        return seconds

    def _keep_docker(self, seconds: float) -> float:
        """Let Docker commands run for ``seconds`` more, even past the budget;
        returns the deadline they get."""
        until = time.monotonic() + seconds
        if self.deadline is not None:
            until = max(until, self.deadline)
            self.ws.deadline = until
        return until

    def overtime_left(self) -> float:
        return self.time_left() + overtime_seconds()

    # --- persistence ----------------------------------------------------------

    def save_notes(self) -> None:
        with self._files_lock:
            pending = self.notes_path.with_suffix(".json.tmp")
            pending.write_text(json.dumps(self.notes, indent=2) + "\n", encoding="utf-8")
            pending.replace(self.notes_path)

    def note(self, **fields) -> None:
        """Set notes and save them, safe next to the other thread's notes."""
        with self._files_lock:
            self.notes.update(fields)
            self.save_notes()

    def task(self) -> dict:
        return json.loads(self.c.artifact("task.json").read_text(encoding="utf-8"))

    def write_task(self, task: dict) -> None:
        # Replaced in one step: another thread may be reading it.
        path = self.c.artifact("task.json")
        pending = path.with_suffix(".json.tmp")
        pending.write_text(json.dumps(task, indent=2) + "\n", encoding="utf-8")
        pending.replace(path)

    def update_task(self, **fields) -> None:
        with self._files_lock:
            task = self.task()
            task.update(fields)
            self.write_task(task)

    @property
    def language(self) -> str:
        return str(self.task().get("language") or "")

    @property
    def idea(self) -> TaskIdea:
        return TaskIdea(**{k: v for k, v in self.notes["idea"].items() if k in TaskIdea.model_fields})

    def description(self) -> str:
        return self.c.artifact("description.md").read_text(encoding="utf-8")

    # --- phases ----------------------------------------------------------------

    def ideate(self) -> list[dict]:
        try:
            seeds = fetch_opportunities(self.c.repo)
        except RuntimeError as exc:
            self.log(f"Could not load feature requests ({exc}); scouting without seeds.")
            seeds = []
        notes = self.llm.agent(
            "ideas",
            self.ws.read_tools() + self.ws.github_tools(),
            IDEATION_SYSTEM,
            f"Repository {self.c.repo} at commit {self.c.base_commit} "
            f"(primary language {self.language}). It is checked out at the working "
            "directory root.\n\nSeed feature requests (open, no PR references them, "
            f"not declined):\n{format_seeds(seeds)}",
            max_steps=step_budget("ideation"),
            max_seconds=self.phase_seconds("ideation"),
        )
        ideas = self.llm.structured(
            IdeaList,
            "Turn scouting notes into exactly 3 Olympus task ideas, hardest first. Keep only "
            "ideas the notes found no PR (any state) or declined issue for. Rate difficulty "
            "honestly against the calibration:\n" + DIFFICULTY_CALIBRATION,
            notes,
        ).ideas
        issue_re = re.compile(rf"^https://github\.com/{re.escape(self.c.repo)}/issues/\d+$", re.I)
        # The searches share GitHub's rate limit (workspace.throttle_search),
        # not a queue: run them side by side.
        terms = list(dict.fromkeys(term for idea in ideas for term in idea.search_terms[:3]))
        with ThreadPoolExecutor(max_workers=4) as pool:
            found = dict(zip(terms, pool.map(lambda term: github_search(self.c.repo, term), terms)))
        ranked = []
        for idea in ideas:
            searches = {term: found[term] for term in idea.search_terms[:3]}
            hits = sum(_count_hits(out) for out in searches.values())
            data = idea.model_dump()
            if not issue_re.match(data.get("issue_url", "").strip()):
                data["issue_url"] = ""
            ranked.append(assess_idea(self.ws.repo, {
                **data, "duplicate_hits": hits, "searches": searches,
                "duplicate_check_failed": any(search_failed(out) for out in searches.values()),
            }))
        return rank_ideas(ranked)

    def environment(self, build_error: str = "") -> str:
        base = ALLOWED_LANGUAGES.get(self.language, "")
        system = ENVIRONMENT_SYSTEM.replace("{language}", base or "<language>")
        if "idea" in self.notes:
            idea = self.idea
            task = f"Task: {idea.ask}\nSubsystems: {', '.join(idea.subsystems)}"
        else:
            task = f"Task prompt:\n{self.description()}"
        task += f"\nBase image: olympus-base-{base}."
        if build_error:
            task += f"\nThe Dockerfile failed to build. Fix the cause shown below:\n{build_error[-3000:]}"
        notes = self.llm.agent(
            "environment",
            self.ws.read_tools() + self.ws.container_tools(with_build=True),
            system,
            task,
            max_steps=step_budget("environment"),
            max_seconds=self.phase_seconds("environment"),
        )
        return notes

    def write_description(self, feedback: str = "") -> list[str]:
        """Write description.md; returns the behaviours it narrowed the task to, if it cut any."""
        idea = self.idea
        user = (
            f"Repository: {self.c.repo}\nIdea title: {idea.title}\nAsk: {idea.ask}\n"
            "Behaviours the tests will check:\n- " + "\n- ".join(idea.behaviours)
        )
        if feedback:
            user += (
                f"\n\nCurrent prompt:\n{self.description()}\n\nFix these review findings:\n{feedback}\n"
                "Keep the verified public behavior unless a finding explicitly asks you to change the scope."
            )
        result: TaskDescription = self.llm.structured(TaskDescription, DESCRIPTION_SYSTEM, user)
        self.c.artifact("description.md").write_text(tidy_prose(result.description).strip() + "\n", encoding="utf-8")
        self.update_task(title=result.title.strip())
        kept = [b.strip() for b in result.behaviours if b.strip()]
        if not kept or len(kept) >= len(idea.behaviours):
            return []
        # The tests cover only what the prompt states.
        self.log(f"Narrowed the task to {len(kept)} of {len(idea.behaviours)} behaviours to fit the ask limit.")
        with self._files_lock:
            self.notes["idea"]["behaviours"] = kept
            self.save_notes()
        return kept

    def implement(self, reminder: str = "") -> str:
        self.ws.write_policy = lambda path: (
            f"Refused: {path} is a test path; tests are written in a later step." if is_test_path(path) else None
        )
        try:
            return self.llm.agent(
                "solution",
                self.ws.read_tools() + self.ws.write_tools() + self.ws.container_tools(),
                SOLUTION_SYSTEM,
                f"Task prompt:\n{self.description()}\n\nSubsystems: {', '.join(self.idea.subsystems)}\n\n"
                f"Environment notes:\n{self.notes.get('environment', '')}" + reminder,
                max_steps=step_budget("solution"),
                max_seconds=self.phase_seconds("solution"),
            )
        finally:
            self.ws.write_policy = None

    def write_tests(self, solution_files: list[str], reminder: str = "") -> str:
        off_limits = set(solution_files)
        self.ws.write_policy = lambda path: (
            f"Refused: {path} is part of the solution." if path in off_limits
            else None if is_test_path(path)
            else f"Refused: {path} is not a test path (tests, fixtures and test.sh only)."
        )
        try:
            return self.llm.agent(
                "tests",
                self.ws.read_tools() + self.ws.write_tools() + self.ws.container_tools(),
                TESTS_SYSTEM,
                f"Task prompt:\n{self.description()}\n\nBehaviours to cover:\n- "
                + "\n- ".join(self.idea.behaviours)
                + f"\n\nEnvironment notes:\n{self.notes.get('environment', '')}\n\n"
                f"Solution files (off limits): {', '.join(solution_files)}\n"
                f"Observable behaviour notes from the implementer:\n{self.notes.get('solution', '')}" + reminder,
                max_steps=step_budget("tests"),
                max_seconds=self.phase_seconds("tests"),
            )
        finally:
            self.ws.write_policy = None

    def package(self) -> None:
        """Split the tree's changes into the two patches, then reset the clone."""
        changed = self.ws.changed_files()
        if "test.sh" in changed:
            test_sh = self.ws.repo / "test.sh"
            if test_sh.is_file() and not test_sh.is_symlink():
                test_sh.chmod(test_sh.stat().st_mode | 0o111)
        known_tests = set(self.notes.get("test_files", []))
        test_files = [f for f in changed if f in known_tests or is_test_path(f)]
        solution_files = [f for f in changed if f not in test_files]
        test_patch = make_test_sh_executable(self.ws.diff(test_files))
        solution_patch = self.ws.diff(solution_files)
        self.c.artifact("test.patch").write_text(test_patch, encoding="utf-8")
        self.c.artifact("solution.patch").write_text(solution_patch, encoding="utf-8")
        self.update_task(testOutputMode="junit_xml", estimatedLOC=solution_loc(solution_patch))
        self.notes.update(test_files=test_files, solution_files=solution_files, packaged=True)
        self.save_notes()
        self.ws.reset_clean()

    def write_submission_docs(self) -> None:
        """approach.md and environment.md, the editor's two reviewer fields."""
        dockerfile = self.c.artifact("Dockerfile")
        docs: SubmissionDocs = self.llm.structured(
            SubmissionDocs,
            SUBMISSION_DOCS_SYSTEM,
            f"Task prompt:\n{self.description()}\n\n"
            f"Implementer's notes:\n{self.notes.get('solution', '')}\n\n"
            f"Environment notes:\n{self.notes.get('environment', '')}\n\n"
            f"Dockerfile:\n{dockerfile.read_text(encoding='utf-8') if dockerfile.is_file() else ''}\n\n"
            f"solution.patch:\n{_excerpt(self.c.artifact('solution.patch').read_text(encoding='utf-8'), 20_000)}",
        )
        self.c.artifact("approach.md").write_text(docs.approach.strip() + "\n", encoding="utf-8")
        self.c.artifact("environment.md").write_text(docs.environment.strip() + "\n", encoding="utf-8")

    def critique(self, gate_results: list[GateResult], previous: list[str] | None = None) -> Critique:
        user = (
            f"Task prompt:\n{self.description()}\n\n"
            f"Local gate results:\n{format_gates(gate_results)}\n\n"
            f"test.patch:\n{_excerpt(self.c.artifact('test.patch').read_text(encoding='utf-8'))}\n\n"
            f"solution.patch:\n{_excerpt(self.c.artifact('solution.patch').read_text(encoding='utf-8'))}"
        )
        if previous:
            # Without this every round reads the patches afresh and finds a new
            # list of things to harden, so the fix rounds never converge.
            user += (
                "\n\nYou raised these last round and a repair was made since:\n- " + "\n- ".join(previous)
                + "\nCheck each against the patches as they are now and report it again only if it still "
                "holds. Mark a new issue blocking only when you can name a concrete solution the tests "
                "would grade wrongly; further hardening of tests that already grade correctly is not blocking."
            )
        return self.llm.structured(Critique, CRITIC_SYSTEM, user)

    def fix_seconds(self, rounds_left: int) -> float:
        """A fix round's share: at least the "fix" phase share, or an even split
        of what is left, overtime included (minus a final gate run)."""
        spread = (self.overtime_left() - FINAL_GATE_RESERVE_SEC) / max(1, rounds_left)
        return max(self.phase_seconds("fix"), min(spread, MAX_FIX_SECONDS))

    def _snapshot(self) -> dict:
        """The content as it is now, to put back if a fix round makes it worse."""
        with self._files_lock:
            return {
                "artifacts": {
                    name: self.c.artifact(name).read_bytes()
                    for name in SNAPSHOT_ARTIFACTS if self.c.artifact(name).is_file()
                },
                "notes": {key: copy.deepcopy(self.notes[key]) for key in SNAPSHOT_NOTES if key in self.notes},
            }

    def _restore(self, snapshot: dict) -> None:
        with self._files_lock:
            for name in SNAPSHOT_ARTIFACTS:
                path = self.c.artifact(name)
                if name in snapshot["artifacts"]:
                    path.write_bytes(snapshot["artifacts"][name])
                else:
                    path.unlink(missing_ok=True)
            self.notes.update(copy.deepcopy(snapshot["notes"]))
            self.save_notes()
        self.ws.reset_clean()

    def fix(self, issues: list[str], *, rounds_left: int = 1) -> None:
        before = self._snapshot()
        # The patches hold all the work; leftovers from a crashed round would
        # make them fail to apply.
        self.ws.reset_clean()
        self.ws.apply_patch(self.c.artifact("test.patch"))
        self.ws.apply_patch(self.c.artifact("solution.patch"))
        self.llm.agent(
            "fix",
            self.ws.read_tools() + self.ws.write_tools() + self.ws.container_tools(with_build=True),
            REPAIR_SYSTEM,
            f"Task prompt:\n{self.description()}\n\nFix these findings, in this order:\n- "
            + "\n- ".join(issues)
            + "\n\nA failing ./test.sh comes first: get base and new passing with the solution before "
            "anything else. Then take one finding at a time and rerun the tests it touches before the "
            "next, so the suite is never left half edited: a repair that ends with a failing suite is "
            "thrown away whole. Run ./test.sh base and new in the container when done; both must pass.",
            max_steps=step_budget("fix"),
            max_seconds=self.fix_seconds(rounds_left),
        )
        self.package()
        # An agent stopped mid-rewrite can leave no runner or no solution at all.
        lost = [
            what for what, missing in (
                ("test.sh", "test.sh" not in self.notes.get("test_files", [])),
                ("the solution", not self.notes.get("solution_files")),
            ) if missing
        ]
        if lost:
            self.log(f"The fix round removed {' and '.join(lost)}; keeping the content from before it.")
            self._restore(before)

    # --- driver ------------------------------------------------------------------

    def run(self) -> CreateResult:
        try:
            result = self._run()
            self.c.last_blocker = "" if result.ok else result.message
            self.c.save()
            return result
        finally:
            self.ws.close()

    def _environment_build(self) -> str:
        gate = dockerfile_gate(self.c)
        if gate.blocking:
            return "docker build exit 1\n" + format_gates([gate])
        self._keep_docker(MIN_BUILD_SECONDS)
        return self.ws.ensure_image()

    def _prepare_environment(self) -> CreateResult | None:
        """Dockerfile and dev image; a result only when the run must stop."""
        if "environment" not in self.notes:
            self.log("Setting up the Docker environment…")
            self.note(environment=self.environment())
        build = self._environment_build()
        exit_code = build_exit_code(build)
        infrastructure_error = docker_infrastructure_error(exit_code, build)
        if exit_code not in (0, 124, 137) and not infrastructure_error:
            self.log("The Dockerfile build failed. Trying one repair with the build log…")
            self.note(environment=self.environment(build))
            build = self._environment_build()
            exit_code = build_exit_code(build)
            infrastructure_error = docker_infrastructure_error(exit_code, build)
        if exit_code == 0:
            return None
        # A killed or timed-out build can succeed on resume without another
        # Dockerfile rewrite. A real build error needs the agent again.
        if exit_code not in {124, 137} and not infrastructure_error:
            with self._files_lock:
                self.notes.pop("environment", None)
                self.save_notes()
        headline = "Docker build interrupted; resume to retry:" if infrastructure_error else "The Dockerfile does not build:"
        return CreateResult(False, headline + "\n" + build[-1500:],
                            retry_repo=not infrastructure_error, transient=bool(infrastructure_error))

    def _prepare_prompt(self) -> GateResult | None:
        """Write the task prompt and repair it against the description gate.

        Returns the gate result when the prompt still blocks. Runs next to the
        environment agent: the prompt needs only the idea, not the image.
        """
        if not self.c.artifact("description.md").is_file():
            self.log("Writing the task prompt…")
            self.write_description()
        if "solution_files" in self.notes:
            return None
        prompt_gate = description_gate(self.c)
        # A structured call is cheap next to dropping the repo after its
        # clone, ideas and image are done.
        for _ in range(PROMPT_REPAIRS):
            if not prompt_gate.blocking:
                break
            self.log("Repairing the task prompt before implementing it…")
            self.write_description(format_gates([prompt_gate]))
            prompt_gate = description_gate(self.c)
        return prompt_gate if prompt_gate.blocking else None

    def _run(self) -> CreateResult:
        c = self.c
        self._start_clock()
        ensure_clone(c, log=self.log)
        # Category is an editor field no agent writes; older runs saved labels
        # the editor does not list.
        task = self.task()
        fixed = normalize_task(task)
        if fixed != task:
            self.write_task(fixed)
        if "idea" not in self.notes:
            self.progress("idea")
            self.log("Scouting the repo for task ideas…")
            ideas = self.notes.get("ideas") or self.ideate()
            if not ideas:
                # A scout cut off by its budget leaves notes too thin to turn
                # into ideas: that says nothing about the repo.
                self.log("The scout came back with no idea; scouting once more…")
                ideas = self.ideate()
            if not ideas:
                return CreateResult(False, "The scout found no idea in this repo (two passes).",
                                    retry_repo=True, early=True)
            self.notes["ideas"] = ideas
            self.save_notes()
            choice = self.pick(ideas)
            if choice is None:
                if not self.rescout_on_reject:
                    return CreateResult(False, "No idea picked; ideas are saved in notes.json.",
                                        retry_repo=True, early=True)
                # Otherwise a resumed run would re-reject the same ideas forever.
                self.notes.setdefault("rejected_ideas", []).extend(self.notes.pop("ideas"))
                self.save_notes()
                return CreateResult(False, "No idea reached the bar; a resumed run scouts again "
                                    "(they are kept under rejected_ideas in notes.json).",
                                    retry_repo=True, early=True)
            self.notes["idea"] = ideas[choice]
            self.save_notes()
            if ideas[choice].get("issue_url"):
                self.update_task(githubIssueUrl=ideas[choice]["issue_url"])
            else:
                # A re-picked idea must not keep the previous idea's issue.
                task = self.task()
                if task.pop("githubIssueUrl", None) is not None:
                    self.write_task(task)
            c.task_title = ideas[choice]["title"]
            c.reach("task_approved", ideas[choice]["title"])
            c.save()

        self.progress("env")
        # The prompt is one structured call that needs only the idea: it is
        # written while the environment agent builds the image.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="prompt") as pool:
            prompt = pool.submit(self._prepare_prompt)
            stopped = self._prepare_environment()
        if stopped is not None:
            return stopped
        c.reach("building", "environment ready")
        c.save()

        self.progress("prompt")
        blocked = prompt.result()
        if blocked is not None:
            return CreateResult(False, format_gates([blocked]), retry_repo=True)

        if "solution_files" not in self.notes:
            self.progress("solution")
            self.log("Implementing the solution…")
            files: list[str] = []
            reminder = ""
            for _ in range(PHASE_ATTEMPTS):
                self.notes["solution"] = self.implement(reminder)
                files = [f for f in self.ws.changed_files() if not is_test_path(f)]
                if files:
                    break
                self.log("The solution agent changed no repository files; running it once more…")
                reminder = (
                    "\n\nA previous attempt ended without changing any file in the repository. "
                    "Write the implementation with write_repo / edit_repo."
                )
            if not files:
                return CreateResult(False, "The solution agent changed no files.", retry_repo=True)
            self.notes["solution_files"] = files
            self.save_notes()

        if "packaged" not in self.notes:
            reminder = ""
            for _ in range(PHASE_ATTEMPTS):
                if "tests" in self.notes and "test.sh" in self.ws.changed_files():
                    break
                self.progress("tests")
                self.log("Writing the tests and test.sh…")
                self.notes["tests"] = self.write_tests(self.notes["solution_files"], reminder)
                self.save_notes()
                reminder = (
                    "\n\nA previous attempt ended without test.sh at the repository root. Keep the test "
                    "files already written, write test.sh with write_repo first, then run both modes."
                )
            if "test.sh" not in self.ws.changed_files():
                return CreateResult(False, "The tests agent did not write test.sh.", retry_repo=True)
            self.package()
        else:
            # Older runs saved new test runners with mode 100644. Repair those
            # before running gates so existing attempts can resume.
            path = c.artifact("test.patch")
            if path.is_file():
                old_patch = path.read_text(encoding="utf-8")
                repaired = make_test_sh_executable(old_patch)
                if repaired != old_patch:
                    path.write_text(repaired, encoding="utf-8")

        return self.self_check()

    def _docker_key(self) -> str:
        """Hash of everything the Docker runs read; the prompt is not part of it."""
        digest = hashlib.sha256()
        for name in ("Dockerfile", "test.patch", "solution.patch"):
            path = self.c.artifact(name)
            digest.update(path.read_bytes() if path.is_file() else b"-")
            digest.update(b"\0")
        try:
            mode = json.loads(self.c.artifact("task.json").read_text(encoding="utf-8")).get("testOutputMode")
        except (OSError, ValueError, AttributeError):
            mode = None
        digest.update(str(mode).encode())
        return digest.hexdigest()

    def _local_gates(self) -> list[GateResult]:
        key = self._docker_key()
        if self._docker_pass is not None and self._docker_pass[0] == key:
            results = run_static_gates(self.c)
            if not any(r.blocking for r in results):
                self.log("Docker tests already passed on this exact content; reusing that run.")
                results.append(self._docker_pass[1])
            return results
        results = self.gates(
            self.c, deadline=self._keep_docker(MIN_GATE_SECONDS) if self.deadline is not None else None,
            log=self.log,
        )
        docker = next((r for r in results if r.name == DOCKER_GATE and not r.skipped), None)
        if docker is not None:
            self._docker_pass = (key, docker) if gates_passed(results) else None
        return results

    def _check_round(self, previous: list[str] | None = None) -> tuple[list[GateResult], Critique]:
        """One round's local gates and critique, side by side.

        The critic reads the prompt and the patches, not the Docker runs, so
        it does not wait for them; it is told what the static checks found.
        """
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="critic") as pool:
            critique = pool.submit(lambda: self.critique(run_static_gates(self.c), previous))
            results = self._local_gates()
            if not gates_passed(results) and any(r.infrastructure_error for r in results):
                # The verdict is not used; a critic that failed too must not hide the Docker trouble.
                critique.exception()
                return results, Critique(requirement_coverage=[], issues=[], summary="")
            return results, critique.result()

    def self_check(self) -> CreateResult:
        """Local gates + Trial-QA critic, with up to ``critic_rounds`` fix rounds."""
        c = self.c
        gate_issues: list[str] = []
        prompt_issues: list[str] = []
        code_issues: list[str] = []
        # What the critic asked for last round, and the last content whose
        # gates passed (with that round's findings).
        asked: list[str] = []
        passing: tuple[dict, list[str], list[str], list[str]] | None = None
        self.progress("self_check")
        for round_no in range(self.critic_rounds + 1):
            self.log(f"Self-check round {round_no + 1}: local gates + Trial-QA critic…")
            results, critique = self._check_round(asked)
            if not gates_passed(results) and any(r.infrastructure_error for r in results):
                return CreateResult(False, "Local Docker checks interrupted; resume to retry:\n" + format_gates(results),
                                    transient=True)
            by_gate = {
                r.name: [f"[{r.name}] {f.finding} — {f.evidence}. {f.suggested_fix}".strip() for f in r.blocking]
                for r in results
            }
            gate_issues = [issue for issues in by_gate.values() for issue in issues]
            prompt_issues = by_gate.get("description", []) + [
                f"{i.problem} → {i.fix}" for i in critique.blocking if i.area == "prompt"
            ]
            docker_issues = by_gate.get("Dockerfile", [])
            code_issues = [
                issue for name, issues in by_gate.items() if name not in {"description", "Dockerfile"} for issue in issues
            ] + [
                f"[{i.area}] {i.problem} → {i.fix}" for i in critique.blocking if i.area != "prompt"
            ]
            self.notes["last_critique"] = critique.model_dump()
            self.save_notes()
            asked = [f"[{i.area}] {i.problem}" for i in critique.blocking]
            undone = ""
            if gates_passed(results):
                passing = (self._snapshot(), list(prompt_issues), list(code_issues), list(asked))
            elif passing is not None:
                # The repair broke checks that passed: go back to the content
                # that passed them rather than stop on (or build on) the wreck.
                undone = gate_issues[0][:600]
                self.log("The last fix round left the local checks failing; going back to the content that passed.")
                snapshot = passing[0]
                prompt_issues, code_issues, asked = (list(found) for found in passing[1:])
                self._restore(snapshot)
                gate_issues, docker_issues = [], []
            if gates_passed(results) and not critique.blocking:
                from contribute.pipeline import artifacts_hash

                self.log("Writing the solution approach and environment notes…")
                self.write_submission_docs()

                # Same shape the pipeline checks, so it skips re-running gates.
                c.gates = {
                    "content": artifacts_hash(c),
                    "ok": True,
                    "results": {r.name: r.status for r in results},
                }
                c.reach("self_reviewed", "local gates and critic passed")
                c.batch_failure = ""
                c.save()
                self.ws.remove_image()
                return CreateResult(True, f"Content ready: {critique.summary}")
            if round_no == self.critic_rounds:
                break
            if self.overtime_left() <= 0:
                self.log("Time budget and its overtime are used up; no further fix rounds.")
                break
            if prompt_issues:
                self.log("Rewriting the task prompt from the critic's findings…")
                kept = self.write_description("\n".join(prompt_issues))
                if kept:
                    code_issues.append(
                        "[tests] The prompt now states only these behaviours: " + "; ".join(kept)
                        + ". Remove or rewrite the tests that check anything else."
                    )
            if docker_issues:
                self.log("Repairing the Dockerfile from its validation findings…")
                self.note(environment=self.environment("\n".join(docker_issues)))
            if code_issues:
                self.log(f"Fixing {len(code_issues)} finding(s)…")
                retry = [
                    "[repair] The previous repair of these findings was discarded because it left the "
                    f"checks failing: {undone}. Change less at a time and rerun the tests as you go."
                ] if undone else []
                self.fix(code_issues + retry, rounds_left=self.critic_rounds - round_no)

        remaining = list(dict.fromkeys(gate_issues + prompt_issues + code_issues))
        return CreateResult(
            False,
            "Still failing after the fix rounds:\n- " + "\n- ".join(remaining[:15]),
            retry_repo=True,
        )

    def revise(self, feedback: str) -> CreateResult:
        try:
            return self._revise(feedback)
        finally:
            self.ws.close()

    def _revise(self, feedback: str) -> CreateResult:
        """Rework the content after a revert / change request, then self-check."""
        self.progress("self_check")
        self._start_clock()
        # The clone and image were removed after submit; the patches hold the work.
        ensure_clone(self.c, log=self.log)
        build = self._environment_build()
        if build_exit_code(build) != 0:
            interrupted = docker_infrastructure_error(build_exit_code(build), build)
            return CreateResult(False, "The Dockerfile does not build:\n" + build[-1500:], transient=interrupted)
        plan: Critique = self.llm.structured(
            Critique,
            REVISION_SYSTEM,
            f"Reviewer feedback:\n{feedback}\n\nTask prompt:\n{self.description()}\n\n"
            f"test.patch:\n{_excerpt(self.c.artifact('test.patch').read_text(encoding='utf-8'))}\n\n"
            f"solution.patch:\n{_excerpt(self.c.artifact('solution.patch').read_text(encoding='utf-8'))}",
        )
        # Everything the reviewer asked for is required, blocking or not.
        prompt_issues = [f"{i.problem} → {i.fix}" for i in plan.issues if i.area == "prompt"]
        code_issues = [f"[{i.area}] {i.problem} → {i.fix}" for i in plan.issues if i.area != "prompt"]
        self.notes.setdefault("revisions", []).append({"feedback": feedback, "plan": plan.model_dump()})
        self.save_notes()
        if prompt_issues:
            self.log("Rewriting the task prompt for the reviewer's feedback…")
            self.write_description("\n".join(prompt_issues))
        if code_issues:
            self.log(f"Fixing {len(code_issues)} reviewer finding(s)…")
            self.fix(code_issues)
        if not (prompt_issues or code_issues):
            return CreateResult(False, "Could not turn the feedback into changes:\n" + plan.summary)
        return self.self_check()
