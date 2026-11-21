# >- shipd-agent

End-to-end autonomous reviewer for [Shipd.ai](https://shipd.ai) (Datacurve's Olympus/Mars quest workflow).

The agent signs in, clocks in, reserves a submission, clones it via Quick Setup, runs mechanical Phase 0 checks (Docker + `test.sh`), performs a rubric-aligned LLM review, and optionally submits structured feedback on Shipd — all without human intervention.

## Why this exists

Shipd's quality loop depends on **automated tests plus human review**. Reviewer throughput is the bottleneck. This agent mirrors a trained Shipd reviewer: same rubric (`shipd-rubric.md`), same band ratings, same contributor-facing feedback format — but runs continuously in batch mode with resume, cooldowns, and session accounting.

## Architecture

```mermaid
flowchart LR
  subgraph browser["Browser (Playwright)"]
    A[Sign in via IMAP OTP]
    B[Clock in]
    C[Reserve submission]
    D[Quick Setup clone]
    E[Submit review form]
  end

  subgraph review["Review agent (LangGraph)"]
    P0[Phase 0: Docker + tests]
    P1[Phases 1–6: explore + evidence]
    F[Finalize bands + verdict]
  end

  A --> B --> C --> D --> P0 --> P1 --> F
  F --> E
  F --> G[(reviews/*.json)]
  D --> H[(submissions/)]
```

**Pipeline phases**

| Step | What happens |
|------|----------------|
| Auth | Headless Clerk login; OTP fetched over IMAP |
| Clock in | Starts Shipd time log for the quest |
| Reserve | Claims the next available submission |
| Clone | Runs Quick Setup script into `./submissions/` |
| Phase 0 | Builds Docker image, runs `test.sh` (base/new/solution) |
| Review | LangGraph agent explores repo, scores Problem/Tests/Solution bands 0–3 |
| Submit | Fills Shipd review form via Playwright (opt-in) |
| Cleanup | Removes clone + Docker artifacts (configurable) |
| Clock out | Posts per-quest session summary on batch completion |

## Install

**From source (recommended)**

```bash
git clone https://github.com/vaishcodescape/shipd-agent.git
cd shipd-agent
./run.sh --setup
cp .env.example .env     # AUTH_EMAIL, AUTH_PASSWORD
./run.sh --check         # validate environment before first run
```

On the first run, `./run.sh` asks you to pick an LLM provider and models and to paste the API key. It stores them, then starts the review. Later runs skip this step. To change the LLM later, run `./run.sh --configure-llm`.

**From GitHub Releases** (install the published wheel)

```bash
pip install https://github.com/vaishcodescape/shipd-agent/releases/download/v0.1.0/shipd_agent-0.1.0-py3-none-any.whl
```

**From GitHub Packages** (if enabled for your org)

```bash
pip install shipd-agent \
  --index-url https://pypi.pkg.github.com/vaishcodescape/simple/
```

## Quick start

**Safe first run** — review locally, do not submit on Shipd:

```bash
./run.sh --once --no-submit
```

**Full cycle** — review and submit one submission:

```bash
./run.sh --once --submit
```

**Overnight batch** — 10 reviews, cooldown every 5 completed:

```bash
./run.sh --reviews 10 --submit
```

**Monitor progress**

```bash
./run.sh --status
```

Submit is **off by default**. Pass `--submit` explicitly when you want feedback posted to Shipd.

## Contributor mode

Builds Olympus submissions and drives them through Shipd with the official [Shipd CLI](https://www.npmjs.com/package/@shipd-ai/cli). It never uses the browser. A bare `./run.sh` on a terminal asks whether you are reviewing or contributing. Any other flag keeps the reviewer default, so existing scripts and cron jobs are unchanged.

```bash
npm install -g @shipd-ai/cli@0.4.0 && shipd login        # once (token lasts 7 days)
./run.sh --mode contributor doctor                        # Shipd CLI, gh and Docker ready?
./run.sh --mode contributor discover                      # rank repos deep enough for Olympus difficulty
./run.sh --mode contributor new owner/repo                # blocklist + eligibility, clone at HEAD
./run.sh --mode contributor create <id>                   # agents write the content, then self-check it
./run.sh --mode contributor gates <id>                    # free local prechecks + Docker test runs
./run.sh --mode contributor run <id> --auto               # token-saving auto mode, resumable
./run.sh --mode contributor batch --auto                  # asks how many submissions today, runs them in parallel
```

`create` writes the content with LLM agents on the review LLM provider. Each agent runs in its own short conversation with a step budget:

1. Ideas, checked for duplicates against the repo's PRs and issues with `gh`. You pick one, or `--auto` takes the top-ranked idea.
2. The Dockerfile.
3. The task prompt.
4. The solution. This agent can't touch test files.
5. The tests and `test.sh`. This agent can't touch solution files.
6. The patches, split by which phase changed which files.
7. The local gates and a Trial-QA-style critic (untested requirements, unfair tests, prescriptive prompts), with fix rounds.

Agent commands only run inside the dev container with `--network none` and the repo mounted read-only. Progress is saved per phase in `notes.json`, so a stopped run resumes where it was. You can also write the five content files in `artifacts/` yourself and skip `create`.

`discover` finds work on GitHub that can reach the difficulty bar, using GitHub API calls only (no LLM tokens):

- It searches each allowed language for repos with permissive licenses, active in the last year, with 500–60,000 stars. The most-used repos make it harder to pass the duplicate check.
- It measures each repo's depth from its file tree: source files, packages, subsystems and test suite. Thin repos are rejected.
- It lists open feature requests that no PR in **any** state references and maintainers haven't declined. It skips work that can't be graded offline in one container (platforms, VMs, GPUs, UI, CI, performance).
- Ideation gets these requests as seeds and is calibrated against the guide's accepted example. Each idea's difficulty is checked against the real clone: its paths must exist, it must cross several areas and touch enough files.
- In auto mode, ideas below difficulty 4/5 are never built (`CONTRIB_MIN_DIFFICULTY`). `batch` picks discovered repos itself when you don't name any.

To get accepted on the first try, `run` downloads every finished rollout and reviews its grade the way Trial QA does (wrong passes, unfair fails, environment blocks, cheating) **before** paying for Trial QA. It stops with the fixes if any run looks misgraded.

After submitting, `run` follows the challenge. An accepted challenge is marked accepted. If it was reverted or changes were requested, the reviewer's feedback is turned into fixes, self-checked, pushed (stale runs are expected here) and taken through the pipeline again. `revise <id> --feedback-file notes.txt` does the same with notes you got elsewhere. `batch` checks submitted contributions first and puts returned ones at the front of the queue.

`run` re-reads Shipd's own readiness criteria each round and takes the next step: local gates, push, prechecks, Scope Gate, image build, quality checks, rollouts, Trial QA, then submit.

Token saving is on by default:

- **Local gates first.** The guide's precheck rules and the base/new test contract (repeated to catch flaky tests) run in Docker before anything is pushed.
- **One rollout at a time.** Nova goes first, and the run stops as soon as the result is decided: too easy, Orion unsolved, or Orion's solves too short.
- **No paying twice.** The same check is never paid for twice on unchanged content.
- **No accidental stale rollouts.** Content is never pushed while runs are in flight, and auto mode never pushes an edit that would make finished rollouts stale.
- **Budgets.** Auto mode stops at `--token-budget`, which defaults to one clean attempt (~195 tokens). `batch` shares a single budget across all its parallel workers.

Submitting is irreversible, so it always asks unless you pass `--auto-submit`. `--fast` launches rollouts in groups, which is quicker but saves fewer tokens on early stops. Rules and costs live in `shipd-agent/contribute/run_rules.py`. Blocked repos are listed in `shipd-agent/contribute/olympus_blocked_repos.txt`.

## Choosing an LLM

The review agent works with any of these providers. Anthropic stays the default, so an existing `.env` with `ANTHROPIC_API_KEY` keeps working unchanged. If you installed before multi-provider support, rerun `./run.sh --setup` once to add `langchain-openai`, `langchain-google-genai` and `keyring`.

| Provider | `REVIEW_PROVIDER` | API key env var | Default explore / finalize model |
|----------|-------------------|-----------------|----------------------------------|
| Anthropic (Claude) | `anthropic` (default) | `ANTHROPIC_API_KEY` | `claude-sonnet-4-6` / `claude-opus-4-8` |
| OpenAI (GPT) | `openai` | `OPENAI_API_KEY` | `gpt-6.1-sol` / `gpt-6.1-sol` |
| Google (Gemini) | `google` | `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) | `gemini-3.8-flash` / `gemini-4-argon` |
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY` | `deepseek-flash` / `deepseek-v4-pro` |
| Moonshot (Kimi) | `moonshot` | `MOONSHOT_API_KEY` | `kimi-k3.1-pro` / `kimi-k3.1-pro` |
| xAI (Grok) | `xai` | `XAI_API_KEY` | `grok-4.7` / `grok-4.7` |
| Any OpenAI-compatible endpoint | `openai-compatible` | `REVIEW_LLM_API_KEY` | set `REVIEW_EXPLORE_MODEL` and `REVIEW_LLM_BASE_URL` |

The **explore** model drives the tool-calling pass over the repo. The **finalize** model (`REVIEW_MODEL`) writes the structured verdict. You can use any model ID the provider offers. The table only lists the defaults.

**Interactive setup (recommended)**

```bash
./run.sh --configure-llm
```

This asks for the provider, an explore model and a finalize model (pick from a list or type any ID), then the API key. Key input is hidden.

- The key is saved to the OS keychain: macOS Keychain on a Mac, Windows Credential Locker, or Secret Service on Linux.
- With no keychain available, it goes to `~/.config/shipd-agent/credentials`, with the file at `0600` and the directory at `0700`.
- The key is never written to `.env`, never printed or logged (`--check` shows only the last 4 characters), and never passed as a command-line argument.
- The provider and model choices are saved to `.env` as `REVIEW_PROVIDER`, `REVIEW_EXPLORE_MODEL` and `REVIEW_MODEL`, so later runs reuse them.

**First run:** when a review run finds no API key for the selected provider, it runs this same setup before anything else, saves the choices without asking, and then continues the run. If you passed `--provider`, `--model` or `--explore-model`, it only asks for the key. Once a key is found (env var or stored), runs start straight away. In cron, CI or with piped stdin there is no terminal to ask on, so the run stops right away with an error that says what to set.

**Key lookup order:** the provider's env var (shell or `.env`) first, then the stored key.

**Per-run overrides**

```bash
./run.sh --once --no-submit --provider openai                    # provider defaults
./run.sh --once --no-submit --provider gemini --model gemini-3.8-flash
./run.sh --once --no-submit --explore-model claude-haiku-5-5     # keep provider, change explore model
./run.sh --check --provider deepseek                             # is that provider ready?
./run.sh --forget-llm-key                                        # remove the stored key (current provider)
./run.sh --forget-llm-key --provider xai                         # ...or a specific one
```

If you switch provider with `--provider` and leave out `--model` and `--explore-model`, that provider's default models are used, not the models saved in `.env`.

**Provider notes**

- **OpenAI:** calls go through the Responses API, because current GPT models only support tool calling there.
- **Gemini:** uses the native Gemini API (`langchain-google-genai`), which keeps Gemini 3+ thought signatures intact across tool calls.
- **DeepSeek:** runs in non-thinking mode, because thinking mode rejects the forced tool choice that structured output needs.
- **Kimi K3:** gets `tool_choice="required"` and has its `reasoning_content` passed back on each turn.
- **Reasoning effort:** OpenAI, Gemini and Kimi run at `REVIEW_REASONING_EFFORT=low` by default. Thinking tokens count toward `REVIEW_*_MAX_OUTPUT_TOKENS`.
- **Escape hatches:** `REVIEW_STRUCTURED_OUTPUT_METHOD` (`function_calling`, `json_schema` or `json_mode`) and `REVIEW_LLM_BASE_URL` (proxies and regional endpoints).

**Adding a provider:** if it has an OpenAI-compatible API, append one `ProviderSpec` entry with its base URL, key env var and default models to `shipd-agent/review/llm_providers.py`.

## Test Demo  

For a live walkthrough without posting to Shipd:

```bash
./run.sh --check
./run.sh --once --no-submit --headed    # visible browser; review only
./run.sh --status
```

Inspect the generated review bundle under `reviews/` before enabling `--submit`.

## Quality controls

- **Rubric-aligned**: 7 phases (0–6), band ratings, severity-tagged findings, contributor feedback without internal jargon
- **Evidence-bound**: every claim must cite `file:line`, test output, or Phase 0 logs — no fabrication
- **Deterministic gates**: LOC thresholds, patch-apply checks, Docker test contract before LLM explore
- **Coverage recheck**: re-prompts the agent when required rubric phases lack evidence
- **Human-readable output**: review bundles saved to `reviews/` for audit before submit

## Requirements

- Python 3.14+
- Playwright Chromium (`./run.sh --setup`)
- Docker  
- IMAP app password for headless Shipd login
- An API key for one supported LLM provider: Claude, GPT, Gemini, DeepSeek, Kimi, Grok, or any OpenAI-compatible endpoint (see [Choosing an LLM](#choosing-an-llm))

See `.env.example` for provider and model selection, token budgets, cooldowns, and cleanup options.

## CLI reference

```bash
./run.sh --help            # full option list
./run.sh --version         # installed version
./run.sh --check           # environment doctor (LLM provider, models, masked key)
./run.sh --status          # session stats + batch resume state
./run.sh --configure-llm   # choose provider/models, store API key in the OS keychain
./run.sh --forget-llm-key  # delete the stored API key
```

Built by vaishcodescape ☕
