# Olympus rollout criteria and token costs, plus the rollout planner that
# stops as soon as an outcome is decided.
#
# Source of truth is Shipd's own readiness criteria (`shipd problems view
# --json`, ids in parentheses below), checked 2026-11-21. Shipd changes these
# often — edit the constants when a new update lands; Shipd's live verdicts
# always win.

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


# Nova no longer counts towards readiness (no agentNovaPassRate criterion), so
# no Nova runs are launched; the rule only lets finished Nova runs be read.
NOVA = AgentRule(name="Nova", min_runs=0, max_pass_rate=1.0, min_passes=0, cost=8)
# agentCodenameCoverage: at least 4 completed runs on each of Orion and Vega.
# agentOrionPassRate: Orion solves it in at most 25% of runs.
# agentPassSequenceLength: every Orion solve is ≥ 256K tokens of sequence
# length; with no Orion solve, the shortest Orion run must be.
ORION = AgentRule(
    name="Orion",
    min_runs=4,
    max_pass_rate=0.25,
    min_passes=0,
    cost=16,
    min_pass_avg_sequence_tokens=256_000,
)
# Vega has no pass-rate cap; it only has to run 4 times.
VEGA = AgentRule(name="Vega", min_runs=4, max_pass_rate=1.0, min_passes=0, cost=10)

AGENT_RULES: tuple[AgentRule, ...] = (NOVA, ORION, VEGA)
# agentSolvable: Orion or Vega solves it in at least one run.
SOLVERS: tuple[str, ...] = (ORION.name, VEGA.name)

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
# checks view: trialQa.includedRuns / trialQa.minWorkingRuns.
TRIAL_QA_INCLUDED_RUNS = 12
TRIAL_QA_MIN_WORKING_RUNS = 8

# Order rollouts are launched in when they go one at a time (token saver):
# Orion first, because a second Orion solve or a short one ends the attempt.
# Without the token saver every owed run starts at once in one `runs start`.
ROLLOUT_ORDER: tuple[tuple[str, int], ...] = (
    ("Orion", ORION.min_runs),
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
    # Sequence lengths of every run that reported one, and how many did not.
    run_sequences: list[int] = field(default_factory=list)
    unknown_sequence_runs: int = 0

    @property
    def too_easy(self) -> bool:
        return self.passes > self.rule.allowed_passes(self.runs)

    @property
    def avg_pass_sequence(self) -> float | None:
        if not self.pass_sequences:
            return None
        return sum(self.pass_sequences) / len(self.pass_sequences)

    @property
    def short_pass(self) -> bool:
        """A solve below the sequence bar: it fails the rule for good."""
        bar = self.rule.min_pass_avg_sequence_tokens
        return bar is not None and any(seq < bar for seq in self.pass_sequences)

    @property
    def sequence_ok(self) -> bool | None:
        """Every solve clears the bar, or with no solve the shortest run does
        (None = a length that decides it was not reported)."""
        bar = self.rule.min_pass_avg_sequence_tokens
        if bar is None:
            return True
        if self.passes:
            if self.short_pass:
                return False
            return None if self.unknown_sequence_passes else True
        if self.run_sequences and min(self.run_sequences) < bar:
            return False
        if self.unknown_sequence_runs or not self.run_sequences:
            return None
        return True


def tally_runs(runs: Iterable[RolloutRun]) -> dict[str, AgentTally]:
    tallies = {rule.name: AgentTally(rule=rule) for rule in AGENT_RULES}
    for run in runs:
        tally = tallies[rule_for(run.agent).name]
        tally.runs += 1
        if run.sequence_tokens is None:
            tally.unknown_sequence_runs += 1
        else:
            tally.run_sequences.append(run.sequence_tokens)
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
    # Every run still owed, by agent (action == "run"), for one batched launch.
    mix: dict[str, int] = field(default_factory=dict)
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

    orion = tallies[ORION.name]
    bar = ORION.min_pass_avg_sequence_tokens
    if orion.short_pass:
        return RolloutDecision(
            action="stop",
            outcome="short_sequence",
            reason=(
                f"An Orion solve used {min(orion.pass_sequences):,} tokens of sequence "
                f"length; every Orion solve needs ≥ {bar:,}."
            ),
            options=["Make the task need more exploration and resubmit."],
        )

    owed = {
        agent: owed_runs - tallies[agent].runs
        for agent, owed_runs in _owed_by_agent().items()
        if tallies[agent].runs < owed_runs
    }
    if owed:
        # The next launch step in ROLLOUT_ORDER with runs still owed.
        agent = next(a for a, _ in ROLLOUT_ORDER if a in owed)
        return RolloutDecision(action="run", agent=agent, count=owed[agent], mix=owed, outcome="ok")

    if sum(tallies[name].passes for name in SOLVERS) < 1:
        extra = ORION.min_runs
        return RolloutDecision(
            action="stop",
            outcome="unsolved",
            reason=(
                f"Neither Orion ({orion.passes}/{orion.runs}) nor Vega "
                f"({tallies[VEGA.name].passes}/{tallies[VEGA.name].runs}) solved it; "
                "at least 1 solve is required."
            ),
            options=[
                _run_cost_line(VEGA, extra) + " (Vega has no pass-rate cap).",
                "Look at the failures: one ambiguous sentence or one unfair "
                "test is the usual cause. Fix and resubmit.",
            ],
        )
    if orion.sequence_ok is False:
        return RolloutDecision(
            action="stop",
            outcome="short_sequence",
            reason=(
                f"No Orion run solved it and the shortest Orion run used "
                f"{min(orion.run_sequences):,} tokens of sequence length (needs ≥ {bar:,})."
            ),
            options=["Make the task need more exploration and resubmit."],
        )
    if orion.sequence_ok is None:
        return RolloutDecision(
            action="stop",
            outcome="needs_sequence_check",
            reason=(
                "An Orion run's sequence length was not recorded. "
                f"Check Shipd's \"Long Orion runs\" criterion (≥ {bar:,})."
            ),
            options=["Record the run again with its sequence length."],
        )

    return RolloutDecision(
        action="trial_qa",
        outcome="ok",
        reason="Every rollout rule is met.",
    )


def _owed_by_agent() -> dict[str, int]:
    owed: dict[str, int] = {}
    for agent, count in ROLLOUT_ORDER:
        owed[agent] = owed.get(agent, 0) + count
    return owed


def extra_runs(runs: Iterable[RolloutRun]) -> int:
    """Runs beyond the ones Trial QA includes (each costs extra)."""
    return max(0, len(list(runs)) - TRIAL_QA_INCLUDED_RUNS)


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
        if not rule.min_runs and not tally.runs:
            continue  # Nova: not required, not run
        rules = [f"min {rule.min_runs} runs"]
        if rule.max_pass_rate < 1:
            rules.append(f"≤{rule.max_pass_rate:.0%}")
        if rule.min_pass_avg_sequence_tokens:
            rules.append(f"every solve ≥{rule.min_pass_avg_sequence_tokens:,} sequence")
        line = f"{rule.name:<6} {tally.passes}/{tally.runs} passed ({', '.join(rules)})"
        if tally.pass_sequences:
            line += f"  shortest solve {min(tally.pass_sequences):,}"
        lines.append(line)
    return "\n".join(lines)
