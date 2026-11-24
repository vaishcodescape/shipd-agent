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
from review.rubric_defaults import MAX_PROMPT_REQUIREMENTS
from contribute.state import STOP_REQUESTED, raise_if_stopped
from contribute.tui import format_duration

# Builders write whole files in one tool call, so they need far more output
# than the review explore pass (4,096 tokens).
DEFAULT_MAX_OUTPUT_TOKENS = 16_000
# Asks the prompt writer aims for: headroom under the description gate's cap,
# because the critic counts distinct asks its own way.
TARGET_PROMPT_REQUIREMENTS = 7
# Waits between tries of a structured call that failed or came back malformed.
STRUCTURED_RETRY_DELAYS_SEC = (5, 20)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


# Model calls per agent. By default there is no count cap: an agent stopped
# mid-change (a 5/5 solution at 45 calls, fix rounds at 30) left work that
# the next round had to finish, which cost more than the calls it saved. Each
# phase's time budget still ends it. CONTRIB_<PHASE>_MAX_STEPS caps one phase;
# CONTRIB_CAP_MODEL_CALLS=1 brings back these per-phase caps.
CAPPED_STEP_BUDGETS = {"ideation": 15, "environment": 15, "solution": 45, "tests": 30, "fix": 30}
UNCAPPED_STEPS = 10_000


