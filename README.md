<div align="center">

# >- shipd-agent

**From submission to evidence-backed review.**

Docker checks · rubric-guided reasoning · inspectable feedback · opt-in submission

[![CI](https://github.com/vaishcodescape/shipd-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/vaishcodescape/shipd-agent/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/License-MIT-22c55e)](LICENSE)

[Quick start](#quick-start) · [What a review checks](#what-a-review-checks) · [Contributor MCP](#contributor-mcp-server) · [Docs](#documentation)

</div>

shipd-agent is two tools for [Shipd](https://shipd.ai) quests:

- **Reviewer** (`./run.sh`): reserves a submission, runs its Docker checks, reviews it against the rubric with an LLM, and saves structured feedback you can inspect before anything is posted.
- **Contributor MCP server** (`shipd-contributor-mcp`): helps you author and locally verify an Olympus draft from Codex, Claude Code or Cursor.

Independent community project. Not an official Shipd or Datacurve product.

![Shipd terminal review preview showing workflow phases and an opt-out submission step](docs/assets/terminal-review.svg)

*Offline preview with example statuses, not a live review.*

## Quick start

**You need:** Python 3.11+, Bash, Git, ripgrep (`rg`), a running Docker daemon, a Shipd reviewer account, an IMAP app password for its verification mailbox, and an API key for a supported LLM provider. macOS and Linux are supported; on Windows use WSL.

```bash
git clone https://github.com/vaishcodescape/shipd-agent.git
cd shipd-agent
./run.sh --setup              # virtualenv, dependencies, Playwright Chromium
cp .env.example .env          # then set AUTH_EMAIL and AUTH_PASSWORD
./run.sh --configure-llm      # provider, models, API key (stored in the OS keychain)
./run.sh --check              # confirm the environment is ready
```

`AUTH_PASSWORD` is your mailbox's **IMAP app password**. The agent uses it to read the Shipd sign-in code.

Run one review without posting anything:

```bash
./run.sh --once --no-submit --no-cleanup --headed
```

Then open `reviews/pending-submit.json` to read the decision, band ratings, findings and evidence. When you trust the result, allow posting:

```bash
./run.sh --once --submit
```

> [!IMPORTANT]
> - Every run is **live**: it signs in, clocks in, reserves a submission and calls your LLM provider. `--no-submit` only stops the feedback from being posted.
> - Quick Setup runs the submission's shell script **on your machine**. Docker isolates the tests, not that script. Use a dedicated environment for submissions you do not trust.
> - `--submit` starts a new review run. It does not upload a JSON file you inspected earlier.

## What a review checks

| Phase | Question | How |
| --- | --- | --- |
| 0 | Does it reproduce? | Base commit, patch application, Docker build, tests before and after the solution |
| 1 | Is the problem clear and fair? | Prompt length, requirement count, scope, solution leaks |
| 2 | Does the harness work? | Dockerfile and `test.sh` run the intended base and new tests |
| 3 | Are the tests fair? | Missing edge cases, brittle assertions, hidden requirements |
| 4 | Is the solution mergeable? | Correctness, repository conventions, security, scope |
| 5 | What do agent runs show? | Existing Nova, Vega and Orion results; nothing is launched |
| 6 | Overall | Platform checks, related submissions, eligibility |
| Last | Does it hold together? | An Auto Review prediction flags parts that disagree |

The output is a Problem / Tests / Solution score (0–3) with findings that cite a file, test output or log. Deterministic guards then cap the verdict, so a failed check cannot be approved by a favorable LLM summary.

A verdict is evidence to inspect, not a guarantee of acceptance. Details: [review pipeline](docs/review-pipeline.md) · [assessment checks](docs/assessment-checks.md) · [rubric](shipd-rubric.md).

## Where results go

| Output | Location |
| --- | --- |
| Latest review bundle (overwritten by the next review) | `reviews/pending-submit.json` |
| Run log | `logs/run.log` |
| Batch resume state | `logs/watch-batch.json` |
| Form failure screenshots | `logs/debug-submit/` |
| Cloned submissions (kept with `--no-cleanup`) | `submissions/` |

## Common commands

```bash
./run.sh --help                            # every option
./run.sh --status                          # session summary and batch progress
./run.sh --once --quest mars --no-submit   # review a Mars submission
./run.sh --once --no-submit --provider openai
./run.sh --reviews 5 --submit              # five reviews, posting enabled
./run.sh --configure-llm                   # change provider, models or key
```

<details>
<summary>Preview of <code>./run.sh --help</code></summary>

![Shipd CLI help showing setup, provider configuration, and run options](docs/assets/terminal-help.svg)

</details>

Supported providers: Anthropic, OpenAI, Google, DeepSeek, Moonshot, xAI, or any OpenAI-compatible endpoint. See [configuration](docs/configuration.md).

To review a submission you already cloned, without the browser:

```bash
.venv/bin/python -m review.agent /path/to/submission \
  --quest olympus --output reviews/local-review.json
```

This still runs Docker checks and calls the LLM, but has no platform evidence. Add `--dry-run` to skip the LLM calls.

## Contributor MCP server

`./run.sh --setup` also installs `shipd-contributor-mcp`. Register it with your MCP client, for example Claude Code:

```bash
claude mcp add --transport stdio --scope user shipd-contributor -- \
  /absolute/path/to/shipd-agent/.venv/bin/shipd-contributor-mcp \
  --workspace-root /absolute/path/to/shipd-agent/contributions
```

It then gives the client tools to pick an eligible repository, write the description, tests and solution in separate checkouts, capture them as patches, run the base/new test matrix in Docker, record a rubric review, and publish the draft through Shipd's official CLI.

Setup for Codex and Cursor, the tool list and the full workflow: [Contributor MCP guide](docs/contributor-mcp.md).

## Documentation

| Guide | Covers |
| --- | --- |
| [Configuration](docs/configuration.md) | Providers, models, API keys, environment variables, troubleshooting |
| [Review pipeline](docs/review-pipeline.md) | Phases, the Deep Agents harness, budgets, evidence, limits |
| [Assessment checks](docs/assessment-checks.md) | Prompt, agent-run and long-horizon rules, with examples |
| [Contributor MCP](docs/contributor-mcp.md) | Client setup, tools, building and verifying a draft |
| [Olympus author checks](docs/olympus-author-checks.md) · [checklist](docs/olympus-submission-checklist.md) | Field notes from live drafts |
| [Roadmap](docs/roadmap.md) | Proposed improvements |

## Contributing

Bug reports, anonymized UI fixtures and clearer setup instructions are welcome. The [contribution guide](CONTRIBUTING.md) covers setup, tests and where each part of the code lives.

[Report a bug](https://github.com/vaishcodescape/shipd-agent/issues/new?template=bug_report.yml) · [Suggest an improvement](https://github.com/vaishcodescape/shipd-agent/issues/new?template=feature_request.yml) · [MIT license](LICENSE)
