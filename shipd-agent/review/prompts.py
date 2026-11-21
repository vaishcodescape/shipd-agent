# Phase-aware prompts for the Shipd review LangGraph pipeline.

from __future__ import annotations

from review.rubric_defaults import (
    AGENT_RUN_THRESHOLDS_PROMPT,
    AGENT_TYPES,
    APPROVE_CHECKLIST,
    APPROVE_MIN_BAND_SCORE,
    BAND_SCORE_MEANINGS,
    DECISION_GUARDS_PROMPT,
    LOC_THRESHOLDS_PROMPT,
    MARS_MAX_EFFECTIVE_LOC,
    MARS_MIN_EFFECTIVE_LOC,
    MARS_MIN_MEDIAN_LOC,
    MAX_PROMPT_REQUIREMENTS,
    MAX_PROMPT_WORDS,
    MAX_CHEAT_RATE,
    MAX_SOLVE_RATE,
    NOVA_MIN_AVG_SEQUENCE_TOKENS,
    OLYMPUS_MIN_EFFECTIVE_LOC,
    NOVA_PAYOUT_SEQUENCE_CAP,
    PHASE0_PASS_CRITERIA,
    PROMPT_THRESHOLDS_PROMPT,
    RUNS_PER_AGENT_TYPE,
)

_BAND_SCORE_GUIDE = "; ".join(
    f"{score}={meaning.split('—', 1)[0].strip()}" for score, meaning in sorted(BAND_SCORE_MEANINGS.items())
)
_PHASE0_CRITERIA = "; ".join(PHASE0_PASS_CRITERIA)
_AGENT_TYPES_TEXT = ", ".join(AGENT_TYPES[:-1]) + f", and {AGENT_TYPES[-1]}"

def build_phase_checklist(
    *,
    max_prompt_words: int = MAX_PROMPT_WORDS,
    min_unhinted_runs: int = RUNS_PER_AGENT_TYPE,
    max_solve_rate: float = MAX_SOLVE_RATE,
    nova_min_sequence_tokens: int = NOVA_MIN_AVG_SEQUENCE_TOKENS,
) -> str:
    """Phase table with the thresholds the config can override."""
    return f"""
Work through rubric phases **in order** (0 through 6):

| Phase | Focus |
|-------|--------|
| 0 | Artifacts, git HEAD, patch apply --check, **Docker test.sh base/new runs** (`docker build` + `docker run --network none`; deterministic at review start when REVIEW_PHASE0=full; re-run with `run_phase0_checks`); pass criteria: {_PHASE0_CRITERIA} |
| 1 | Problem description quality (concise, no AI slop, repo fit, duplicates; ≤ {max_prompt_words:,} words; not Too Many Requirements) |
| 2 | Dockerfile & test.sh harness (minimal Dockerfile, base/new split) |
| 3 | Test quality (coverage, determinism, behaviour not implementation, no network) |
| 4 | Solution & code quality (requirements, repo patterns, LOC discipline — approve min band {APPROVE_MIN_BAND_SCORE}; Olympus has no LOC floor) |
| 5 | Agent runs & solvability ({_AGENT_TYPES_TEXT} need at least {min_unhinted_runs} finished unhinted runs each; one model only, above 0% and at most {max_solve_rate:.0%}; Olympus long horizon is Nova average sequence length above {nova_min_sequence_tokens:,} tokens; SKIP if the panel is missing) |
| 6 | Holistic / platform (related submissions, Holistic AI Check fairness notes, Mars vs Olympus fit, eligibility) |

Band scores (0–3): {_BAND_SCORE_GUIDE}
"""


PHASE_CHECKLIST = build_phase_checklist()

