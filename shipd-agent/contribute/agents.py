# LLM plumbing for contributor mode: a bounded tool-using agent runner and a
# structured-output call, both on the review stack's providers (review/llm.py),
# plus the prompts that carry the Olympus guide's rules.

from __future__ import annotations

import dataclasses
import json
import os
import time
from typing import Any, Callable, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from pydantic import BaseModel, Field

from review.config import ReviewConfig, get_review_config
from review.llm import make_chat_model
from contribute.tui import format_duration

# Builders write whole files in one tool call, so they need far more output
# than the review explore pass (4,096 tokens).
DEFAULT_MAX_OUTPUT_TOKENS = 16_000


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


# Tool-step budgets per agent (each step re-sends the conversation, so these
# bound LLM spend). Override with the CONTRIB_*_MAX_STEPS env vars.
def step_budget(phase: str) -> int:
    defaults = {"ideation": 25, "environment": 25, "solution": 80, "tests": 50, "fix": 35}
    return _env_int(f"CONTRIB_{phase.upper()}_MAX_STEPS", defaults[phase])


def contributor_config(base: ReviewConfig | None = None) -> ReviewConfig:
    config = base or get_review_config()
    return dataclasses.replace(
        config,
        review_explore_max_output_tokens=_env_int("CONTRIB_MAX_OUTPUT_TOKENS", DEFAULT_MAX_OUTPUT_TOKENS),
    )


class LLM:
    """The two calls contributor mode makes. Tests substitute a fake."""

    def __init__(self, config: ReviewConfig | None = None, *, log: Callable[[str], None] = print) -> None:
        self.config = contributor_config(config)
        self.log = log
        self._calls: dict[str, float] = {}  # tool_call_id → when it was asked for

    def agent(self, label: str, tools: list, system: str, user: str, *, max_steps: int) -> str:
        """Run this contribution's deep agent; returns its final notes.

        The step budget counts model calls. A deep agent's graph has many more
        nodes than a ReAct loop, so the old ``2 * steps + 5`` recursion cap
        stopped it after a handful of real actions.
        """
        from langgraph.errors import GraphRecursionError

        from contribute.harness import ContributionBudgetExceeded, StepBudget, create_contribution_harness

        budget = StepBudget(max_steps)
        agent = create_contribution_harness(make_chat_model(self.config, "explore"), tools, system)
        messages: list[BaseMessage] = []
        self.log(f"[{label}] agent started (≤{max_steps} model calls)")
        try:
            for chunk in agent.stream(
                {"messages": [HumanMessage(content=user)]},
                config={
                    "recursion_limit": max(50, 8 * max_steps),
                    "callbacks": [budget.callback()],
                },
                stream_mode="values",
            ):
                new = chunk.get("messages", [])
                for msg in new[len(messages):]:
                    self._log_message(label, msg)
                messages = new
        except (GraphRecursionError, ContributionBudgetExceeded):
            self.log(f"[{label}] step budget used up; keeping what it did")
        return final_text(messages)

    def structured(self, schema: type[BaseModel], system: str, user: str) -> Any:
        llm = make_chat_model(self.config, "finalize", structured_output=schema)
        return llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])

    def _log_message(self, label: str, msg: BaseMessage) -> None:
        if isinstance(msg, AIMessage):
            for call in msg.tool_calls or []:
                self._calls[call.get("id") or ""] = time.monotonic()
                self.log(f"[{label}] → {call['name']} {describe_args(call.get('args') or {})}")
        elif isinstance(msg, ToolMessage):
            text = msg.content if isinstance(msg.content, str) else str(msg.content)
            started = self._calls.pop(msg.tool_call_id or "", None)
            took = f" · {format_duration(time.monotonic() - started)}" if started is not None else ""
            self.log(f"[{label}] ← {msg.name}{took} · {' '.join(text.split())[:120]}")


# The argument that says what a tool call does, in the order tried.
_MAIN_ARGS = ("command", "path", "pattern", "query", "name")


