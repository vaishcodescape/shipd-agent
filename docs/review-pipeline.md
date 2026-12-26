# Review pipeline

[← Back to README](../README.md)

How the reviewer turns a submission into a verdict, and what its evidence does and does not establish.

## Flow

```mermaid
flowchart LR
    A[Sign in and reserve] --> B[Quick Setup clone]
    B --> C[Docker and patch checks]
    C --> D[Deep Agents evidence collection]
    E[Existing platform results] --> D
    D --> I[Final scorer]
    I --> J[Auto Review prediction]
    J --> K[Rubric guards]
    K --> F[Structured review bundle]
    F --> G[Inspect locally]
    F --> H[Submit when enabled]
```

Deterministic checks run first and feed the LLM review. The review gathers repository evidence and produces a structured verdict. [Decision guards](#decision-guards) then account for failed phases, blocking findings and low band scores, so a positive LLM summary cannot wave away a known failure.

### Checks that don't use an LLM

| Phase | Check | Code |
| --- | --- | --- |
| 0 | Base commit, patch application, Docker build, base and new tests with and without the solution, repeats for flakiness | [`review_phases.py`](../shipd-agent/review/review_phases.py), [`docker_tests.py`](../shipd-agent/review/docker_tests.py) |
| 1 | Prompt length and estimated number of requirements | [`prompt_checks.py`](../shipd-agent/review/prompt_checks.py) |
| 2, 3 | Dockerfile, `test.sh` and test patch rules | [`harness_checks.py`](../shipd-agent/review/harness_checks.py) |
| 4 | Lines of code in the solution (a limit for Mars only) | [`loc.py`](../shipd-agent/review/loc.py), [`downgrade.py`](../shipd-agent/review/downgrade.py) |
| 5 | Agent-run counts, solve rates and sequence length, and false passes when a run's patch is on the page | [`agent_runs_checks.py`](../shipd-agent/review/agent_runs_checks.py), [`fp_check.py`](../shipd-agent/review/fp_check.py) |
| 6 | Repository eligibility, skipped when GitHub can't be reached | [`repo_checks.py`](../shipd-agent/review/repo_checks.py) |

A FAIL from one of these checks stays a FAIL. The LLM can add findings to it but can't overturn it.

## The rubric is the specification

The [review rubric](../shipd-rubric.md) defines what to inspect, how to rate it, what counts as evidence, and when to approve, request changes or reject. The pipeline follows it phase by phase:

| Phase | Human review habit | What the agent does |
| --- | --- | --- |
| 0 | Reproduce before judging | Checks the base commit, patch application, Docker setup, and test behavior before and after the solution |
| 1 | Understand the actual request | Assesses clarity, scope, repository fit, discoverability, and whether the prompt leaks the solution |
| 2 | Inspect the test harness | Reviews the Dockerfile and `test.sh`, including whether the intended base and new tests actually run |
| 3 | Challenge the tests | Looks for missing edge cases, brittle assertions, hidden requirements, and tests that reject valid alternative solutions |
| 4 | Review like a maintainer | Judges correctness against the problem, repository conventions, security, maintainability, and unnecessary changes |
| 5 | Investigate agent outcomes | Uses available run results and failure evidence to assess solvability and fairness; a pass rate alone is not enough |
| 6 | Make the overall judgment | Considers platform checks, related submissions, eligibility, and Mars/Olympus fit |
| Last | Read it as a whole | **Auto Review (prediction):** rereads the scored submission and flags parts that disagree, ahead of Shipd's own Auto Review |

The finalization model turns the collected evidence into **Problem / Tests / Solution scores (0–3)**, confidence levels, severity-tagged findings and concrete feedback. Every finding is expected to point to a file and line, test output, or log evidence. The rubric treats uncertainty as a reason to gather more evidence or request changes, and reserves rejection for extreme cases such as confirmed duplication or no credible fix path.

**Illustrative example (not a captured result).** A new test expects sorted output, but neither the prompt nor existing repository behavior requires sorting. A reviewer should identify a possible hidden requirement, cite the assertion and the relevant prompt text, and explain the fix. Under the rubric a confirmed, fixable fairness defect calls for `request_changes`, so the contributor gets a chance to repair it.

## Decision guards

After scoring, [`graph.py`](../shipd-agent/review/graph.py) applies fixed rules. They can only lower a verdict, never raise it.

**Scores.** A failed phase, or an open MAJOR or BLOCKER finding, caps the matching score at 1: phase 1 for Problem, phases 2 and 3 for Tests, phase 4 for Solution.

**Decision.** An `approve` becomes `request_changes` when any of these is true:

- a phase failed, including the Auto Review prediction
- any score is below 2
- a MAJOR or BLOCKER finding is still open
- for Olympus, the repository isn't eligible or the solvability check failed

The reasons are added to the summary and internal notes. The blocking findings are added to the feedback for the author, so the note always explains the decision.

## Deep Agents harness

Deep Agents is the primary review harness. The outer LangGraph workflow keeps ownership of Docker execution, deterministic rubric rules, final validation and submission.

**Budgets.** The reviewer can delegate substantial investigations to harness/tests and solution workers. All workers share one model-call budget and a private evidence ledger.

| Setting | Default | Meaning |
| --- | --- | --- |
| `REVIEW_MAX_TOOL_STEPS` | 15 | Model calls across the parent and its workers (the name is historical) |
| `REVIEW_COVERAGE_RECHECK_MAX_STEPS` | 6 | Extra calls a coverage recheck may use for missing phase reports |
| `REVIEW_MAX_TOTAL_TOKENS` | 200,000 | Stops new calls once provider-reported usage reaches the limit |

Two more calls are reserved for final scoring and its validation retry. Calls already running can overshoot the token limit, and missing usage is recorded explicitly. These are application-level limits; provider-internal HTTP retries follow the SDK policy.

**Tools and isolation.** Submission files are read through scoped, read-only tools. `read_submission_file` returns numbered pages, citation receipts, and a continuation line for large files. Deep Agents' built-in filesystem is separate, ephemeral scratch storage: it has no host shell, live browser, persistent memory or repository write access. Workers receive cached Shipd page data, never Playwright objects.

**Evidence.** Each phase report must cite successful reads of its required artifacts. Citation paths, excerpts and line ranges come from immutable read receipts. Later investigations may add evidence or escalate a phase to FAIL; accepted failures cannot be downgraded. Verified reports reach the final scorer without transcript clipping and are saved as `review_evidence` in the review bundle, next to model-call and token accounting in `review_usage`.

**When evidence is incomplete.** If structured evidence exceeds the final payload budget, the review is marked incomplete instead of slicing JSON or dropping citations. Missing required reports force `request_changes` with an explicit coverage note.

See the [integration validation report](deep-agents-validation.md) for tested behavior, coverage and sandbox limitations.

## Limits

This reproduces a review **process** with explicit criteria and inspectable reasoning. It does not establish that the agent matches expert human accuracy. Models can miss defects, misread intent or overstate confidence, and platform evidence can be incomplete. The provenance checks cover where a citation came from and which artifacts were read; whether the conclusion is right still depends on review quality.

Inspect the saved review and its cited evidence before relying on a verdict. A reproducible evaluation against expert-reviewed examples is a [proposed next step](roadmap.md).