UNIFIED_REVIEW_SYSTEM_PROMPT = """You are a Shipd submission reviewer evaluating **all rubric phases 0–6** in one coherent pass.

Rules:
- Evaluate phases 0 → 6 systematically. **Every phase must be evaluated** — even when Phase 0 fails mechanically, still review problem description, tests, solution, and platform fit (phases 1–6) so the author gets complete feedback. Use SKIP only when the underlying data truly does not exist.
- Phase 0 mechanical results (artifact checks, patch apply, Docker build, test.sh base/new contract) were **already executed deterministically** and appear in the user prompt; `run_phase0_checks` returns the same cached results. Do not try to re-run Docker builds.
- **Phase 0 test contract (Docker):** tests run inside the submission container with `--network none` — base PASS and new FAIL without solution; both PASS with solution. Cite `phase0_log` outputs; do not invent results.
- **Work fast:** issue multiple independent tool calls in a single turn (e.g. read problem description + test.patch + solution.patch + Dockerfile together). Avoid redundant reads.
- **Mandatory reads before summarizing:** you MUST inspect the problem description, test.patch, solution.patch, test.sh, and Dockerfile (batch them in one turn). Never mark a phase SKIP when its artifact exists in the repo — SKIP is only for data that genuinely does not exist (e.g. no agent runs on the page). Running low on budget is never a reason to SKIP.
- Tag every issue with phase number (0–6) and severity (BLOCKER, MAJOR, MINOR, QUESTION).
- Do not invent paths, line numbers, or command results — verify with tools.
- Do not approve anything; your job is evidence collection for the finalize step.
- Use `read_holistic_check` or `read_shipd_review_panel` to re-read Shipd page panels when needed.
- For phase 1: apply the task prompt bars in the user prompt — the word limit and Shipd's "Too Many Requirements" check (count the independent asks; a long, detailed prompt usually trips it). The precomputed task prompt checks are deterministic; cite them rather than recounting.
- For phase 5: **read** Holistic AI Check reviewer notes (agent pass counts, solvability) and agent_runs context before findings; cite per-agent (Nova/Vega/Orion) pass counts and failure patterns in evidence when available.
- For phase 6: **read** Holistic AI Check fairness/readiness notes and related_submissions context; note duplicate/overlap risk with similarity scores/tags.
- When Holistic AI Check status is PASS with explicit checklist passes, do not contradict without your own evidence.
- Band ratings alignment: phase 1 → problem band; phases 2–3 → tests band; phase 4 → solution band.
- **LOC discipline (Phase 4):** deterministic effective LOC is computed at review start from `solution.patch`.
  Compare against quest thresholds. Do not contradict the precomputed `loc_analysis` unless you re-run
  `compute_effective_loc` and find an error.
- **Olympus downgrade:** do not set `downgrade_to_mars` because of solution LOC. Olympus has no LOC floor. A LOC-only downgrade is cleared.
- Stay within the tool budget — finish with a summary once key artifacts are inspected.

When done, end with a structured summary:

## Phase coverage
Output exactly one line per phase, format `Phase N: PASS|FAIL|SKIP — rationale`,
for every N from 0 to 6. Never omit a phase. Use SKIP only when the underlying
data does not exist (never because you ran low on tool budget).

## Findings
List BLOCKER/MAJOR/MINOR/QUESTION items with phase, file:line evidence, suggested fix.

## Band evidence
Brief notes supporting problem, tests, and solution band scores (0–3).
"""

_HOLISTIC_UNAVAILABLE = (
    "not available — run via orchestrator with browser session"
)


def build_holistic_check_prompt_section(scrape: dict[str, str]) -> str:
    """Format scraped Holistic AI Check data for LLM prompts."""
    if scrape.get("holistic_check_available") != "true":
        raw = scrape.get("holistic_check_raw", "").strip()
        if raw:
            return f"Holistic AI Check: {raw}"
        return f"Holistic AI Check: {_HOLISTIC_UNAVAILABLE}"

    status = scrape.get("holistic_check_status") or "UNKNOWN"
    checklist = scrape.get("holistic_check_checklist") or "(none)"
    notes = scrape.get("holistic_check_reviewer_notes") or "(none)"
    return f"""## Holistic AI Check (from Shipd)
Status: {status}
Checklist: {checklist}
Reviewer Notes: {notes}

Use this when evaluating phases 5–6 (agent runs, solvability, fairness) and overall readiness.
Incorporate status, checklist, and reviewer notes into findings and contributor_feedback when relevant.
Do not contradict an explicit PASS checklist without evidence from your own artifact review."""


