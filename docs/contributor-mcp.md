# Contributor MCP server

[← Back to README](../README.md)

`shipd-contributor-mcp` is a local MCP server for authoring Olympus drafts from Codex, Claude Code or Cursor. It pins a public GitHub commit, keeps the tests and the solution in separate checkouts, captures them as Git patches, verifies the base/new test matrix offline in Docker, and hands the reviewed bundle to Shipd's official author CLI. It can also click the visible check controls on a draft you already saved.

Shipd decides readiness. A local pass and a local review apply to one exact artifact digest and are evidence, not acceptance.

## Install

```bash
./run.sh --setup
```

This creates `.venv`, installs the package with the `shipd-contributor-mcp` command, and installs Playwright Chromium. You also need:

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
2. **Author.** Call `run_authoring_stage` with `codex`, `claude-code` or `cursor`:
   - `plan` writes `description.md` from your brief.
   - `tests` edits the tests checkout and makes `test.sh` executable.
   - `solution` edits the solution checkout and writes the Dockerfile, `approach.md` and `environment.md`.

   Your MCP client can also write these files itself. Keep source edits uncommitted. Use `search_contribution_upstream` for issues and PRs, and check GitHub Discussions by hand for earlier proposals.
3. **Verify.** Call `capture_submission_patches`, then `verify_submission`. The server applies both patches to the pinned commit, builds the image, and runs the four base/new combinations three times in fresh, network-disabled `linux/amd64` containers. Base must pass with and without the solution. New must fail without it and pass with it. `submission_status` shows the findings and the log and JUnit paths. After any edit, recapture and verify again.
4. **Review.** Call `run_authoring_stage` with `stage=review` in a fresh agent run, or `record_submission_review` after an independent review. A review scores the problem, tests and solution and cites upstream overlap evidence.
5. **Hand off.** Call `export_submission` for the content directory, or `publish_shipd_draft` with the exact digest you authorized. Pass the existing draft ID to publish a revision.

Workspaces from the former Contributor mode that have a pinned checkout and artifacts appear in `list_submissions` and can be verified directly.

## Run Shipd's checks in the browser

These tools exist only when the server starts with `--enable-browser-checks`.

1. Call `open_shipd_checks` with the ID of your saved Olympus draft. Sign in in the Chromium window the first time. For Scope Gate, connect GitHub in Shipd if the page asks.
2. Call `run_shipd_browser_check` for one check: prechecks, Scope Gate, image build, the three quality stages, rollouts or Trial QA.
3. Read any token cost in the dialog and confirm it yourself in the browser. The server clicks the control and stops there.

Use the statuses of the latest saved version before moving on. Readiness and the final submission stay on the draft page or in the [Shipd author CLI](https://www.npmjs.com/package/@shipd-ai/cli).

## Field notes

- [Olympus author checks](olympus-author-checks.md): how each Shipd check behaved on a live draft.
- [Olympus pre-submission checklist](olympus-submission-checklist.md): what to confirm before writing code or spending tokens.
