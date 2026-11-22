<div align="center">

# >- shipd-agent

**From submission to evidence-backed review.**

A code agent for Shipd quests .<br>
Docker checks · rubric-guided reasoning · inspectable feedback · opt-in submission

[![CI](https://github.com/vaishcodescape/shipd-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/vaishcodescape/shipd-agent/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/License-MIT-22c55e)](LICENSE)

[Get started](#get-started) · [Terminal preview](#terminal-preview) · [Review approach](#how-it-models-a-human-quality-review) · [Contribute](CONTRIBUTING.md)

</div>

Reviewing a submission means moving between setup scripts, test failures, patches, agent results, and a detailed rubric. **shipd-agent brings those steps into one workflow**, then saves structured feedback you can inspect before posting.

Built for Shipd reviewers with access to the review queue, and developers who want to study or extend a LangGraph + Deep Agents review pipeline. Independent community project; not an official Shipd or Datacurve product.

## Why use it?

| Capability | What it gives you |
| --- | --- |
| **Check before reasoning** | Docker builds, patch checks, and the base/new/solution test contract before the LLM review |
| **Review against a rubric** | Problem, Tests, and Solution ratings with findings, evidence, and suggested fixes |
| **Choose your provider** | Anthropic, OpenAI, Google, DeepSeek, Moonshot, xAI, or an OpenAI-compatible endpoint |
| **Inspect before posting** | A JSON review bundle; feedback submission is off by default |
| **Keep track of batches** | Saved progress, cooldowns, and session statistics |
| **Adapt the workflow** | Separate modules for browser sessions, deterministic checks, reasoning, and submission |

## Terminal preview

![Shipd terminal review preview showing workflow phases and an opt-out submission step](docs/assets/terminal-review.svg)

*Offline preview rendered by the actual CLI UI functions with example statuses. It does not represent a live review or a benchmark.*

<details>
<summary><strong>See the command-line help</strong></summary>

![Shipd CLI help showing setup, provider configuration, and run options](docs/assets/terminal-help.svg)

*Captured from `./run.sh --help`. Regenerate both images with the [preview script](scripts/render_terminal_previews.py).*

</details>

## Get started

You’ll need **Python 3.11+**, Bash, Git, ripgrep (`rg`), a running Docker daemon, a Shipd reviewer account, an IMAP app password for its verification mailbox, and an API key for a supported LLM provider. The shell launcher targets macOS/Linux; Windows users need a Bash environment such as WSL. CI is configured for Python 3.11 and 3.14 on Linux.

**1. Install from source**

```bash
git clone https://github.com/vaishcodescape/shipd-agent.git
cd shipd-agent
./run.sh --setup
cp .env.example .env
```

Edit `.env`: set `AUTH_EMAIL` and `AUTH_PASSWORD`. The password is your mailbox’s **IMAP app password**, used to retrieve the Shipd sign-in code. Keep quoted passwords quoted.

**2. Choose a provider and check your environment**

```bash
./run.sh --configure-llm
./run.sh --check
```

The setup wizard asks for exploration and finalization models, then stores your API key in the OS keychain (with a restricted local file fallback). See [configuration and troubleshooting](docs/configuration.md).

**3. Run one review and keep the evidence**

```bash
./run.sh --once --no-submit --no-cleanup --headed
```

This is a **live workflow**: it signs in, clocks in, reserves or continues a submission, executes Quick Setup, runs Docker checks, and calls your LLM provider. `--no-submit` prevents posting review feedback; it is not an offline mode. `--no-cleanup` keeps the clone and Docker artifacts for inspection.

Quick Setup executes the submission’s shell script on your machine. Use a dedicated development environment for submissions you do not trust; Docker test execution does not isolate the setup script itself.

**4. Inspect the result**

Open `reviews/pending-submit.json` for the latest completed review bundle. Look at the decision, phase results, band ratings, evidence, and contributor feedback. This file is overwritten by the next saved review; copy it if you want to keep a history.

```bash
./run.sh --status
```

When ready to enable posting for a live review:

```bash
./run.sh --once --submit
```

This starts a workflow run; it does not simply upload the JSON you inspected.

## Assessment checks

The code includes the criteria reported in community assessment feedback:

| Check | Implemented behavior |
| --- | --- |
| **Prompt length** | Flags explicit task-prompt files over **1,000 words** |
| **Too Many Requirements** | Reads the platform flag and estimates independent requirements locally |
| **Agent runs** | At least **4 finished unhinted runs** each for Nova, Vega, and Orion. More is allowed. Hinted runs do not count |
| **Passing runs** | **One model only**, above 0% and at most **25%**. The other two stay at 0%. A Nova-only solve is a warning |
| **Long horizon** | Olympus: Nova average **sequence length above 400,000** tokens. There is no solution-LOC floor |
| **Auto Review (prediction)** | Last stage: one model call reads the whole draft review and flags places where the prompt, tests, solution, and runs disagree. A concrete MAJOR blocks approve. Labeled a prediction, not Shipd's verdict |

The requirement-count threshold defaults to 10 and is a **local heuristic**, not a published Shipd threshold. Existing run results are read without clicking evaluation controls. The agent does not launch Nova, Vega, or Orion runs.

Missing data and an aggregate-only run summary have limitations: see the [criteria guide](docs/assessment-checks.md) before treating a PASS as complete verification. Assessment rules can change; this repository’s checks are not a guarantee of acceptance.

## How it models a human quality review

A good reviewer does more than check whether tests are green. They ask whether the problem is clear, the tests are fair, the solution fits the repository, and the evidence supports the verdict. The supplied [review rubric](shipd-rubric.md) makes that process explicit enough for an AI agent to follow.

**The rubric is the review specification.** It defines what to inspect, how to rate it, what counts as evidence, and when to approve, request changes, or reject. shipd-agent combines that specification with repository tools and deterministic checks:

| Human review habit | How the agent follows it |
| --- | --- |
| **Reproduce before judging** | **Phase 0:** checks the base commit, patch application, Docker setup, and test behavior before and after the solution |
| **Understand the actual request** | **Phase 1:** assesses clarity, scope, repository fit, discoverability, and whether the prompt leaks the solution |
| **Inspect the test harness** | **Phase 2:** reviews Dockerfile and `test.sh`, including whether the intended base and new tests actually run |
| **Challenge the tests** | **Phase 3:** looks for missing edge cases, brittle assertions, hidden requirements, and tests that reject valid alternative solutions |
| **Review like a maintainer** | **Phase 4:** judges correctness against the problem, repository conventions, security, maintainability, and unnecessary changes |
| **Investigate agent outcomes** | **Phase 5:** uses available run results and failure evidence to assess solvability and fairness; a pass rate alone is insufficient |
| **Make the overall judgment** | **Phase 6:** considers platform checks, related submissions, eligibility, and Mars/Olympus fit using available evidence |
| **Read it as a whole** | **Auto Review (prediction):** after scoring, rereads the submission together and flags parts that disagree, ahead of Shipd's own Auto Review |

The Deep Agents reviewer can read numbered source pages, search the repository, inspect patches, and delegate focused investigations. Each phase records structured evidence against successful read receipts. A bounded coverage recheck targets missing phase reports. The finalization model turns that evidence into **Problem / Tests / Solution scores (0–3)**, confidence levels, severity-tagged findings, and concrete feedback. Deterministic decision guards then constrain the result so known failures cannot be waved away by a positive LLM summary.

**Example of the intended reasoning:** a new test expects sorted output, but neither the prompt nor existing repository behavior requires sorting. A reviewer should identify a possible hidden requirement, cite the assertion and relevant prompt text, and explain the fix. Under the rubric, a confirmed, fixable fairness defect calls for `request_changes`; the contributor should get a chance to repair it. This is an illustrative example, not a captured review result.

Every finding is expected to point to a file/line, test output, or log evidence. The rubric treats uncertainty as a reason to gather more evidence or request changes, and reserves rejection for extreme cases such as confirmed duplication or no credible fix path.

This reproduces a **review process**, with explicit criteria and inspectable reasoning. It does not establish that the agent matches expert human accuracy: models can miss defects, misread intent, or overstate confidence, and platform evidence can be incomplete. Inspect the saved review and its cited evidence before relying on the verdict. A reproducible evaluation against expert-reviewed examples is a [proposed next step](docs/roadmap.md).

## How it works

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

The review pipeline covers phases 0–6 of the [bundled rubric](shipd-rubric.md). Deterministic checks feed into the LLM review, which gathers repository evidence and produces a structured verdict. Approval guards account for failed phases, blocking findings, and low band scores.

| Output | Where to find it |
| --- | --- |
| Latest completed review and submission context | `reviews/pending-submit.json` |
| Run log | `logs/run.log` by default |
| Batch resume state | `logs/watch-batch.json` |
| Form failure screenshots and diagnostics | `logs/debug-submit/` |
| Cloned submissions | `submissions/` (keep with `--no-cleanup`) |

## Deep Agents review harness

Deep Agents is the primary review harness. The outer LangGraph workflow keeps ownership of Docker execution, deterministic rubric rules, final validation, and submission. Rerun `./run.sh --setup` after upgrading to install the pinned harness and compatible LangChain packages. Python 3.11 is the minimum supported version (3.14 recommended).

The reviewer can delegate substantial investigations to harness/tests and solution workers. All workers share one model-call budget and a private evidence ledger. `REVIEW_MAX_TOOL_STEPS` retains its old name but now counts model calls across the parent and workers (default 15); a coverage recheck can use up to `REVIEW_COVERAGE_RECHECK_MAX_STEPS` more (default 6), with two additional calls reserved for final scoring and its validation retry. `REVIEW_MAX_TOTAL_TOKENS` (default 200,000) stops new calls once provider-reported usage reaches the limit; already running calls can overshoot, and missing usage is recorded explicitly. These are application-level limits; provider-internal HTTP retries follow the SDK policy.

Submission files are accessed through scoped, read-only tools. `read_submission_file` returns numbered pages, citation receipts, and a continuation line for large files. Deep Agents' built-in filesystem is separate, ephemeral scratch storage: it has no host shell, live browser, persistent memory, or repository write access. Workers receive cached Shipd page data rather than Playwright objects.

Each phase report must cite successful reads of its required artifacts. Citation paths, excerpts, and line ranges come from immutable read receipts. Later investigations may add evidence or escalate a phase to FAIL, while retaining all existing citations and findings; accepted failures cannot be downgraded. This checks provenance and artifact coverage; semantic correctness still depends on review quality. Verified reports and excerpts reach the final scorer without transcript clipping and are saved as `review_evidence` in the review bundle, alongside model-call/token accounting in `review_usage`. If structured evidence exceeds the configured final payload budget, the review is marked incomplete instead of slicing JSON or dropping citations. Missing required reports force `request_changes` with an explicit coverage note, preserving the existing submission policy.

See the [integration validation report](docs/deep-agents-validation.md) for tested behavior, coverage, and sandbox limitations.

## Contributor mode

Builds Olympus submissions and drives them through Shipd. A bare `./run.sh` on a terminal asks whether you are reviewing or contributing. Any other flag keeps the reviewer default, so existing scripts and cron jobs are unchanged.

The first contributor run asks how to work on Shipd and saves the answer as `SHIPD_BACKEND` in `.env` (`--backend browser|cli` overrides it for one run):

- **Browser** (default, every tier): a headless Chromium fills the challenge page itself. It types the fields, sets Language/Category, pastes the Dockerfile and patches into the editors, and clicks Run Checks, Build Image, the quality steps, Run Rollouts, Trial QA and Submit, confirming each dialog. It reads Shipd's answers from the page's own data, so a refused click (not enough tokens, a failed prerequisite) stops without being counted as spent. Sign-in is headless with `AUTH_EMAIL` and `AUTH_PASSWORD` (an IMAP app password, as for reviewer mode); without them, `login` opens a window once and the session is reused. Connecting GitHub for the Scope Gate is a one-time approval on GitHub: the run offers a window for it (or `connect-github <draft>`).
- **Shipd CLI**: the official [Shipd CLI](https://www.npmjs.com/package/@shipd-ai/cli), for tiers with CLI access.

```bash
./run.sh --mode contributor                               # asks how many submissions, then runs everything unattended (submits too)
./run.sh --mode contributor login                         # browser: sign in once (headless with AUTH_EMAIL/AUTH_PASSWORD)
./run.sh --mode contributor check-page <draft>            # browser: find every field and button, open each dialog, confirm nothing
./run.sh --mode contributor connect-github <draft>        # browser: approve GitHub for the Scope Gate (one time)
./run.sh --mode contributor doctor                        # Shipd sign-in, gh and Docker ready?
./run.sh --mode contributor discover                      # rank repos deep enough for Olympus difficulty
./run.sh --mode contributor new owner/repo                # blocklist + eligibility, clone at HEAD
./run.sh --mode contributor create <id>                   # agents write the content, then self-check it
./run.sh --mode contributor gates <id>                    # free local prechecks + Docker test runs
./run.sh --mode contributor run <id> --auto               # auto mode within one attempt's budget, resumable
./run.sh --mode contributor batch --auto                  # asks how many submissions today, runs them in parallel
```

For an unattended run from another agent or script, provide the count and both
automation flags. The workflow runs the creation agents, validates their
patches, and follows Shipd's readiness checks and submission verification.

```bash
./run.sh --mode contributor batch --count 1 --auto --auto-submit
```

Only **TypeScript and Python** repos are used (GitHub's primary language): their images build and their tests start in seconds under amd64 emulation. Other languages are rejected by `check-repo`, skipped by discovery, and unfinished contributions in them are not resumed.

`create` writes the content with LLM agents on the review LLM provider. Each agent runs in its own short conversation with a step budget and a share of a **30-minute** wall-clock budget for the whole submission (`CONTRIB_CREATE_MINUTES`). The budget is a target, not a cliff: every agent gets its full share, Docker builds and gate runs are never cut short by it, and fix rounds may run up to 20 minutes past it (`CONTRIB_OVERTIME_MINUTES`) rather than drop a submission whose solution and tests exist. A failed model call (rate limit, overload, timeout) is retried inside the agent with its conversation kept, an agent is told to wrap up when its last model calls or seconds come, and an agent that ended without its file (no solution change, no `test.sh`) is run once more:

1. Ideas, checked for duplicates against the repo's PRs and issues with `gh` (a scout that comes back with none is run once more). You pick one, or `--auto` takes the top-ranked idea.
2. The Dockerfile.
3. The task prompt, written while the Dockerfile agent works.
4. The solution. This agent can't touch test files.
5. The tests and `test.sh`. This agent can't touch solution files.
6. The patches, split by which phase changed which files.
7. The local gates and a Trial-QA-style critic (untested requirements, unfair tests, prescriptive prompts), run side by side, with fix rounds. A fix round shares the overtime too (up to 10 minutes and 30 model calls each, `CONTRIB_FIX_MAX_STEPS`), and the critic is shown what it asked for last round, so it checks the repair instead of starting a new list. A round that leaves checks failing which passed before it, or that deletes `test.sh` or the solution, is undone: the run goes on from the content that passed.
8. `approach.md` and `environment.md`, so every field of the Shipd editor is filled. `task.json` also gets `category`: one of the editor's labels, `Feature Request` (default), `Bugfix` or `Refactor` (`CONTRIB_CATEGORY`; older labels such as `Feature` or `Bug Fix` are converted, also in contributions saved earlier). The Olympus editor has no Difficulty field, so `difficulty` is sent only when `CONTRIB_DIFFICULTY` is set.

Agent commands run inside one long-lived dev container per contribution (`docker exec`), with `--network none` and the repo mounted read-only. Only files changed since the clean commit are synced into `/app`. The gate runs `test.sh` in fresh containers. Docker builds, gate containers, and agent commands share two concurrent Docker slots across the batch by default (`SHIPD_GATE_PARALLEL`). Progress is saved per phase in `notes.json`. You can also write the seven content files in `artifacts/` yourself and skip `create`.

Docker builds report progress while running. The local gate checks all four base/new combinations once before starting flakiness repeats. During creation an image build and a gate run always get at least 15 minutes, whatever is left of the creation budget. Standalone local gates have a 30-minute Docker budget. Timed-out attempts can resume with their saved artifacts and any completed image build.

`batch --auto` uses two contribution workers by default (`--parallel`). If a repo fails eligibility, cloning, content creation, or local validation before reaching Shipd, its worker can try up to two replacement repos (`--repo-retries`, set to `0` to disable). Discovery looks for unused repos as needed. Supply spare repos in `--repos` to limit selection to your list. Replacements share the original batch budget and target. A repo dropped because no idea reached the bar cost one scouting pass, so it does not use up a retry (up to four such free replacements per slot). Failed work stays on disk for a manual retry with `create <id>`. Existing Shipd drafts stay attached to their contributions and can be resumed by ID.

Empty drafts already on the account are filled before a new one is created: `run <id> --draft <id or page URL>` fills that draft, `batch --drafts a,b` fills those first, and `batch` also reuses the unarchived "Untitled problem draft"s the page's Create button leaves behind (`SHIPD_REUSE_DRAFTS=0` turns that off). A draft that has any content is never touched.

`discover` finds work on GitHub that can reach the difficulty bar, using GitHub API calls only (no LLM tokens):

- It searches each allowed language for repos with permissive licenses, active in the last year, with 500–60,000 stars. The most-used repos make it harder to pass the duplicate check.
- It measures each repo's depth from its file tree: source files, packages, subsystems and test suite. Thin repos are rejected.
- It lists open feature requests that no PR in **any** state references and maintainers haven't declined. It skips work that can't be graded offline in one container (platforms, VMs, GPUs, UI, CI, performance).
- Ideation gets these requests as seeds and is calibrated against the guide's accepted example. Each idea's difficulty is checked against the real clone: its paths must exist, it must cross several areas and touch enough files.
- In auto mode, ideas below difficulty 4/5 are never built (`CONTRIB_MIN_DIFFICULTY`). `batch` picks discovered repos itself when you don't name any.

To get accepted on the first try, `run` downloads every finished rollout and reviews its grade the way Trial QA does (wrong passes, unfair fails, environment blocks, cheating) **before** paying for Trial QA. It stops with the fixes if any run looks misgraded.

After submitting, `run` follows the challenge. An accepted challenge is marked accepted. If it was reverted or changes were requested, the reviewer's feedback is turned into fixes, self-checked, pushed (stale runs are expected here) and taken through the pipeline again. `revise <id> --feedback-file notes.txt` does the same with notes you got elsewhere. `batch` checks submitted contributions first and puts returned ones at the front of the queue.

`run` re-reads Shipd's readiness criteria and takes the next step through local gates, draft readback, prechecks, image build, Scope Gate, quality checks, rollouts, Trial QA, and submission. Everything goes through the Shipd CLI: `problems create|push -d artifacts/` fills every editor field, `checks wait` is repeated until the jobs finish (the CLI reports its own timeout as exit 1), each verdict is read back with `checks view` / `image status` / `runs list`, and `problems submit` runs only once Shipd reports `canSubmit`. It confirms that Shipd saved the same required fields before paying for anything. In auto mode one failed check per run (prechecks, quality checks, image build, rebuild check) is repaired from Shipd's own findings and checked again. Scope Gate needs a GitHub account connected on the Shipd page; `SHIPD_USE_GENERAL_TOKENS=1` charges general tokens instead of revision tokens. If Shipd starts asynchronous verification, the contribution remains in `verifying` until Shipd confirms submission. The command can resume that verification by ID. `status <id>` shows the last recorded blocker.

Rollouts follow Shipd's live criteria (2026-11-21): 4 Orion + 4 Vega runs, Orion solving at most 25%, Orion or Vega solving at least once, every Orion solve ≥256K sequence length (or the shortest Orion run, when Orion never solves). Nova runs are no longer required. By default all 8 runs start in one `runs start --mix "Orion:4,Vega:4"`, so the rollouts take one run's time; `--token-saver` launches them one at a time instead, which saves the unlaunched runs on an early stop but takes about 8 times longer.

Spend guards:

- **Local gates first.** The guide's precheck rules and the base/new test contract (repeated to catch flaky tests) run in Docker before anything is pushed.
- **No paying twice.** The same check is never paid for twice on unchanged content.
- **No accidental stale rollouts.** Content is never pushed while runs are in flight, and auto mode never pushes an edit that would make finished rollouts stale.
- **Budgets.** Auto mode stops at `--token-budget`, which defaults to one clean attempt (169 tokens: prechecks 0.5, Scope Gate 4, image build 0.5, quality checks 30, rollouts 104, Trial QA 30). `batch` shares a single budget across all its parallel workers. A default budget grows by what an automatic repair has to check again (at most 35 tokens); a budget you name is never raised.

Submitting is irreversible, so commands ask before each submit unless you pass `--auto-submit`. The bare `./run.sh --mode contributor` is the exception: after the count it runs with `--auto --auto-submit`. Rules and costs live in `shipd-agent/contribute/run_rules.py`. Blocked repos are listed in `shipd-agent/contribute/olympus_blocked_repos.txt`.

On a terminal, the live batch board is drawn by a TypeScript UI in `tui/` (Ink). `./run.sh` builds it the first time it's needed if Node is installed; `./run.sh --setup` builds it too. The Python CLI sends board events to it as JSON lines over a pipe, and the UI writes your answers back. Without Node, with `SHIPD_PLAIN=1` or with `SHIPD_TUI=python`, the Python-drawn board is used instead. Each submission has a row (progress, step, time, tokens) with its latest activity under it, and log lines scroll above with a clock and the submission's name in its row's colour. Agent tool calls only update the row; `SHIPD_TUI_VERBOSE=1` scrolls them too. To work on the UI: `cd tui && npm ci && npm test` (`src/cli` arguments and child process, `src/core` event protocol and state, `src/view` pure rendering, `src/ui` Ink components).

Local Docker builds use `--platform linux/amd64`, because the `olympus-base-*` images are amd64-only (Apple Silicon runs them under emulation). Docker is run with Docker Desktop's credential-helper directory on `PATH`, so a Homebrew `docker` with `"credsStore": "desktop"` can still pull images. If the helper is missing entirely, a copy of the Docker config without it is used.

## Everyday commands

```bash
./run.sh --help                          # All options
./run.sh --once --quest mars --no-submit # Review a Mars submission
./run.sh --once --no-submit --provider openai
./run.sh --reviews 5 --submit            # Five live reviews with posting enabled
./run.sh --status                        # Session summary and batch progress
./run.sh --configure-llm                 # Change provider, models, or key
```

**Already have a submission cloned?** Run the review entry point directly, without signing in or reserving through the browser:

```bash
.venv/bin/python -m review.agent /path/to/submission \
  --quest olympus --output reviews/local-review.json
```

This still runs checks and calls the configured LLM. Browser-only platform evidence is unavailable. Its `--dry-run` option skips LLM calls but still runs Phase 0; an incomplete dry run returns a nonzero exit code.

## Make it your own

Start with the part you want to improve:

| You want to… | Start here |
| --- | --- |
| Update assessment rules | [`rubric_defaults.py`](shipd-agent/review/rubric_defaults.py) and the [rubric](shipd-rubric.md) |
| Improve prompt/run checks | [`prompt_checks.py`](shipd-agent/review/prompt_checks.py), [`agent_runs_checks.py`](shipd-agent/review/agent_runs_checks.py) |
| Add a provider | [`llm_providers.py`](shipd-agent/review/llm_providers.py) |
| Change agent behavior | [`deep.py`](shipd-agent/review/deep.py), [`evidence.py`](shipd-agent/review/evidence.py), [`graph.py`](shipd-agent/review/graph.py) |
| Fix browser interactions | [`workflow/`](shipd-agent/workflow), [`scrape.py`](shipd-agent/review/scrape.py) |

Read the [contribution guide](CONTRIBUTING.md) for setup and tests, or browse [proposed improvements](docs/roadmap.md). Small fixes, anonymized UI fixtures, and clearer setup instructions are welcome.

**If shipd-agent helps your review workflow, give it a star.** Fork it to try a provider, improve a check, or build a better reviewer — and send useful changes back as a pull request.

[Report a bug](https://github.com/vaishcodescape/shipd-agent/issues/new?template=bug_report.yml) · [Suggest an improvement](https://github.com/vaishcodescape/shipd-agent/issues/new?template=feature_request.yml) · [MIT license](LICENSE)