def describe_args(args: dict) -> str:
    """``cargo test -p core`` rather than ``{"command": "cargo test -p core", ...}``."""
    main = next((k for k in _MAIN_ARGS if isinstance(args.get(k), str)), None)
    if main is not None:
        text = " ".join(args[main].split())
    else:
        text = json.dumps(args, default=str) if args else ""
    return text[:160] + ("…" if len(text) > 160 else "")


def final_text(messages: list[BaseMessage]) -> str:
    """The agent's notes. A budget stop often ends on a tool call, so the last
    plain reply wins and, failing that, the last non-empty reply."""
    fallback = ""
    for msg in reversed(messages):
        if not isinstance(msg, AIMessage):
            continue
        text = msg.content if isinstance(msg.content, str) else str(msg.content)
        if not text:
            continue
        if not msg.tool_calls:
            return text
        fallback = fallback or text
    return fallback


# --- structured outputs ---------------------------------------------------------


class TaskIdea(BaseModel):
    title: str = Field(description="Short issue-style title")
    ask: str = Field(description="2–4 sentences, maintainer voice, opening with the ask itself")
    behaviours: list[str] = Field(description="Observable behaviours the hidden tests will check")
    subsystems: list[str] = Field(description="Existing repo paths (directories or files) the change must modify")
    why_hard: str = Field(description="Why agents must explore widely (long sequence length)")
    search_terms: list[str] = Field(description="2–4 short queries for duplicate search")
    risks: str = Field(description="Ambiguity, fairness or duplicate risks")
    difficulty: int = Field(
        default=3, ge=1, le=5,
        description="1 = an agent solves it from one file; 3 = several files in one subsystem; "
        "5 = coordinated changes across ≥3 subsystems with interacting edge cases",
    )
    files_touched: int = Field(default=0, description="Estimated files the golden solution changes")
    agent_traps: str = Field(
        default="",
        description="What a strong agent's first attempt will likely get wrong, and why the "
        "prompt still states it fairly",
    )
    issue_url: str = Field(default="", description="The seed issue's URL when the idea comes from one, else empty")


class IdeaList(BaseModel):
    ideas: list[TaskIdea]


class TaskDescription(BaseModel):
    title: str
    description: str = Field(description="The task prompt: prose only, no headings, lists or code")


class Issue(BaseModel):
    area: Literal["prompt", "tests", "solution", "harness"]
    problem: str
    fix: str
    blocking: bool


class Critique(BaseModel):
    requirement_coverage: list[str] = Field(
        description="One line per requirement in the prompt: the requirement → the test(s) "
        "that check it, or UNTESTED"
    )
    issues: list[Issue]
    summary: str

    @property
    def blocking(self) -> list[Issue]:
        return [i for i in self.issues if i.blocking]


# --- prompts -------------------------------------------------------------------------

GUIDE_TASK_RULES = """\
What makes an accepted Olympus task (from the contributor guide):
- It must be genuinely hard for frontier coding agents. If you think you know what
  "challenging" means, bump it up a notch. Nova (weakest) should almost never solve
  it, Orion (strongest) only occasionally, and Orion's solving runs must average
  ≥256K tokens of sequence length: the task must force real exploration of a large
  codebase, long test cycles and many iterations. A task an agent can finish after
  reading two files fails the bar.
- Cross-cutting changes across several layers/subsystems are the best lever.
- One coherent change with a few load-bearing details — not a list of small asks
  (the description check fails tasks with too many distinct asks).
- R2/P2: no existing PR solves it — open, merged OR closed/unmerged.
- R3: maintainers haven't declined it (check issues and discussions too).
- R4/P1: it fits the project's philosophy; no nonsensical features.
- P3 self-contained, P4 unambiguous, P5 objectively verifiable, P6 not prescriptive.
- No lines-of-code floor: difficulty for agents is what counts.
"""

