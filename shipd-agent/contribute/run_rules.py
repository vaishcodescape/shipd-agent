# Olympus rollout criteria and token costs, plus the one-run-at-a-time rollout
# planner that stops as soon as an outcome is decided.
#
# Source of truth is Shipd's own readiness criteria (`shipd problems view`,
# ids in parentheses below), checked 2026-11-21. Shipd changes these often —
# edit the constants when a new update lands; Shipd's live verdicts always win.

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable


@dataclass(frozen=True)
class AgentRule:
    name: str
    min_runs: int
    # Inclusive upper bound on passes / runs.
    max_pass_rate: float
    # At least this many runs must pass (Orion needs one).
    min_passes: int
    # Shipd tokens per run (`shipd runs presets` shows the live price).
    cost: int
    # Solving runs must AVERAGE at least this sequence length (None = no bar).
    min_pass_avg_sequence_tokens: int | None = None

    def allowed_passes(self, runs: int) -> int:
        """Most passes allowed after ``runs`` runs (at least the minimum)."""
        return math.floor(self.max_pass_rate * max(runs, self.min_runs) + 1e-9)


# agentNovaPassRate: Nova solves it in at most 25% of runs.
NOVA = AgentRule(name="Nova", min_runs=4, max_pass_rate=0.25, min_passes=0, cost=8)
# agentPassStructure: Orion solves it in at least one run and at most 25%.
# agentPassSequenceLength: Orion's solving runs average ≥ 256K sequence length.
ORION = AgentRule(
    name="Orion",
    min_runs=4,
    max_pass_rate=0.25,
    min_passes=1,
    cost=16,
    min_pass_avg_sequence_tokens=256_000,
)
# agentVegaPassRate: Vega solves it in at most 25% of runs.
VEGA = AgentRule(name="Vega", min_runs=4, max_pass_rate=0.25, min_passes=0, cost=10)

AGENT_RULES: tuple[AgentRule, ...] = (NOVA, ORION, VEGA)

# agentNoCheating: cheat rate across all agents must be BELOW this.
MAX_CHEAT_RATE = 0.20
# agentFair / agentNoEnvBlocker: a single unfair or environment-blocked run fails.

# Pre-rollout steps, in the order Shipd runs them (Shipd CLI step names).
# None = cost not published. The quality checks run in stages: verifyTests,
# verifySolution, verifyFlakiness and descriptionQuality must pass before
# solutionQuality (12) and then test quality (12).
CHECK_STAGES: tuple[tuple[str, float | None], ...] = (
    ("prechecks", None),
    ("scope gate", 4),
    ("image build", 0.5),
    ("verify tests + solution + flakiness + description quality", None),
    ("solution quality", 12),
    ("test quality", 12),
)
TRIAL_QA_COST = 30
TRIAL_QA_COST_PER_EXTRA_RUN = 5
# Trial QA needs this many working runs (checks view: trialQa.minWorkingRuns).
TRIAL_QA_MIN_WORKING_RUNS = 12

# Run one Nova first (Shipd's "Quick Check" preset): it is the cheapest and
# weakest agent, so a pass on its first run is the clearest "too easy" signal.
# The rules still allow 1 Nova pass in 4, so this is a token-saving policy.
STOP_ON_FIRST_NOVA_PASS = True

# Order rollouts are launched in: (agent, how many runs in this step).
# Nova ×1 probes for "too easy"; Orion next because without its required pass
# nothing else matters; then the rest of Nova; Vega last.
ROLLOUT_ORDER: tuple[tuple[str, int], ...] = (
    ("Nova", 1),
    ("Orion", ORION.min_runs),
    ("Nova", NOVA.min_runs - 1),
    ("Vega", VEGA.min_runs),
)


def rule_for(agent: str) -> AgentRule:
    for rule in AGENT_RULES:
        if rule.name.lower() == agent.strip().lower():
            return rule
    raise ValueError(
        f"Unknown agent {agent!r} (expected one of "
        + ", ".join(r.name for r in AGENT_RULES)
        + ")"
    )


@dataclass(frozen=True)
class RolloutRun:
    agent: str
    passed: bool
    # Max input+output tokens of any step (sum per compaction window); None
    # when the platform did not report it.
    sequence_tokens: int | None = None
    # Flags the evaluator put on the run.
    cheated: bool = False
    unfair: bool = False
    env_blocked: bool = False

    @classmethod
    def from_dict(cls, raw: dict) -> "RolloutRun":
        seq = raw.get("sequence_tokens")
        return cls(
            agent=rule_for(str(raw["agent"])).name,
            passed=bool(raw["passed"]),
            sequence_tokens=int(seq) if seq is not None else None,
            cheated=bool(raw.get("cheated", False)),
            unfair=bool(raw.get("unfair", False)),
            env_blocked=bool(raw.get("env_blocked", False)),
        )

    def to_dict(self) -> dict:
        return {
            "agent": self.agent,
            "passed": self.passed,
            "sequence_tokens": self.sequence_tokens,
            "cheated": self.cheated,
            "unfair": self.unfair,
            "env_blocked": self.env_blocked,
        }