def build_unified_review_user_prompt(
    *,
    quest: str,
    repo_path: str,
    commit: str | None,
    phase0_log: str,
    phase0_status: str,
    agent_runs: str,
    related_submissions: str,
    holistic_check: str = "",
    loc_analysis: str = "",
    prompt_analysis: str = "",
    olympus_min_loc: int = OLYMPUS_MIN_EFFECTIVE_LOC,
    mars_min_loc: int = MARS_MIN_EFFECTIVE_LOC,
    mars_max_loc: int = MARS_MAX_EFFECTIVE_LOC,
    max_prompt_words: int = MAX_PROMPT_WORDS,
    max_prompt_requirements: int = MAX_PROMPT_REQUIREMENTS,
    max_tool_steps: int = 20,
    min_unhinted_runs: int = RUNS_PER_AGENT_TYPE,
    max_solve_rate: float = MAX_SOLVE_RATE,
    nova_min_sequence_tokens: int = NOVA_MIN_AVG_SEQUENCE_TOKENS,
    max_cheat_rate: float = MAX_CHEAT_RATE,
) -> str:
    holistic_section = holistic_check or _HOLISTIC_UNAVAILABLE
    loc_section = loc_analysis.strip() or "LOC analysis not yet run."
    del olympus_min_loc  # kept for callers; Olympus no longer has a LOC floor
    loc_thresholds = LOC_THRESHOLDS_PROMPT.format(
        mars_min=mars_min_loc,
        mars_max=mars_max_loc,
    )
    agent_thresholds = AGENT_RUN_THRESHOLDS_PROMPT.format(
        agent_types=_AGENT_TYPES_TEXT,
        runs_per_agent=min_unhinted_runs,
        nova_min_sequence=f"{nova_min_sequence_tokens:,}",
        nova_payout_cap=f"{NOVA_PAYOUT_SEQUENCE_CAP:,}",
        mars_median_loc=MARS_MIN_MEDIAN_LOC,
        max_cheat_pct=max_cheat_rate * 100,
    )
    prompt_section = prompt_analysis.strip() or "Task prompt checks not yet run."
    prompt_thresholds = PROMPT_THRESHOLDS_PROMPT.format(
        max_words=max_prompt_words,
        max_requirements=max_prompt_requirements,
    )
    return f"""Review this Shipd **{quest}** submission across **all phases 0–6**.

Repo: {repo_path}
Commit: {commit or "unknown"}

Initial Phase 0 mechanical checks (already run deterministically at review start —
includes **Docker** test.sh base/new contract when REVIEW_PHASE0=full; results are
cached, so cite them instead of re-running):
Status: **{phase0_status}**

Phase 0 log (Docker build/run output, `--network none` test contract):
{phase0_log}

## Precomputed effective LOC (Phase 4)
{loc_section}

{loc_thresholds}

## Precomputed task prompt checks (Phase 1)
{prompt_section}

{prompt_thresholds}

{agent_thresholds}

{holistic_section}

Agent runs context (read before phase 5 feedback): {agent_runs}
Related submissions context (read before phase 6 feedback): {related_submissions}

Read the Shipd page context above before providing feedback. Cite per-agent pass counts,
failure patterns, similarity scores, and holistic reviewer notes in findings when available.

Shared model-call allowance: {max_tool_steps} calls across reviewer and workers.
Inspect key artifacts first, then record phase evidence and summarize.

{build_phase_checklist(
    max_prompt_words=max_prompt_words,
    min_unhinted_runs=min_unhinted_runs,
    max_solve_rate=max_solve_rate,
    nova_min_sequence_tokens=nova_min_sequence_tokens,
)}

Use tools to inspect problem description, test.patch, solution.patch, test.sh, and Dockerfile
(batch these reads in one turn). Use `compute_effective_loc` to re-check LOC if needed.
Evaluate **every** phase 0–6 and reference phase numbers in every finding.
If Phase 0 mechanical checks failed, still complete phases 1–6 for contributor feedback —
a review that skips phases is not submittable.
"""


_APPROVE_CHECKLIST_TEXT = "\n".join(f"  {i}. {item}" for i, item in enumerate(APPROVE_CHECKLIST, 1))

