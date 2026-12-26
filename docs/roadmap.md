# Proposed improvements

[← Back to README](../README.md)

These are contribution ideas, not shipped features or promised release dates. Prioritize changes that make the first successful review easier and failures easier to understand.

| Priority | Improvement | User benefit | Completion criterion |
| --- | --- | --- | --- |
| 1 | Offline sample submission and report | Try the workflow before configuring accounts | One documented command generates a labeled sample without network access |
| 1 | Current Olympus agent-run rules | Phase 5 verdicts match Shipd's guide | The [known difference](assessment-checks.md#agent-run-matrix) is resolved in the code, rubric and tests |
| 1 | Versioned assessment profiles | Understand which rules a report used | Every saved report identifies its rubric version and effective thresholds (today it records only a content hash and the agent line-up) |
| 2 | Immutable review history | Compare runs without copying the latest JSON | Each completed review has a unique artifact path |
| 2 | Batch-wide usage budgets | Control cumulative provider spend across reviews | Aggregate the existing per-review usage records and stop the batch at configured limits |
| 2 | Installable reviewer command | Launch the reviewer after package installation | A documented console command works outside the source checkout, as `shipd-contributor-mcp` already does |
| 3 | Fixture-based provider evaluation | Compare review quality with reproducible evidence | Public, synthetic fixtures and repeatable quality/cost measurements |

The current repository already includes deterministic checks, provider selection, saved batch progress, opt-in feedback submission, and the Contributor MCP server. Agent-run data without per-agent counts is already reported as SKIP, never as a pass. Start with the [contribution guide](../CONTRIBUTING.md) to build on them.
