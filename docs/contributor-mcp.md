# Contributor MCP server

[← Back to README](../README.md)

`shipd-contributor-mcp` is a local MCP server for authoring Olympus drafts from Codex, Claude Code or Cursor. It pins a public GitHub commit, keeps the tests and the solution in separate checkouts, captures them as Git patches, verifies the base/new test matrix offline in Docker, and hands the reviewed bundle to Shipd's official author CLI. It can also click the visible check controls on a draft you already saved.

Shipd decides readiness. A local pass and a local review apply to one exact artifact digest and are evidence, not acceptance.

[Install](#install) · [Connect a client](#connect-a-client) · [Tools](#tools) · [Build a submission](#build-a-submission) · [What verification checks](#what-verification-checks) · [Browser checks](#run-shipds-checks-in-the-browser) · [Workspace files](#workspace-files) · [Settings](#settings) · [Troubleshooting](#troubleshooting)

## Install

```bash
./run.sh --setup
```

This creates `.venv`, installs the package with the `shipd-contributor-mcp` command, and installs Playwright Chromium. The server was added after v2.0.0, so install it from `main`. It runs on macOS, Linux or WSL, and doesn't use the reviewer's sign-in or LLM key.

You also need:

| Tool | Used for |
| --- | --- |
| Git | Checkouts and patches |
| GitHub CLI, signed in with `gh auth login` | Repository metadata and upstream search |
| Docker, running | The offline test matrix |
| Codex, Claude Code or Cursor CLI, signed in | `run_authoring_stage` (only the ones you plan to use) |
| [Shipd CLI](https://www.npmjs.com/package/@shipd-ai/cli), signed in with `shipd login` | `publish_shipd_draft` |

## Connect a client

Use absolute paths, and the same `--workspace-root` in every client so they share drafts and verification receipts. Add `--enable-browser-checks` only if you want the server to drive the Shipd draft page; one client at a time can use a given Chromium profile. Shipd's [contributor terms](https://olympus.shipd.ai/terms) cover automation and the associated data.

**Claude Code** ([docs](https://code.claude.com/docs/en/mcp))

```bash
claude mcp add --transport stdio --scope user shipd-contributor -- \
  /absolute/path/to/shipd-agent/.venv/bin/shipd-contributor-mcp \
  --workspace-root /absolute/path/to/shipd-agent/contributions --enable-browser-checks
```

**Codex** ([docs](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)). The tool timeout leaves room for model generation and Docker validation.

```toml
[mcp_servers.shipd_contributor]
command = "/absolute/path/to/shipd-agent/.venv/bin/shipd-contributor-mcp"
args = ["--workspace-root", "/absolute/path/to/shipd-agent/contributions", "--enable-browser-checks"]
tool_timeout_sec = 3700
```

**Cursor** ([docs](https://cursor.com/docs/mcp)). Merge this into `~/.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "shipd-contributor": {
      "command": "/absolute/path/to/shipd-agent/.venv/bin/shipd-contributor-mcp",
      "args": ["--workspace-root", "/absolute/path/to/shipd-agent/contributions", "--enable-browser-checks"]
    }
  }
}
```

Then call `contributor_doctor`. It lists the executables the server can find. GUI clients often start servers with a short `PATH`; add the directories that hold Docker, `gh`, `shipd` and your coding-agent CLIs if any are missing.

## Tools

| Step | Tool | What it does |
| --- | --- | --- |
| Check | `contributor_doctor` | Lists the local executables and whether Docker is running |
| | `contribution_workflow` | Returns the authoring guidance for a stage |
| Plan | `check_contribution_repo` | Checks the blocklist, stars, license, language and recent activity |
| | `search_contribution_upstream` | Searches upstream issues and PRs for overlap |
| | `prepare_submission` | Pins a commit and creates the base, tests and solution checkouts |
| Author | `run_authoring_stage` | Runs `plan`, `tests`, `solution` or `review` with a coding-agent CLI |
| | `list_submissions`, `submission_status` | Finds workspaces; shows missing artifacts and current evidence |
| Verify | `capture_submission_patches` | Writes `test.patch` and `solution.patch` from the two checkouts |
| | `verify_submission` | Runs the static checks and the Docker test matrix |
| | `record_submission_review` | Saves a rubric review for one artifact digest |
| Hand off | `export_submission` | Writes the Shipd CLI content directory |
| | `publish_shipd_draft` | Creates or updates your draft through the Shipd CLI |
| Shipd checks | `open_shipd_checks`, `run_shipd_browser_check` | Opens a saved draft and clicks one check (needs `--enable-browser-checks`) |

## Build a submission

1. **Pick the repository.** Call `check_contribution_repo`, then `prepare_submission`. Pass a full commit SHA to pin a specific revision. The workspace gets a clean base checkout, a tests checkout, a solution checkout and an `artifacts/` directory.

   An eligible repository is public, not a fork or archived, and not on the [blocklist](../shipd-agent/contribute/olympus_blocked_repos.txt). It has at least 500 stars, a permissive license and a commit in the last 12 months. Its main language is TypeScript, JavaScript, Python, Go, Rust, C++ or Java.
2. **Author.** Call `run_authoring_stage` with `codex`, `claude-code` or `cursor`:
   - `plan` writes `description.md` from your brief.
   - `tests` edits the tests checkout and makes `test.sh` executable.
   - `solution` edits the solution checkout and writes the Dockerfile, `approach.md` and `environment.md`.

   Your MCP client can also write these files itself. Keep source edits uncommitted. Use `search_contribution_upstream` for issues and PRs, and check GitHub Discussions by hand for earlier proposals.
3. **Verify.** Call `capture_submission_patches`, then `verify_submission`. The server applies both patches to the pinned commit, builds the image, and runs the four base/new combinations three times in fresh, network-disabled `linux/amd64` containers. Base must pass with and without the solution. New must fail without it and pass with it. `submission_status` shows the findings and the log and JUnit paths. After any edit, recapture and verify again.
4. **Review.** Call `run_authoring_stage` with `stage=review` in a fresh agent run, or `record_submission_review` after an independent review. A review scores the problem, tests and solution from 1 to 3 and cites upstream overlap evidence. It approves only when all three score 3 and the overlap is `clear`.
5. **Hand off.** Call `export_submission` for the content directory, or `publish_shipd_draft` with the exact digest you authorized. Both refuse unless the current files have a passing verification **and** an approving review. Pass the existing draft ID to publish a revision.

Any edit to the artifacts changes the digest, so earlier verification and review results stop counting and both steps have to be repeated.

Workspaces from the former Contributor mode that have a pinned checkout and artifacts appear in `list_submissions` and can be verified directly.

## What verification checks

`verify_submission` runs the quick static checks first, and starts Docker only when none of them finds a blocking problem.

| Check | Fails on |
| --- | --- |
| `task.json` | A missing title, the wrong repository or commit, or an unsupported language or category |
| Description | More than 1,000 words including the title, too many separate asks, headings, lists, code blocks, URLs, or a mention of Shipd or Olympus |
| Dockerfile | A base other than `public.ecr.aws/d3j8x8q7/olympus-base-<language>:latest`, a `WORKDIR` other than `/app`, a last line other than `CMD ["/bin/bash"]`, tests run during the build, or any use of the patches |
| Patches | More than 6 MB together, a file changed by both patches, lockfiles or build output, or a `test.sh` that is missing, not executable, or lacks `--output_path` and the `base` and `new` modes |
| Reviewer checks | Problems the reviewer's own [test-harness rules](../shipd-agent/review/harness_checks.py) would flag |
| Docker tests | A failed build, any wrong result in the base/new matrix, invalid JUnit XML, skipped new tests, or a test whose result changes between runs |

The Docker stage has a 30-minute limit. The base images are published only for `linux/amd64`, so they run under emulation, and more slowly, on Apple Silicon.

## Run Shipd's checks in the browser

These tools exist only when the server starts with `--enable-browser-checks`.

1. Call `open_shipd_checks` with the ID of your saved Olympus draft. Sign in in the Chromium window the first time. For Scope Gate, connect GitHub in Shipd if the page asks.
2. Call `run_shipd_browser_check` for one check: prechecks, Scope Gate, image build, the three quality stages, rollouts or Trial QA.
3. Read any token cost in the dialog and confirm it yourself in the browser. The server clicks the control and stops there.

The server clicks each check once per draft, so a repeated call can't start a second paid run by accident. To run a check again, look at its status in the browser first, then pass `retry=true`.

Use the statuses of the latest saved version before moving on. Readiness and the final submission stay on the draft page or in the [Shipd author CLI](https://www.npmjs.com/package/@shipd-ai/cli).

## Workspace files

Each submission has its own folder under `--workspace-root`:

| Path | Contents |
| --- | --- |
| `repo/` | Clean checkout at the pinned commit. Don't edit it |
| `tests/`, `solution/` | Checkouts where you write the tests and the solution |
| `artifacts/` | `task.json`, `description.md`, `Dockerfile`, `test.patch`, `solution.patch`, `approach.md` and `environment.md`. You can add `hint.md`, but only together with `hint-justification.md` |
| `verification/` | Docker logs and JUnit files from each verification |
| `authoring-logs/` | Prompt and output of each `run_authoring_stage` call |
| `exports/<digest>/` | Exported bundles for the Shipd CLI |

`run_authoring_stage` runs your own coding-agent CLI with its normal sign-in, and your plan or API key pays for it. From your environment it passes on only that CLI's own credential variables, not GitHub or other API tokens.

With browser checks on, the Chromium profile in `.shipd-browser/` under the workspace root holds your Shipd session. Treat it like a password.

## Settings

The server doesn't read the reviewer's `.env`. Set these in your MCP client's `env` block for the server.

| Setting | Purpose |
| --- | --- |
| `CONTRIBUTIONS_DIR` | Workspace root when you don't pass `--workspace-root` (default `contributions`) |
| `CONTRIB_MAX_COMMIT_AGE_DAYS` | Oldest allowed last commit, in days (default 365) |
| `SHIPD_GATE_PARALLEL` | Test containers to run at once (default 2, or 1 when Docker has less than 6 GB of memory) |
| `SHIPD_DOCKER_BUILDS` | Docker builds to run at once (default 1) |

## Troubleshooting

| Symptom | Next step |
| --- | --- |
| `contributor_doctor` shows `null` for a tool you installed | Add its directory to `PATH` in the client's `env` block, then restart the client |
| Publishing or exporting is refused | Call `submission_status`. The current digest needs a passing verification and an approving review |
| "Workspace … is busy" | Another call is still using that workspace. Wait for it to finish |
| Tests are killed with exit 137 | Docker ran out of memory. Raise its memory limit, or limit the test runner's workers in `test.sh` |
| An authoring stage fails | The error names the log folder. Check that the coding-agent CLI is signed in and within its usage limits |
| "A previous publish may have reached Shipd" | Look for the draft on Shipd, then pass its ID as `existing_draft_id` |

## Field notes

- [Olympus author checks](olympus-author-checks.md): how each Shipd check behaved on a live draft.
- [Olympus pre-submission checklist](olympus-submission-checklist.md): what to confirm before writing code or spending tokens.