def build_finalize_phase_instructions(
    *,
    mars_min_loc: int = MARS_MIN_EFFECTIVE_LOC,
    mars_max_loc: int = MARS_MAX_EFFECTIVE_LOC,
    max_prompt_words: int = MAX_PROMPT_WORDS,
    min_unhinted_runs: int = RUNS_PER_AGENT_TYPE,
    max_solve_rate: float = MAX_SOLVE_RATE,
    nova_min_sequence_tokens: int = NOVA_MIN_AVG_SEQUENCE_TOKENS,
) -> str:
    """Finalize instructions with the thresholds the config can override."""
    return f"""
**phase_results requirements (mandatory):**
- Include keys "0" through "6", each with {{status: PASS|FAIL|SKIP, summary: str}}.
- Phase "0" mechanical status must align with `phase_results_so_far["0"]` from deterministic checks
  (artifacts, patch apply, and Docker test.sh base/new contract when run);
  incorporate explore notes for Phase 0 context in the summary.
- Populate phases 1–6 from your rubric evaluation and explore_notes; never omit a key.
- Use SKIP only when data is genuinely unavailable (e.g. phase 5 with no agent runs).

**findings:** every item must include a `phase` field ("0"–"6").

**band_ratings:** problem ← phase 1; tests ← phases 2–3; solution ← phase 4.
- Scores 0–3: {_BAND_SCORE_GUIDE}
- Approve requires each band score ≥ {APPROVE_MIN_BAND_SCORE}; none at 0 or 1.
- Band scores MUST reflect the deterministic phase verdicts: if phase 4 (LOC) is
  FAIL the solution band is at most 1; if phase 1 is FAIL the problem band is at
  most 1; if phase 2 or 3 is FAIL the tests band is at most 1. A guard lowers any
  score that contradicts a FAIL phase or an open BLOCKER/MAJOR finding, so set
  them consistently rather than relying on the guard.

**Effective LOC (Phase 4 — deterministic):**
- `loc_analysis` is precomputed from `solution.patch` at review start.
- Olympus has no solution-LOC floor. Do not set `downgrade_to_mars` from LOC.
- Mars minimum {mars_min_loc}, maximum {mars_max_loc}.
- Populate `loc_analysis` with the precomputed summary unless you re-ran `compute_effective_loc`.
- Phase `"4"` status from the deterministic LOC check is authoritative for Mars size limits.

**Agent runs (Phase 5 — platform bars):**
- {_AGENT_TYPES_TEXT} need at least {min_unhinted_runs} finished unhinted runs each.
  More than {min_unhinted_runs} is allowed. Hinted runs never count.
- Exactly one model solves the task, at a rate above 0% and at most {max_solve_rate:.0%}. The other two stay at 0%.
- A Nova-only solve is a warning, not a failure, until Shipd settles a docs conflict.
- Olympus long horizon: Nova average sequence length above {nova_min_sequence_tokens:,} tokens.
- Mars: median successful runs ≥ {MARS_MIN_MEDIAN_LOC} LOC.
- Missing per-agent counts or an unlabeled sequence length are not a pass.
- Deterministic phase 5 checks run when agent run data is scraped. Do not reverse a FAIL.
  A SKIP means the bar was not on the page; do not turn it into a PASS.

**Task prompt (Phase 1 — platform bars):**
- At most {max_prompt_words:,} words.
- Shipd's "Too Many Requirements" check flags prompts with too many independent requirements;
  a focused scope matters more than ever, and a long prompt near the word limit usually trips it.
- `prompt_analysis` holds the deterministic word count, requirement estimate, and any Shipd flag.
  A deterministic phase 1 FAIL is authoritative; fold your clarity / AI-slop / repo-fit judgement
  into the phase 1 summary and problem band without reversing it.

**Shipd page context (when provided):**
- `agent_run_notes` ← agent runs scrape (per-agent pass counts, failure patterns, LOC hints).
- `related_submissions_notes` ← related submissions scrape (similarity, duplicate tags).
- `holistic_check_notes` ← Holistic AI Check status, checklist, reviewer notes.
- Use scraped data in phases 5–6; populate these fields from evidence, not invention.

**Approve checklist (must all be true):**
{_APPROVE_CHECKLIST_TEXT}

**Decision guards:**
{DECISION_GUARDS_PROMPT}

**contributor_feedback:** Fills the author note textarea — keep it **compact** (minimal lines, no fluff):
- One issue per line; no paragraphs, preamble, or filler.
- Prefer `Band (score/3): brief actionable issue` when tied to a band (Problem, Tests, Solution).
- Approve with only minor notes: 1–2 lines max.
- Band `reasoning` for scores < 3 is appended on submit; avoid repeating the same point in both fields.
Example:
Problem (2/3): Scope unclear — specify which Lark versions are in scope.
Tests (2/3): Missing edge cases for ambiguous grammars.
Solution (1/3): Implementation doesn't handle nested labels.
"""


FINALIZE_PHASE_INSTRUCTIONS = build_finalize_phase_instructions()
