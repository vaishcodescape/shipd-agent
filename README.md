<div align="center">

# >- shipd-agent

**Review Shipd submissions with evidence, and author new ones that are tested before you publish.**

[![CI](https://github.com/vaishcodescape/shipd-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/vaishcodescape/shipd-agent/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/License-MIT-22c55e)](LICENSE)

[Quick start](#quick-start) · [What you get](#what-you-get) · [What a review checks](#what-a-review-checks) · [Contributor MCP](#contributor-mcp-server) · [Docs](#documentation)

</div>

shipd-agent is two tools for [Shipd](https://shipd.ai) quests that share one codebase:

| | Reviewer | Contributor MCP server |
| --- | --- | --- |
| **For** | Reviewers of Olympus and Mars submissions | Authors of Olympus submissions |
| **What it does** | Runs a submission's tests in Docker, reviews it against the [rubric](shipd-rubric.md) with an LLM, and saves feedback you can read before anything is posted | Prepares a workspace, checks your patches in Docker, and publishes a verified draft |
| **How you run it** | `./run.sh` in a terminal | From Codex, Claude Code or Cursor |
| **Start here** | [Quick start](#quick-start) | [Contributor MCP guide](docs/contributor-mcp.md) |

This is an independent community project, not an official Shipd or Datacurve product.

![Shipd terminal review preview showing workflow phases and a skipped submission step](docs/assets/terminal-review.svg)

*Offline preview with example statuses, not a live review.*

## Quick start

**You need**

- macOS or Linux (on Windows, use WSL), with Python 3.11+, Bash, Git and [ripgrep](https://github.com/BurntSushi/ripgrep) (`rg`)
- Docker, running
- A Shipd reviewer account, and an IMAP app password for the mailbox that receives its sign-in codes ([Gmail](https://myaccount.google.com/apppasswords))
- An API key for Anthropic, OpenAI, Google, DeepSeek, Moonshot, xAI or any OpenAI-compatible endpoint

**1. Install**

```bash
git clone https://github.com/vaishcodescape/shipd-agent.git
cd shipd-agent
./run.sh --setup
```

**2. Run one review without posting it**

```bash
./run.sh --once --no-submit --no-cleanup --headed
```

The first run asks for your LLM provider, models and API key, then your Shipd email and app password. It stores the API key and app password in your OS keychain (or a private file if there isn't one), and later runs don't ask again. To use a `.env` file instead, see [configuration](docs/configuration.md#shipd-sign-in).

**3. Read the result** in `reviews/pending-submit.json`. When you trust the output, let a run post its own feedback:

```bash
./run.sh --once --submit
```

You can also [post the review you just read](docs/configuration.md#post-a-saved-review) without running it again.

> [!WARNING]
> - **Every run is live.** It signs in, starts your Shipd clock, reserves a submission and calls your LLM provider, which bills you. `--no-submit` only stops the feedback from being posted.
> - **Quick Setup runs the submission's script on your machine**, with your user account and environment. Docker isolates the tests, not that script. Use a dedicated machine or VM for submissions you don't trust.
> - **Cleanup removes every Docker container and image created while the review runs**, including ones you create for other work. Pass `--no-cleanup` if you share the Docker host.

## What you get

Each review is saved as one JSON file. This shortened example is illustrative, not a real review:

```json
{
  "review_url": "https://shipd.ai/…",
  "quest": "olympus",
  "review": {
    "decision": "request_changes",
    "band_ratings": {
      "problem": { "score": 3, "confidence": "high", "reasoning": "" },
      "tests": { "score": 1, "confidence": "high", "reasoning": "One test checks an ordering the prompt never asks for." },
      "solution": { "score": 3, "confidence": "high", "reasoning": "" }
    },
    "findings": [
      {
        "phase": "3",
        "severity": "MAJOR",
        "finding": "Hidden requirement: sorted output",
        "evidence": "test.patch:42 compares an ordered list",
        "suggested_fix": "State the ordering in the prompt, or compare without order."
      }
    ],
    "contributor_feedback": "…"
  }
}
```

| Output | Location |
| --- | --- |
| Latest review, overwritten by the next one | `reviews/pending-submit.json` |
| Run log | `logs/run.log` |
| Screenshots when the Shipd form can't be filled | `logs/debug-submit/` |
| Cloned submissions, kept with `--no-cleanup` | `submissions/` |

## What a review checks

| Phase | Question | How |
| --- | --- | --- |
| 0 | Does it reproduce? | Base commit, patch application, Docker build, tests before and after the solution |
| 1 | Is the problem clear and fair? | Prompt length, requirement count, scope, solution leaks |
| 2 | Does the harness work? | Dockerfile and `test.sh` run the intended base and new tests |
| 3 | Are the tests fair? | Missing edge cases, brittle assertions, hidden requirements |
| 4 | Is the solution mergeable? | Correctness, repository conventions, security, scope |
| 5 | What do agent runs show? | Reads existing Nova, Vega and Orion results; never launches any |
| 6 | Does it fit the quest? | Platform checks, related submissions, repository eligibility |
| Last | Does it hold together? | Predicts Shipd's Auto Review by looking for parts that disagree |

The LLM scores Problem, Tests and Solution from 0 to 3. Fixed rules then limit the verdict: a failed phase, an open major finding or a band below 2 turns an approval into a request for changes, however favorable the LLM's summary is.

A verdict is evidence to check, not a guarantee of acceptance. The phase 5 rules can also lag behind Shipd's own; see the [known difference](docs/assessment-checks.md#agent-run-matrix).

## Common commands

```bash
./run.sh --help                            # every option
./run.sh --check                           # check the environment without running a review
./run.sh --status                          # session totals and batch progress
./run.sh --configure-llm                   # change provider, models or API key
./run.sh --once --no-submit --quest mars   # review a Mars submission
./run.sh --reviews 5 --submit              # five reviews in a row, posting each one
```

To resume an interrupted batch, rerun `./run.sh` with the same options. By default a batch also pauses for an hour after every five completed reviews; see [batch runs](docs/configuration.md#batch-runs).

To review a submission you already cloned, without the browser:

```bash
.venv/bin/python -m review.agent /path/to/submission \
  --quest olympus --output reviews/local-review.json
```

This still runs the Docker checks and calls the LLM, but it can't see Shipd's platform results.

<details>
<summary>Preview of <code>./run.sh --help</code></summary>

![Shipd CLI help showing setup, provider configuration, and run options](docs/assets/terminal-help.svg)

</details>

## Contributor MCP server

`./run.sh --setup` also installs `shipd-contributor-mcp`. Register it with your MCP client. For Claude Code:

```bash
claude mcp add --transport stdio --scope user shipd-contributor -- \
  /absolute/path/to/shipd-agent/.venv/bin/shipd-contributor-mcp \
  --workspace-root /absolute/path/to/shipd-agent/contributions
```

Then ask your client to call `contributor_doctor`, which shows the tools it can and can't find. From there the server helps you:

1. **Plan:** check that a repository is eligible and search upstream for overlapping work.
2. **Author:** write the description, tests and solution in separate checkouts pinned to one commit.
3. **Verify:** run the tests with and without the solution in offline Docker containers, three times each.
4. **Publish:** save the draft through Shipd's official CLI, once it has passed verification and an approving review.

The [Contributor MCP guide](docs/contributor-mcp.md) covers Codex and Cursor setup, every tool and the full workflow.

## Documentation

| Guide | Covers |
| --- | --- |
| [Configuration](docs/configuration.md) | Sign-in, providers and models, batches, environment variables, troubleshooting |
| [Review pipeline](docs/review-pipeline.md) | Phases, decision guards, budgets, evidence and limits |
| [Assessment checks](docs/assessment-checks.md) | Prompt and agent-run rules, with examples |
| [Contributor MCP](docs/contributor-mcp.md) | Client setup, tools, building and verifying a draft |
| [Olympus author checks](docs/olympus-author-checks.md) and [checklist](docs/olympus-submission-checklist.md) | Field notes from live drafts |
| [Roadmap](docs/roadmap.md) | Proposed improvements |

## Contributing

Bug reports, anonymized UI fixtures and clearer setup instructions are welcome. The [contribution guide](CONTRIBUTING.md) covers setup, tests and where each part of the code lives.

[Report a bug](https://github.com/vaishcodescape/shipd-agent/issues/new?template=bug_report.yml) · [Suggest an improvement](https://github.com/vaishcodescape/shipd-agent/issues/new?template=feature_request.yml) · [MIT license](LICENSE)