@dataclass
class AgentTally:
    rule: AgentRule
    runs: int = 0
    passes: int = 0
    # Sequence lengths of passing runs that reported one.
    pass_sequences: list[int] = field(default_factory=list)
    # Passes whose sequence length was not reported.
    unknown_sequence_passes: int = 0

    @property
    def too_easy(self) -> bool:
        return self.passes > self.rule.allowed_passes(self.runs)

    @property
    def avg_pass_sequence(self) -> float | None:
        if not self.pass_sequences:
            return None
        return sum(self.pass_sequences) / len(self.pass_sequences)

    @property
    def sequence_ok(self) -> bool | None:
        """Whether solving runs clear the average bar (None = not known yet)."""
        bar = self.rule.min_pass_avg_sequence_tokens
        if bar is None:
            return True
        if self.unknown_sequence_passes or not self.pass_sequences:
            return None
        return self.avg_pass_sequence >= bar  # type: ignore[operator]


def tally_runs(runs: Iterable[RolloutRun]) -> dict[str, AgentTally]:
    tallies = {rule.name: AgentTally(rule=rule) for rule in AGENT_RULES}
    for run in runs:
        tally = tallies[rule_for(run.agent).name]
        tally.runs += 1
        if not run.passed:
            continue
        tally.passes += 1
        if run.sequence_tokens is None:
            tally.unknown_sequence_passes += 1
        else:
            tally.pass_sequences.append(run.sequence_tokens)
    return tallies


def minimum_total_runs() -> int:
    return sum(rule.min_runs for rule in AGENT_RULES)


def allowed_cheats(total_runs: int) -> int:
    """Most cheating runs that keep the rate strictly below MAX_CHEAT_RATE."""
    total = max(total_runs, minimum_total_runs())
    return math.ceil(MAX_CHEAT_RATE * total - 1e-9) - 1


@dataclass
class RolloutDecision:
    # "run": launch ``agent``; "trial_qa": all rules met;
    # "stop": outcome decided against us (see ``outcome``).
    action: str
    agent: str | None = None
    # Runs still owed in the current launch step (action == "run").
    count: int = 0
    # too_easy | unsolved | short_sequence | needs_sequence_check | cheating
    # | unfair | env_blocked | ok
    outcome: str = ""
    reason: str = ""
    options: list[str] = field(default_factory=list)


def _run_cost_line(rule: AgentRule, extra: int) -> str:
    return (
        f"{extra} more {rule.name} run(s): {extra * rule.cost} tokens now "
        f"+ {extra * TRIAL_QA_COST_PER_EXTRA_RUN} at Trial QA"
    )


