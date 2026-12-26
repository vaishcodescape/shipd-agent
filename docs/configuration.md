# Configuration

[← Back to README](../README.md)

How to set up sign-in, the review LLM, batches and budgets for the reviewer. For the Contributor MCP server, see its [own settings](contributor-mcp.md#settings).

[Where settings live](#where-settings-live) · [Shipd sign-in](#shipd-sign-in) · [Review LLM](#review-llm) · [Auto Review prediction](#auto-review-prediction) · [Batch runs](#batch-runs) · [Post a saved review](#post-a-saved-review) · [Budgets and limits](#budgets-and-limits) · [Files](#files) · [Troubleshooting](#troubleshooting)

## Where settings live

You don't need to write a config file to start: the first run asks for what it needs. Everything else has a default. To change one, put it in `.env` in the repository root. [`.env.example`](../.env.example) lists every setting with a comment.

| You run | Which value wins |
| --- | --- |
| `./run.sh` | Command-line flag, then `.env`, then your shell |
| `python -m …` directly | Command-line flag, then your shell, then `.env` |

Under `./run.sh`, a setting in `.env` replaces the same variable from your shell. To override it for one run, use a flag or edit `.env`.

## Shipd sign-in

Shipd emails you a sign-in code. With an **IMAP app password** for that mailbox, the agent reads the code itself. An app password is separate from your normal password; for Gmail, [create one here](https://myaccount.google.com/apppasswords) (2-Step Verification must be on).

**Guided setup (recommended).** The first `./run.sh` in a terminal asks for your Shipd email and the app password, and tests the password against your mailbox. The email goes to `.env`. The password goes to the same [key store](#where-keys-are-stored) as your LLM key.

**Using `.env` instead.** Copy the template and replace both placeholders:

```bash
cp .env.example .env
```

| Setting | Purpose |
| --- | --- |
| `AUTH_EMAIL` | Your Shipd sign-in email |
| `AUTH_PASSWORD` | IMAP app password. Keep it quoted if it contains spaces |
| `IMAP_HOST`, `IMAP_PORT` | Mail server (default `imap.gmail.com`, port 993) |
| `OTP_SENDER` | Address the codes come from (default `notifications@shipd.ai`) |
| `SHIPD_SIGN_IN=manual` | Saved when you skip the guided setup, so it isn't offered again. Remove it to be asked again |

If you copy `.env.example`, edit it before the first run. The placeholders count as real values, so the guided setup won't appear and sign-in will fail.

> [!WARNING]
> `./run.sh` exports everything in `.env` to the programs it starts, including the submission's Quick Setup script. Keep secrets in the key store rather than `.env` when you review submissions you don't trust.

After the first sign-in, the browser session is saved in `auth-jwt/shipd-auth.json`. Treat that file like a password. Delete it to sign in again.

## Review LLM

Anthropic is the default provider.

| Provider | `REVIEW_PROVIDER` | API key environment variable |
| --- | --- | --- |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` |
| OpenAI | `openai` | `OPENAI_API_KEY` |
| Google | `google` | `GEMINI_API_KEY` or `GOOGLE_API_KEY` |
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY` |
| Moonshot | `moonshot` | `MOONSHOT_API_KEY` |
| xAI | `xai` | `XAI_API_KEY` |
| OpenAI-compatible endpoint | `openai-compatible` | `REVIEW_LLM_API_KEY`, plus `REVIEW_LLM_BASE_URL` |

A review uses up to three models:

| Role | Setting | What it does |
| --- | --- | --- |
| Explore | `REVIEW_EXPLORE_MODEL` | Drives the Deep Agents reviewer and its workers as they gather evidence |
| Finalize | `REVIEW_MODEL` | Writes the structured verdict from the verified phase reports |
| Auto Review | `REVIEW_AUTO_REVIEW_MODEL` | Makes the [prediction](#auto-review-prediction) at the end. Uses the finalize model unless you set it |

Pick models your account can access that support tool calling and structured output. The defaults are in [`llm_providers.py`](../shipd-agent/review/llm_providers.py). They don't guarantee that your account has access.

### Choose a provider and models

```bash
./run.sh --configure-llm
```

This asks for the provider, an explore model and a finalize model (pick from a list or type any ID), then the API key, which stays hidden as you type. It saves the provider and models to `.env`, so later runs reuse them.

The first review run without a key starts this setup for you, then continues. If you passed `--provider`, `--model` or `--explore-model`, it asks only for the key. In cron, CI or with piped input there is no terminal to ask on, so the run stops with an error that says what to set.

### Where keys are stored

- **Keychain:** macOS Keychain, Windows Credential Locker, or Secret Service on Linux.
- **No keychain:** `~/.config/shipd-agent/credentials`, readable only by you. `SHIPD_CONFIG_DIR` moves it.
- **Forcing one:** set `SHIPD_CREDENTIAL_STORE` to `keyring` or `file` (default `auto`).

Setup never writes the key to `.env`, prints it in full, or passes it on a command line. `--check` shows only its last four characters. A key in the provider's environment variable wins over a stored key.

### Override for one run

```bash
./run.sh --once --no-submit --provider openai                    # provider defaults
./run.sh --once --no-submit --provider gemini --model gemini-4-hydrogen
./run.sh --once --no-submit --explore-model claude-haiku-5-5     # keep provider, change explore model
./run.sh --check --provider deepseek                             # is that provider ready?
./run.sh --forget-llm-key                                        # remove the stored key (current provider)
./run.sh --forget-llm-key --provider xai                         # ...or a specific one
```

If you switch provider with `--provider` and leave out `--model` and `--explore-model`, the run uses that provider's default models, not the ones saved in `.env`.

### Provider notes

- **OpenAI:** calls go through the Responses API.
- **Google:** uses the native Gemini API, which keeps Gemini 3+ thought signatures intact across tool calls.
- **DeepSeek:** runs in non-thinking mode, because thinking mode rejects the forced tool choice that structured output needs.
- **Moonshot:** gets `tool_choice="required"` and has its `reasoning_content` passed back on each turn.
- **Reasoning effort:** Anthropic, OpenAI, Google and Moonshot run at `low`. `REVIEW_REASONING_EFFORT` changes it, and `default` leaves it to the provider. Thinking tokens count toward the output caps below.
- **Timeouts and retries:** `REVIEW_LLM_TIMEOUT_S` (default 180) and `REVIEW_LLM_MAX_RETRIES` (default 2) apply to every provider.
- **Overrides:** `REVIEW_LLM_BASE_URL` sets a proxy or regional endpoint. `REVIEW_STRUCTURED_OUTPUT_METHOD` accepts `function_calling`, `json_schema` or `json_mode`.

To add a provider with an OpenAI-compatible API, append one `ProviderSpec` entry to [`llm_providers.py`](../shipd-agent/review/llm_providers.py) with its base URL, key variable and default models.

## Auto Review prediction

The last stage predicts what Shipd's own Auto Review might flag. [Assessment checks](assessment-checks.md#auto-review-prediction) explains how it affects a verdict.

```bash
./run.sh --configure-auto-review                                       # on/off, model, agent names
./run.sh --once --no-submit --auto-review-model claude-sonnet-5-5       # this run only
./run.sh --once --no-submit --no-auto-review                            # skip the stage this run
```

| Setting | Purpose |
| --- | --- |
| `REVIEW_AUTO_REVIEW` | Run the stage (default 1; 0 turns it off) |
| `REVIEW_AUTO_REVIEW_MODEL` | Its model (default: the finalize model) |
| `REVIEW_VEGA_MODEL`, `REVIEW_ORION_MODEL`, `REVIEW_NOVA_MODEL` | Expected model behind each agent name. They win over `REVIEW_AGENT_MODELS`, a JSON object of the same names |

Shipd doesn't publish the models behind its agents, so the default names are guesses. They are recorded with the review and shown to the prediction, but never decide a pass or fail.

`./run.sh --configure-llm` ends with the same questions. The first-run setup skips them and keeps the defaults.

## Batch runs

```bash
./run.sh --reviews 5 --submit
```

- **Failures:** a failed review counts toward the total, and the batch moves on to the next one.
- **Stopping:** Ctrl+C finishes the current review, stops the Shipd clock and saves your progress.
- **Resuming:** rerun `./run.sh` with the same options. If they differ from the saved batch, the run stops and tells you to use `--fresh`, which starts over and clears the session totals.

| Setting | Purpose |
| --- | --- |
| `WATCH_INTERVAL_SEC`, or `--interval` | Seconds between reviews (default 0) |
| `WATCH_COOLDOWN_EVERY_COMPLETED` | Pause after this many completed reviews (default 5; 0 turns it off) |
| `WATCH_COOLDOWN_SEC` | Length of that pause (default 3600, one hour) |
| `PROCESS_NICE` | How far to lower CPU priority. `--foreground-priority` keeps it normal |

`--separate-steps` runs each phase as its own Python process, which helps when you debug one phase.

## Post a saved review

`./run.sh --submit` always runs a new review. To post the one you already read in `reviews/pending-submit.json`:

```bash
.venv/bin/python -m workflow.submit_from_json --no-finalize   # check that the form can be filled
.venv/bin/python -m workflow.submit_from_json                 # post it
```

To post a different file, pass its path as the first argument. The command:

- posts to the review page recorded in the file, so the review must still be open for you on Shipd
- refuses an incomplete review, or a page already marked approved, rejected or reviewed
- doesn't start or stop the Shipd clock

## Budgets and limits

Start with one review and read the result before you run a batch.

| Setting | Default | Purpose |
| --- | --- | --- |
| `REVIEW_MAX_TOOL_STEPS` | 15 | Model calls shared by the reviewer and its workers (the name is historical) |
| `REVIEW_COVERAGE_RECHECK_MAX_STEPS` | 6 | Extra calls for missing phase reports. Two more are reserved for final scoring and its retry |
| `REVIEW_MAX_TOTAL_TOKENS` | 200,000 | Stops gathering evidence at this reported usage. Calls in progress can overshoot, and final scoring still runs |
| `REVIEW_EXPLORE_MAX_OUTPUT_TOKENS` | 4,096 | Output cap per explore call |
| `REVIEW_FINALIZE_MAX_OUTPUT_TOKENS` | 8,192 | Output cap per finalize call |
| `REVIEW_AUTO_REVIEW_MAX_OUTPUT_TOKENS` | 4,096 | Output cap per Auto Review call. The stage gets two calls of its own, under the same token limit |
| `REVIEW_PHASE0` | `full` | `fast` skips the Docker tests |
| `REVIEW_PHASE0_TEST_TIMEOUT` | 600 | Seconds per test run |
| `REVIEW_PHASE0_DOCKER_BUILD_TIMEOUT` | 600 | Seconds for the Docker build |
| `REVIEW_FLAKINESS_REPEATS` | 6 | Extra repeats of the clean-repo and test-patch runs once the first pass succeeds. 0 skips them |
| `QUICK_SETUP_TIMEOUT_SEC` | 3600 | Seconds the submission's Quick Setup script may run |
| `CLEANUP_AFTER_REVIEW` | 1 | 0 keeps clones and Docker artifacts, like `--no-cleanup` |

These limits bound single operations. They are not a spending cap: your provider bills all usage.

The thresholds for prompts, agent runs and lines of code are described in [assessment checks](assessment-checks.md).

## Files

All paths are relative to the repository root, and Git ignores all of them.

| Path | Contents |
| --- | --- |
| `reviews/pending-submit.json` | Latest review, overwritten by the next one. Includes `review_evidence` (verified citations) and `review_usage` (calls and tokens) |
| `reviews/session-meta.json` | Review page and clone path for the current reservation |
| `logs/run.log` | Run log. `--log-file` or `LOG_FILE` changes the path |
| `logs/watch-batch.json` | Batch progress, used to resume |
| `logs/session-stats.json` | Totals shown by `./run.sh --status` |
| `logs/debug-submit/` | Screenshots and page details when the Shipd form can't be filled |
| `submissions/` | Cloned submissions. `--clone-dir` or `SUBMISSIONS_DIR` changes the path |
| `auth-jwt/shipd-auth.json` | Saved Shipd browser session |

## Troubleshooting

| Symptom | Next step |
| --- | --- |
| Setup or imports fail | Use Python 3.11+ (3.14 recommended) and rerun `./run.sh --setup`. Rerun it after every upgrade too |
| Chromium can't launch | Run `.venv/bin/python -m playwright install chromium`. On Linux, add `--with-deps` to install system libraries |
| Docker check fails | Start Docker and confirm that `docker info` succeeds |
| `--check` reports `AUTH_PASSWORD` as missing | Expected if the guided setup stored it: `--check` looks only at `.env` and your shell. Reviews still find it |
| The sign-in code can't be read | Check `AUTH_EMAIL`, the IMAP host and the app password. Look for unedited placeholders in `.env` |
| The provider rejects a model | Run `./run.sh --configure-llm` and pick a model your account can use |
| Responses come back cut off | Raise the matching `REVIEW_*_MAX_OUTPUT_TOKENS`. Reasoning tokens count toward it |
| "Saved batch options differ" | Rerun with the original options, or start over with `--fresh` |
| The review stops on a completed status | Open an active reservation in Shipd. The agent stops on purpose when the page shows an approved, rejected or reviewed label |
| Platform data is missing | Watch the page with `--headed`. Check anything the agent couldn't read by hand |
| The form can't be filled | Look in `logs/debug-submit/`, then [report it](https://github.com/vaishcodescape/shipd-agent/issues/new?template=bug_report.yml) |

Before you share logs or screenshots, remove credentials, session cookies, private submission content and personal information.
