# Contributing to shipd-agent

Thanks for helping make review automation easier to inspect and more reliable. Useful contributions include reproducible bug reports, anonymized browser fixtures, provider fixes, rubric updates, and onboarding improvements.

## Set up your fork

Fork the repository on GitHub, clone your fork, and run from its root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m playwright install chromium
```

Use Python 3.11 or newer (3.14 recommended). Bash, Git, and ripgrep are needed for the launcher/repository tools. Docker and Shipd credentials are needed for a live review, but not for the mocked test suite or synthetic browser fixtures.

## Check your changes

```bash
python -m pytest -ra
python -m pip install ruff==0.17.0 shellcheck-py==0.11.0.1
ruff check .
shellcheck --severity=warning run.sh scripts/shipd.sh
./run.sh --help
```

The suite never signs in to Shipd or calls a paid model. Two groups of tests depend on your machine:

```bash
SHIPD_REQUIRE_BROWSER=1 python -m pytest -ra          # fail, not skip, when Chromium is missing (as in CI)
SHIPD_TEST_CONTRIBUTOR_DOCKER=1 python -m pytest -ra shipd-agent/tests/test_contributor_mcp.py   # live Docker check, off by default
```

CI also builds and imports the wheel. For packaging changes, run:

```bash
python -m pip install build twine
python -m build
python -m twine check --strict dist/*
```

## Pick a starting point

| Area | Useful contribution |
| --- | --- |
| Onboarding | Reproduce installation on a fresh supported environment |
| Browser automation | Add a synthetic HTML fixture for a changed Shipd layout |
| Assessment checks | Add a focused boundary case when the rubric changes |
| Providers | Test tool calling and structured output with an accessible model |
| Review artifacts | Improve evidence readability and explain missing data |

## Where the code lives

| You want to… | Start here |
| --- | --- |
| Update assessment rules | [`rubric_defaults.py`](shipd-agent/review/rubric_defaults.py) and the [rubric](shipd-rubric.md) |
| Improve prompt or run checks | [`prompt_checks.py`](shipd-agent/review/prompt_checks.py), [`agent_runs_checks.py`](shipd-agent/review/agent_runs_checks.py) |
| Add a provider | [`llm_providers.py`](shipd-agent/review/llm_providers.py) |
| Change reviewer behavior | [`deep.py`](shipd-agent/review/deep.py), [`evidence.py`](shipd-agent/review/evidence.py), [`graph.py`](shipd-agent/review/graph.py) |
| Change the Docker, harness or repository checks | [`docker_tests.py`](shipd-agent/review/docker_tests.py), [`harness_checks.py`](shipd-agent/review/harness_checks.py), [`repo_checks.py`](shipd-agent/review/repo_checks.py) |
| Fix sign-in or key storage | [`auth/`](shipd-agent/auth), [`credentials.py`](shipd-agent/review/credentials.py) |
| Fix reserving, cloning or clocking in and out | [`orchestrator.py`](shipd-agent/workflow/orchestrator.py), [`workflow/review.py`](shipd-agent/workflow/review.py), [`time_logs.py`](shipd-agent/workflow/time_logs.py) |
| Fix reading or filling a Shipd page | [`scrape.py`](shipd-agent/review/scrape.py), [`submit.py`](shipd-agent/workflow/submit.py) |
| Change command-line options or batch behavior | [`shipd.sh`](scripts/shipd.sh), [`watch_batch.py`](shipd-agent/stats/watch_batch.py) |
| Work on the Contributor MCP server | [`contribute/`](shipd-agent/contribute), starting at [`server.py`](shipd-agent/contribute/server.py) |

Tests live in [`shipd-agent/tests/`](shipd-agent/tests). `shipd-rubric.md` is part of the reviewer's prompt, so an edit there changes review behavior and token use, not just documentation.

See the [proposed roadmap](docs/roadmap.md) for larger ideas. Discuss large changes in an issue before investing in an implementation.

## Browser interaction rules

Reading a platform panel must not click buttons or launch evaluations. Scope form actions to the verified review form, fail when the scope is missing, and test with unrelated controls elsewhere on the page. Avoid replaying clicks after navigation timeouts: the first action may already have succeeded.

Use synthetic pages for regressions. A test for an unwanted paid action should assert that the action was **never** triggered, including after repeated reads.

## Before opening a pull request

Explain the user-visible problem, the new behavior, and how you tested it. Link the related issue and include a reproduction or fixture for bug fixes. Keep `.env`, session cookies, private submissions, and debug captures with personal information out of commits.

Update the README, the guides and `.env.example` when commands, defaults, or assessment rules change. Provider/model IDs in this repository are defaults, not claims about account availability.

## Regenerate terminal previews

```bash
python -m pip install rich
python scripts/render_terminal_previews.py
```

The preview script uses the actual CLI renderer with clearly labeled example statuses and captures the real help text. It never signs in, reserves a submission, starts a platform evaluation, or calls an LLM.

## Release a version (maintainers)

1. Set `version` in `pyproject.toml` and merge it to `main`. The package reads its version from there.
2. Tag that commit with the same version and push the tag:

   ```bash
   git tag -a v2.1.0 -m "Release v2.1.0"
   git push origin v2.1.0
   ```

The [release workflow](.github/workflows/release.yml) runs CI, stops if the tag and `pyproject.toml` disagree, then creates the GitHub release with generated notes and attaches the built packages.