DIFFICULTY_CALIBRATION = """\
Difficulty calibration. Frontier agents routinely solve, so these FAIL the bar:
- a feature confined to one file or one layer, or an option/flag threaded
  through a single code path;
- a bug fix with a clear reproduction or stack trace;
- a wrapper around existing functionality, or anything whose design is obvious
  from one similar existing feature (copy, paste, adapt);
- anything finishable after reading two or three files.
What holds up:
- coordinated changes across three or more subsystems (e.g. parser → planner →
  executor → serialization, or API → validation → storage → wire format);
- new semantics with many interacting, prompt-stated edge cases (nulls, ordering,
  partitioning, concurrency, error propagation, compatibility) where the obvious
  first attempt passes simple cases and breaks on the rest;
- invariants that must hold across modules, so the agent has to read and keep a
  large part of the codebase in context (this is what pushes Orion's sequence
  length past 256K tokens; the payout rises up to 768K).
Reference — an accepted task: in a columnar query engine, add distinct, variance/
stddev, median, geometric/harmonic mean and group_concat aggregations that must
return the same answer however a group's rows are split across partitions;
~10 files across the logical plan, physical plan and SQL parser; 49 tests.
Must stay fair: every hard part is stated in the prompt or discoverable in the
repo. Hard because of breadth and edge cases, never because of hidden rules.
Must be gradable offline in one Linux container: no GPUs, VMs, other OSes,
browsers/UI rendering, real clusters or network services.
"""

IDEATION_SYSTEM = f"""\
You are scouting a GitHub repository for one Olympus task: a GitHub-issue-like
change a senior maintainer would accept, hard enough to challenge frontier agents.

{GUIDE_TASK_RULES}
{DIFFICULTY_CALIBRATION}
Work method:
1. Read the README and the architecture (top-level layout, core packages, how a
   request/command flows through the layers). Prefer depth over breadth.
2. Start from the seed feature requests listed in the user message (no PR in any
   state references them and maintainers haven't declined them): read the
   thread's intent, then the code it would touch. Also look for capabilities the
   project clearly wants but lacks: TODOs, documented limitations, design notes,
   half-implemented features, asymmetries between sibling components (supported
   in one backend but not another).
   Size each candidate against the calibration above by reading the code paths it
   would really change — list concrete existing paths, not guesses.
3. For every candidate, run search_github with 2–3 phrasings. Drop any idea with a
   PR in ANY state or an issue where maintainers declined it.
4. Finish with notes on 3 surviving ideas: the ask, the behaviours tests would
   check, the subsystems it crosses (real paths), why agents must explore widely,
   your duplicate searches and what they returned, and the risks.
"""