def plan_next_rollout(runs: Iterable[RolloutRun]) -> RolloutDecision:
    """Decide the next rollout step from the runs recorded so far."""
    runs = list(runs)
    tallies = tally_runs(runs)

    unfair = sum(r.unfair for r in runs)
    if unfair:
        return RolloutDecision(
            action="stop",
            outcome="unfair",
            reason=f"{unfair} run(s) flagged the task as unfair or broken.",
            options=[
                "Read the flagged runs' evaluator notes: usually a test checks "
                "something the description never asks for. Fix and resubmit."
            ],
        )
    blocked = sum(r.env_blocked for r in runs)
    if blocked:
        return RolloutDecision(
            action="stop",
            outcome="env_blocked",
            reason=f"{blocked} run(s) were blocked by environment or verifier issues.",
            options=["Fix the Dockerfile or test harness and resubmit."],
        )
    cheats = sum(r.cheated for r in runs)
    if cheats > allowed_cheats(len(runs)):
        return RolloutDecision(
            action="stop",
            outcome="cheating",
            reason=(
                f"{cheats} run(s) cheated; the rate must stay below "
                f"{MAX_CHEAT_RATE:.0%} of {max(len(runs), minimum_total_runs())} runs."
            ),
            options=[
                "Close the shortcut the agents used (look at their workspace "
                "diffs) and resubmit."
            ],
        )

    for tally in tallies.values():
        if tally.too_easy:
            return RolloutDecision(
                action="stop",
                outcome="too_easy",
                reason=(
                    f"{tally.rule.name} passed {tally.passes}/{tally.runs}; at most "
                    f"{tally.rule.allowed_passes(tally.runs)} of "
                    f"{max(tally.runs, tally.rule.min_runs)} may pass "
                    f"({tally.rule.max_pass_rate:.0%})."
                ),
                options=["Make the task harder and resubmit."],
            )

    nova = tallies[NOVA.name]
    if STOP_ON_FIRST_NOVA_PASS and nova.runs == 1 and nova.passes == 1:
        return RolloutDecision(
            action="stop",
            outcome="too_easy",
            reason="Nova (the weakest agent) passed its first run.",
            options=[
                "Make the task harder and resubmit (recommended).",
                "Continue anyway: the rules allow 1 Nova pass in "
                f"{NOVA.min_runs}, but every remaining run must then fail.",
            ],
        )

    orion = tallies[ORION.name]
    bar = ORION.min_pass_avg_sequence_tokens
    if (
        orion.sequence_ok is False
        and orion.passes >= orion.rule.allowed_passes(orion.runs)
    ):
        return RolloutDecision(
            action="stop",
            outcome="short_sequence",
            reason=(
                f"Orion's solving runs average {orion.avg_pass_sequence:,.0f} tokens of "
                f"sequence length (needs ≥ {bar:,}) and no further Orion pass is allowed."
            ),
            options=["Make the task need more exploration and resubmit."],
        )

    # Walk the launch order; the first step with runs still owed is next.
    owed: dict[str, int] = {}
    for agent, count in ROLLOUT_ORDER:
        owed[agent] = owed.get(agent, 0) + count
        if tallies[agent].runs < owed[agent]:
            return RolloutDecision(
                action="run",
                agent=agent,
                count=owed[agent] - tallies[agent].runs,
                outcome="ok",
            )

    if orion.passes < ORION.min_passes:
        extra = ORION.min_runs
        return RolloutDecision(
            action="stop",
            outcome="unsolved",
            reason=f"Orion passed 0/{orion.runs}; at least 1 pass is required.",
            options=[
                _run_cost_line(ORION, extra)
                + f" (then 1–{ORION.allowed_passes(orion.runs + extra)} of "
                f"{orion.runs + extra} may pass).",
                "Look at the Orion failures: one ambiguous sentence or one unfair "
                "test is the usual cause. Fix and resubmit.",
            ],
        )
    if orion.sequence_ok is None:
        return RolloutDecision(
            action="stop",
            outcome="needs_sequence_check",
            reason=(
                "Orion passed, but a solving run's sequence length was not recorded. "
                f"Check the average is ≥ {bar:,} on Shipd."
            ),
            options=["Record the run again with its sequence length."],
        )

    return RolloutDecision(
        action="trial_qa",
        outcome="ok",
        reason="Every rollout rule is met.",
    )


def extra_runs(runs: Iterable[RolloutRun]) -> int:
    """Runs beyond each agent's minimum (each costs extra at Trial QA)."""
    tallies = tally_runs(runs)
    return sum(max(0, t.runs - t.rule.min_runs) for t in tallies.values())


def trial_qa_cost(runs: Iterable[RolloutRun]) -> int:
    return TRIAL_QA_COST + TRIAL_QA_COST_PER_EXTRA_RUN * extra_runs(runs)


def minimum_rollout_cost() -> int:
    return sum(rule.min_runs * rule.cost for rule in AGENT_RULES)


def minimum_attempt_cost() -> float:
    """Known Shipd token cost of one clean attempt (unpriced checks excluded)."""
    checks = sum(cost or 0 for _, cost in CHECK_STAGES)
    return checks + minimum_rollout_cost() + TRIAL_QA_COST


def tokens_spent_on_runs(runs: Iterable[RolloutRun]) -> int:
    return sum(rule_for(run.agent).cost for run in runs)


def format_tally(runs: Iterable[RolloutRun]) -> str:
    lines = []
    for tally in tally_runs(runs).values():
        rule = tally.rule
        line = (
            f"{rule.name:<6} {tally.passes}/{tally.runs} passed "
            f"(min {rule.min_runs} runs, ≤{rule.max_pass_rate:.0%}"
        )
        if rule.min_passes:
            line += f", ≥{rule.min_passes} pass"
        if rule.min_pass_avg_sequence_tokens:
            line += f", solves averaging ≥{rule.min_pass_avg_sequence_tokens:,} sequence"
        line += ")"
        if tally.avg_pass_sequence is not None:
            line += f"  avg solve sequence {tally.avg_pass_sequence:,.0f}"
        lines.append(line)
    return "\n".join(lines)