def step_budget(phase: str) -> int:
    capped = os.getenv("CONTRIB_CAP_MODEL_CALLS", "").strip().lower() in {"1", "true", "yes"}
    return _env_int(f"CONTRIB_{phase.upper()}_MAX_STEPS", CAPPED_STEP_BUDGETS[phase] if capped else UNCAPPED_STEPS)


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

    def agent(
        self, label: str, tools: list, system: str, user: str, *, max_steps: int,
        max_seconds: float | None = None,
    ) -> str:
        """Run this contribution's deep agent; returns its final notes.

        The step budget counts model calls. A deep agent's graph has many more
        nodes than a ReAct loop, so the old ``2 * steps + 5`` recursion cap
        stopped it after a handful of real actions. ``max_seconds`` stops it
        from starting another model call once that much time has passed.
        """
        from langgraph.errors import GraphRecursionError

        from contribute.harness import ContributionBudgetExceeded, StepBudget, create_contribution_harness

        deadline = time.monotonic() + max_seconds if max_seconds is not None else None
        budget = StepBudget(max_steps, deadline=deadline)
        agent = create_contribution_harness(make_chat_model(self.config, "explore"), tools, system, budget=budget)
        messages: list[BaseMessage] = []
        limits = [] if max_steps >= UNCAPPED_STEPS else [f"≤{max_steps} model calls"]
        if max_seconds is not None:
            limits.append(f"≤{format_duration(max_seconds)}")
        self.log(f"[{label}] agent started" + (f" ({', '.join(limits)})" if limits else ""))
        try:
            for chunk in agent.stream(
                {"messages": [HumanMessage(content=user)]},
                config={
                    "recursion_limit": max(50, 8 * min(max_steps, 1_000)),
                    "callbacks": [budget.callback()],
                },
                stream_mode="values",
            ):
                new = chunk.get("messages", [])
                for msg in new[len(messages):]:
                    self._log_message(label, msg)
                messages = new
        except (GraphRecursionError, ContributionBudgetExceeded) as exc:
            what = "time" if "time" in str(exc) else "step"
            self.log(f"[{label}] {what} budget used up; keeping what it did")
        return final_text(messages)

    def structured(self, schema: type[BaseModel], system: str, user: str) -> Any:
        """One structured-output call, retried on rate limits, overloads,
        timeouts and replies that do not fit the schema."""
        from contribute.harness import retryable_llm_error

        llm = make_chat_model(self.config, "finalize", structured_output=schema)
        messages = [SystemMessage(content=system), HumanMessage(content=user)]
        for delay in (*STRUCTURED_RETRY_DELAYS_SEC, None):
            raise_if_stopped()
            try:
                result = llm.invoke(messages)
                if result is None:
                    raise ValueError(f"The model returned no {schema.__name__}.")
                return result
            except Exception as exc:
                if delay is None or not retryable_llm_error(exc):
                    raise
                self.log(f"[{schema.__name__}] {type(exc).__name__}: {str(exc)[:160]}; trying again in {delay}s")
                if STOP_REQUESTED.wait(delay):
                    raise_if_stopped()
        raise AssertionError("unreachable")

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
    """``pytest tests/x.py`` rather than ``{"command": "pytest tests/x.py", ...}``."""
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
    behaviours: list[str] = Field(
        description="3–6 observable behaviours the hidden tests will check, each ONE checkable thing "
        "(no bundles joined by 'and' or semicolons). Not 'X stays unchanged' guarantees: the "
        "existing tests already cover regressions."
    )
    subsystems: list[str] = Field(description="Existing repo paths (directories or files) the change must modify")
    why_hard: str = Field(description="Why agents must explore widely (long sequence length)")
    search_terms: list[str] = Field(description="2–4 short queries for duplicate search")
    risks: str = Field(description="Ambiguity, fairness or duplicate risks")
    difficulty: int = Field(
        default=3, ge=1, le=5,
        description="Rate the code an agent must read and keep consistent, not how many requirements "
        "the prompt lists: 1 = an agent solves it from one file; 3 = several files in one subsystem; "
        "4 = one invariant that must hold across 2 subsystems; 5 = one change that must pass through "
        "≥3 subsystems (e.g. build-time generator → runtime loader → renderer) where the obvious first "
        "attempt breaks a stated edge case. A task within the scope budget can be a 5.",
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
    behaviours: list[str] = Field(
        default_factory=list,
        description="The behaviours this prompt states, which the tests will cover: the given list, "
        "minus any you dropped to stay within the ask limit",
    )


class SubmissionDocs(BaseModel):
    approach: str = Field(description="approach.md: how the reference solution works")
    environment: str = Field(description="environment.md: how the Docker environment is set up and tests run")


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

GUIDE_TASK_RULES = f"""\
What makes an accepted Olympus task (from the contributor guide):
- It must be genuinely hard for frontier coding agents. If you think you know what
  "challenging" means, bump it up a notch. Nova (weakest) should almost never solve
  it, Orion (strongest) only occasionally, and Orion's solving runs must average
  ≥256K tokens of sequence length: the task must force real exploration of a large
  codebase, long test cycles and many iterations. A task an agent can finish after
  reading two files fails the bar.
- Cross-cutting changes across several layers/subsystems are the best lever.
- One coherent change with a few load-bearing details — not a list of small asks
  (the description check fails a prompt with more than {MAX_PROMPT_REQUIREMENTS} distinct asks).
- R2/P2: no existing PR solves it — open, merged OR closed/unmerged.
- R3: maintainers haven't declined it (check issues and discussions too).
- R4/P1: it fits the project's philosophy; no nonsensical features.
- P3 self-contained, P4 unambiguous, P5 objectively verifiable, P6 not prescriptive.
- No lines-of-code floor: difficulty for agents is what counts.
"""

DIFFICULTY_CALIBRATION = f"""\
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
- new semantics whose few prompt-stated edge cases interact (nulls, ordering,
  partitioning, concurrency, error propagation) so the obvious first attempt
  passes simple cases and breaks on the rest;
- invariants that must hold across modules, so the agent has to read and keep a
  large part of the codebase in context (this is what pushes Orion's sequence
  length past 256K tokens; the payout rises up to 768K).
Reference — an accepted task: in a columnar query engine, add distinct, variance/
stddev, median, geometric/harmonic mean and group_concat aggregations that must
return the same answer however a group's rows are split across partitions;
~10 files across the logical plan, physical plan and SQL parser; 49 tests.
Must stay fair: every hard part is stated in the prompt or discoverable in the
repo. Hard because of breadth and edge cases, never because of hidden rules.
Scope budget: the prompt states at most {TARGET_PROMPT_REQUIREMENTS} requirements, and the
reference solution plus tests must be built in about 20 minutes of agent time.
Difficulty comes from how much code the one change crosses, not from the number
of asks. To make an idea harder, route the one change through more layers that
must agree (generator, loader, cache, renderer, wire format), never add asks. Do not add compatibility clauses ("X keeps working", "Y is unchanged"),
second features or extra entry points to make a task harder: each is another
ask, and the existing tests already guard regressions.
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
- No test commands in any RUN step (pytest, npm test, jest, vitest, …). No
  references to test.patch/solution.patch.
- It must build from the clean repo (no patches applied).
- End with CMD ["/bin/bash"].
- Install a JUnit XML reporter if the test framework lacks one (jest-junit for
  jest; vitest has --reporter=junit; pytest has --junitxml).
- Never mention Shipd, Olympus, challenge or quest.

Speed rules. The image is linux/amd64, emulated on the host, and the whole
submission has a 30-minute budget:
- Install system packages BEFORE any `COPY`, in one RUN, only what the tests need.
- COPY only the dependency manifests first (package.json + the lockfile,
  pnpm-workspace.yaml, .npmrc; pyproject.toml, setup.py/setup.cfg,
  requirements*.txt, uv.lock/poetry.lock), install dependencies in their own
  RUN, then `COPY . .`. Editing source then never reinstalls dependencies.
- TypeScript: use the repo's package manager and lockfile (`npm ci`,
  `pnpm install --frozen-lockfile` via corepack, `yarn install --frozen-lockfile`).
  Skip browser downloads (PUPPETEER_SKIP_DOWNLOAD=1, PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1).
  Run the repo's build step only if the tests import built output.
- Python: `pip install --no-cache-dir -e '.[test]'` (or the dev/test extra or
  requirements file the repo's CI uses), or `uv sync --frozen` with a uv.lock.
  pytest's --junitxml needs no extra package.
- Match the runtime the repo's CI uses (.nvmrc/engines, python_requires,
  .github/workflows) when the base image's is too old, by installing that
  version in the Dockerfile.
- The image is built from the clean commit, not from files you edit afterwards.
  Editing source does not require a rebuild: run_in_container syncs the
  working tree into /app.

Steps: read the build/test config, write the Dockerfile with write_artifact,
then call build_image once. If its first line is not "docker build exit 0",
change the Dockerfile and call build_image once more. Then use run_in_container
to run the existing tests of the subsystems listed below offline, one targeted
test file or directory, not the whole suite.

Finish with notes: the exact command(s) that run the relevant existing tests with
JUnit output, which existing tests are flaky/need network/are broken at base (they
may be excluded from `base`, with the reason), and anything surprising.
"""

DESCRIPTION_SYSTEM = f"""\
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
- At most {TARGET_PROMPT_REQUIREMENTS} asks; more than {MAX_PROMPT_REQUIREMENTS} fails the description check. Each
  must / should / needs to / has to counts as one ask, and so does each sentence
  that opens with a verb such as Add, Keep, Make, Ensure, Reject, Preserve. Write
  the rest as plain statements of behaviour ("Unknown names are rejected").
- Don't promise that existing behaviour stays unchanged; the existing tests
  already cover that, and each such promise is another ask.
- If the behaviours don't fit those limits, drop the least load-bearing ones and
  return the behaviours the prompt does state. The tests will cover only those.
- Hard cap 1,000 words including the title; aim for 250–600.
- Never mention Shipd, Olympus, challenge, quest, tests or hidden tests.
- What reviewers flag in prose: plain ASCII only (no em/en dashes, curly quotes,
  arrows or ellipsis characters); no paragraph of 120 words or more; no
  hard-wrapped lines (one line per paragraph); no runs of blank lines.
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
  (`npx tsc --noEmit -p <project>`, `python -m compileall -q <pkg>`) for
  syntax/type errors, then only the tests for what you touched (one test file,
  a -k / -t name filter). Run the wider suite once at the end, not after every edit.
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
- exports NO_COLOR=1 and FORCE_COLOR=0 and passes the runner's no-colour flag
  (mocha --no-colors, pytest --color=no): ANSI escape codes in failure messages
  make the JUnit XML invalid.
- What reviewers flag in tests: name new test files the predictable way
  (test_*.py, *_test.py, *_test.go, *.test.ts/js/tsx/jsx, *Test.java); nothing
  but tests and test.sh in the test patch (no source or fixtures under src/ that
  are not test files); no package installs in test.sh; no `2>/dev/null` or
  `--tb=no/line` hiding failures; assert behaviour, not a long literal snapshot.
You may only write test files and test.sh; the solution files are off limits.
- Iterate with the narrowest command that answers your question: a type check
  (`npx tsc --noEmit -p <project>`, `python -m compileall -q <pkg>`) for
  syntax/type errors, then only the tests for what you touched (one test file,
  a -k / -t name filter). Run test.sh base and new at the end, not after every edit.
Run `./test.sh --output_path /tmp/new.xml new` and `... base` in the container:
both must pass with the solution in place. Finish with the list of tests and the
requirement each one checks.
"""

SUBMISSION_DOCS_SYSTEM = """\
You fill in two reviewer-facing fields of a finished Olympus submission. They
are read by reviewers, never by the graded agent. Plain markdown, no headings
above level 3, each under 250 words.
- approach: the reference solution's design: which parts of the codebase it
  changes and why, the key decisions and the edge cases it handles. Describe
  what the patch does; do not invent anything it does not do.
- environment: the base image, the system packages and dependency install
  steps in the Dockerfile, the runtime versions, and how test.sh runs the base
  and new tests with JUnit output. Mention tests excluded from base and why.
Never mention Shipd, Olympus, challenge or quest.
"""

REPAIR_SYSTEM = """\
Repair the existing task against the reported findings. The test and solution
patches have already been applied to your checkout. Inspect the affected files,
test.sh, and the saved Dockerfile with the workspace tools before editing.
You may edit the implementation, tests, test.sh, and Dockerfile.

Keep changes scoped to the task. Test public behavior and every stated edge
case. Fix a real grading problem without making the tests weaker, coupling
them to implementation details, or changing behavior the prompt promises.
Keep test.sh executable with base and new modes, --output_path JUnit output,
and the test process's exit code. Tests run offline with no fail-fast flags.

If the Dockerfile must change, keep its assigned base image, WORKDIR /app,
and CMD ["/bin/bash"]. Install dependencies before test execution, and build
from the clean commit with build_image. Do not copy patches or run tests
inside Dockerfile layers. Use run_in_container for the narrow failing checks,
then run both modes of test.sh with the solution in place. Report each fix
and the observed results. The workflow will regenerate patches and verify
the tests with and without the solution.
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

Then read it the way the Shipd reviewer does (shipd-rubric.md), who scores
Problem, Tests and Solution 0-3 and returns anything below 2:
- Problem: concise natural prose, no AI slop or rigid sections, not prescriptive,
  one focused behavioural ask, self-contained and objectively verifiable, fits the
  repo's design, restates no behaviour the repo already makes discoverable.
- Tests: base runs the area's existing tests (exclusions justified), new runs only
  the added tests; deterministic; behaviour through public interfaces; covers each
  stated requirement and its obvious edge cases; no weak tests that already pass at
  base; clear arrange/act/assert; shared helpers instead of copy-paste.
- Solution: meets every requirement from the prompt alone (not reverse-engineered
  from the tests); follows repo patterns and idioms; no unrelated edits, dead or
  debug code, filler comments, swallowed errors, hardcoded test-fit values,
  unneeded public API changes or leaks/races.
- Dockerfile/test.sh: minimal, no unnecessary packages, no AI-style comments.
Anything that would score a band 1 or 0 (must be fixed before approval) is
blocking; band-2 polish goes in with blocking=false.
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