ENVIRONMENT_SYSTEM = """\
You are setting up the Docker environment for a task in this repository.

Dockerfile rules (all mandatory):
- FROM public.ecr.aws/d3j8x8q7/olympus-base-{language}:latest
- WORKDIR /app
- Install every dependency at build time: containers run with --network none.
- No test commands in any RUN step (cargo test/nextest, pytest, go test, npm test,
  jest, …). No references to test.patch/solution.patch.
- It must build from the clean repo (no patches applied).
- End with CMD ["/bin/bash"].
- Install a JUnit XML reporter if the test framework lacks one (e.g. go-junit-report,
  jest-junit, pytest has --junitxml).
- Never mention Shipd, Olympus, challenge or quest.

Layer order, which is what makes the build finish. The image is linux/amd64,
usually emulated, in a Docker VM with about 4 GB of memory. Compiling a whole
workspace there can take hours and is the usual reason creation looks stuck:
- Install system packages and release-binary tools BEFORE any `COPY`.
- Never compile tools from source. cargo-nextest:
  `curl -LsSf https://get.nexte.st/latest/linux | tar zxf - -C ${CARGO_HOME:-/root/.cargo}/bin`
- COPY only the dependency manifests (go.mod/go.sum, Cargo.toml/Cargo.lock,
  package.json and the lockfile, pyproject.toml, pom.xml), then download
  dependencies in their own RUN.
- Then `COPY . .`. Do not `go build ./...`, `cargo build --workspace`, or
  `cargo build --tests` without `-p`. Download is what later offline runs need.
  Compile only the one package the task touches, and only when that package is
  small. If the build is killed (exit 137), set a lower job count (for example
  ENV CARGO_BUILD_JOBS=1) rather than compiling more of the repo.
- The image is built from the clean commit, not from files you edit afterwards.
  Editing source does not require a rebuild: run_in_container copies the
  working tree over /app.
- /app/target persists between run_in_container calls, so a compile is paid once
  and a timed-out one continues on the next call. Changing RUSTFLAGS or the
  toolchain throws that away; settle them in the Dockerfile before compiling.
- Before writing the Dockerfile, compare the toolchain the repo's CI uses
  (.github/workflows, rust-toolchain*, rust-version, go.mod's go line,
  .nvmrc/engines, python_requires) with the base image's (Rust 1.95.0 in
  olympus-base-rust). CI on "stable" or "latest" means newer than the image.
- If the code needs a newer compiler or runtime than the base image has (e.g.
  "use of unstable library feature", an MSRV error, a newer Go/Node/Python
  version), install the version the repo's CI uses in the Dockerfile
  (`rustup toolchain install <ver> --profile minimal && rustup default <ver>`,
  or the language's equivalent). Never work around it with RUSTC_BOOTSTRAP,
  nightly -Z flags or similar: test.sh and the reviewer's runs would not have them.

Steps: read the build/test config, write the Dockerfile with write_artifact,
then call build_image once. If its first line is not "docker build exit 0",
change the Dockerfile and call build_image once more. Then use run_in_container
to run the existing tests of the subsystems listed below offline.

Finish with notes: the exact command(s) that run the relevant existing tests with
JUnit output, which existing tests are flaky/need network/are broken at base (they
may be excluded from `base`, with the reason), and anything surprising.
"""

DESCRIPTION_SYSTEM = """\
You write the task prompt for an Olympus submission, the way a maintainer writes a
GitHub issue. Rules from the contributor guide:
- Natural prose, full sentences. Open with the ask itself ("Add X to Y", "Fix Z
  when …"); the first line must stand on its own without the title.
- Skip motivation and "what the repo currently lacks" preamble.
- No headings, no bulleted requirement lists, no code snippets, no URLs.
- Describe behaviour, not implementation: don't name internal classes, helpers,
  fields or the file layout a developer would find on their own.
- Not prescriptive: never leak how to implement it.
- But state every behaviour the tests will check, including edge cases and error
  behaviour — a test of something the prompt never says is an unfair fail, and a
  stated requirement nobody tests lets wrong solutions pass.
- Only pin exact output (messages, formats) when the tests truly need it, and then
  say so explicitly.
- Hard cap 1,000 words including the title; aim for 250–600.
- Never mention Shipd, Olympus, challenge, quest, tests or hidden tests.
"""

SOLUTION_SYSTEM = """\
You implement the golden solution for this task in the repository. Requirements:
- S1 meet every requirement in the task prompt below — nothing missing.
- S2 no regressions; follow the repo's existing patterns, naming and style.
- S3 no unrelated changes: no drive-by refactors, reformatting or reordering.
- S4 no AI artifacts: no filler comments, no unexplained defensive code, no new
  coding patterns foreign to the repo, no debug prints, no dead code.
- Production quality a maintainer would merge, including docs/changelog only if
  the repo's convention requires it.
- Do NOT write or modify tests (test files, fixtures, test.sh) — that is a separate
  step. Your writes to test paths will be refused.
- Use run_in_container to compile and to run the existing tests for the areas you
  touch, so nothing regresses. Iterate until it builds and existing tests pass.
- Iterate with the narrowest command that answers your question: a type check
  (`cargo check -p <crate> --tests`, `go vet ./<pkg>/...`, `tsc --noEmit`) for
  compile errors, then only the tests for what you touched (a test-name filter,
  one package). Run the wider suite once at the end, not after every edit.
Finish with notes: files changed, the design in a few sentences, and anything a
test writer must know about observable behaviour (not internals).
"""

