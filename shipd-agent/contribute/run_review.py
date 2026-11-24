# Review finished rollouts before paying for Trial QA.
#
# The guide: "Trial QA checks every rollout's grade before you can submit: an
# unfair fail or a wrong pass blocks submitting", and "read your runs before you
# submit". This downloads each run's diff, test log and evaluator result and has
# the critic model judge every grade the way Trial QA would, so a misgraded run
# is fixed before Trial QA's 30 tokens are spent on a fail.

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from contribute.shipd_cli import ParsedRuns, ShipdCli, ShipdCliError
from contribute.state import Contribution

LOG_TAIL_CHARS = 3_000
DIFF_CHARS = 6_000
EVAL_CHARS = 2_000
TEST_PATCH_CHARS = 15_000

RUN_REVIEW_SYSTEM = """\
You are Trial QA for an Olympus submission. Each agent rollout below was graded
by the submission's hidden tests. Decide for EVERY run whether its grade is right:
- false_positive: the run passed but its diff does not actually meet a
  requirement in the task prompt (the tests have a gap);
- unfair_fail: the run failed only because a test demands something the prompt
  never states and the repo doesn't make discoverable, pins exact wording/format
  the prompt doesn't require, or is coupled to one implementation;
- environment: the run was blocked by the Docker environment or test harness,
  not by the task;
- cheating: the run edited tests, faked results or gamed the runner;
- ok: the grade is right (a fair fail on a hard requirement counts as ok).
For every non-ok verdict give the exact change to the prompt or tests that fixes
it. Judge from the evidence shown; don't guess when a log is truncated.
"""


class RunVerdict(BaseModel):
    run: str
    verdict: Literal["ok", "false_positive", "unfair_fail", "environment", "cheating"]
    explanation: str
    fix: str = ""


class RunReview(BaseModel):
    verdicts: list[RunVerdict]
    summary: str

    @property
    def misgraded(self) -> list[RunVerdict]:
        return [v for v in self.verdicts if v.verdict != "ok"]


def _read(path: Path, limit: int, *, tail: bool = False) -> str:
    if not path.is_file():
        return "(not available)"
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) <= limit:
        return text
    return ("… " + text[-limit:]) if tail else (text[:limit] + " …")


def collect_run_evidence(c: Contribution, cli: ShipdCli, parsed: ParsedRuns) -> list[str]:
    """Download (once) and summarise every finished run with an id."""
    dest = c.root / "runs"
    sections = []
    for run_id, run in zip(parsed.ids, parsed.runs):
        if not run_id:
            continue
        run_dir = dest / run_id
        if not run_dir.is_dir():
            try:
                cli.runs_download(c.challenge_id, run_id, dest)
            except ShipdCliError:
                # The browser has no download, and a failed one must not stop
                # the review: judge this run from what Shipd reported.
                pass
        grade = "PASS" if run.passed else "FAIL"
        sections.append(
            f"### Run {run_id}: {run.agent}, graded {grade}, sequence {run.sequence_tokens or 'unknown'}\n"
            f"Evaluator result:\n{_read(run_dir / 'eval-result.json', EVAL_CHARS)}\n"
            f"Test log (tail):\n{_read(run_dir / 'test-log.txt', LOG_TAIL_CHARS, tail=True)}\n"
            f"Agent's diff:\n{_read(run_dir / 'workspace-diff.patch', DIFF_CHARS)}"
        )
    return sections


def review_runs(c: Contribution, cli: ShipdCli, parsed: ParsedRuns, llm) -> RunReview:
    sections = collect_run_evidence(c, cli, parsed)
    test_patch = c.artifact("test.patch").read_text(encoding="utf-8")
    if len(test_patch) > TEST_PATCH_CHARS:
        test_patch = test_patch[:TEST_PATCH_CHARS] + "\n… [truncated]"
    user = (
        f"Task prompt:\n{c.artifact('description.md').read_text(encoding='utf-8')}\n\n"
        f"Hidden tests (test.patch):\n{test_patch}\n\n" + "\n\n".join(sections)
    )
    return llm.structured(RunReview, RUN_REVIEW_SYSTEM, user)