TESTS_SYSTEM = """\
You write the hidden tests and test.sh for this task. The agent being graded sees
only the repo and the task prompt, so the tests are its exam. Requirements:
- T1 they fail at the base commit and pass with the solution.
- T2 deterministic: no timing, randomness, ordering or machine dependence.
- T3 strong: a wrong or partial solution must not pass.
- T4 cover every behaviour the prompt states and its obvious edge cases. Each
  requirement in the prompt needs at least one test (untested requirements are
  false positives in Trial QA).
- T5 never check behaviour the prompt doesn't state and the repo doesn't make
  discoverable (unfair fails).
- T6 no network. T7 don't pin exact messages/formatting unless the prompt does.
- T8 keep the framework's real failure output; no custom reporters that hide it.
- Test the behaviour through public interfaces, not the solution's internals, so a
  correct alternative implementation also passes.
- Follow the repo's test conventions and locations. No file or directory names with
  challenge, quest or olympus; no mention of Shipd/Olympus anywhere.

test.sh at the repo root (write it with write_repo):
- usage: ./test.sh [--output_path <junit.xml>] <base|new>; cd /app first.
- base: the repo's existing tests for the area the change touches (a real
  regression check, not a smoke test); exclude only flaky/network/already-broken
  tests, with a short comment saying why.
- new: only the new tests.
- writes JUnit XML to --output_path; no fail-fast flags; no `set -e`; exit non-zero
  when any test fails.
You may only write test files and test.sh; the solution files are off limits.
- Iterate with the narrowest command that answers your question: a type check
  (`cargo check -p <crate> --tests`, `go vet ./<pkg>/...`, `tsc --noEmit`) for
  compile errors, then only the tests for what you touched (a test-name filter,
  one package). Run test.sh base and new at the end, not after every edit.
Run `./test.sh --output_path /tmp/new.xml new` and `... base` in the container:
both must pass with the solution in place. Finish with the list of tests and the
requirement each one checks.
"""

CRITIC_SYSTEM = """\
You are Trial QA for an Olympus submission: you decide whether its tests grade
agent solutions correctly, before any agent runs. Inspect the task prompt, the
test patch and the solution patch.

Report blocking issues for:
- false positives: a requirement in the prompt that no test checks, or a test too
  weak to reject a plausible wrong/partial solution;
- unfair fails: a test asserting behaviour the prompt doesn't state and the repo
  doesn't make discoverable, over-pinned output text/format, tests coupled to
  the solution's internals so a valid alternative implementation would fail;
- a prompt that is prescriptive, leaks the implementation, uses headings/lists/
  code, asks for too many distinct things, or is ambiguous;
- a solution that misses a requirement, contains unrelated changes, AI filler, or
  test-fitted hardcoding; a test.sh that hides failures or uses fail-fast flags;
- anything mentioning Shipd, Olympus, challenge or quest.
Non-blocking notes may be included with blocking=false. Be concrete: each issue's
fix must say exactly what to change. Fill requirement_coverage for every
requirement in the prompt.
"""

REVISION_SYSTEM = """\
A submitted Olympus task came back from review (reverted or changes requested).
Turn the reviewer's feedback into concrete issues: one issue per thing to change,
each with its area (prompt, tests, solution, harness), the problem, and the exact
fix. Every item the reviewer asked for is required, so mark all of them blocking.
Keep the task's scope unless the feedback says to change it. Also flag anything
the feedback implies elsewhere (e.g. a prompt change that tests must follow).
requirement_coverage: list each prompt requirement and whether tests cover it
after the fixes. summary: one paragraph on what the reviewer wants.
"""
