# Olympus pre-submission checklist

[← Back to README](../README.md) · How each check behaves: [olympus-author-checks.md](olympus-author-checks.md)

Work through this list before writing code and before spending tokens. Each item comes from a live failure or a near miss; the dated note says which. Add to the list when a new lesson comes up.

## 1. Repo (before cloning)

- [ ] **Eligibility.** Not on the blocklist, permissive license, 500–12,000 stars (heavier repositories fill contributor slots and fail the duplicate check), a commit in the last 12 months, and an allowed language (`contribute/scout.py` checks these).
- [ ] **Slots.** Type the repo URL into the draft; it's free and shows the slots. Avoid repos with only a few contributor slots left, because the limit is checked when you submit. *2026-11-28: Litestar showed 46 of 50 used and 4 left.*
- [ ] **Depth.** The repo must be big enough for long Orion runs (contributor discovery depth: ≥120 source files and ≥12 packages). Tasks in small repos predict short runs.
- [ ] **Offline environment.** Every dependency installs at build time, and the tests run with `--network none` within the Docker VM's memory (2 GB here). Prefer repos whose tests don't need services or browsers.
- [ ] **Churn.** In repos with heavy meta-tests (generated snapshots, registration tables, contract checks; e.g. datamodel-code-generator), a golden patch costs far more than the feature itself. Prefer plain test suites.

## 2. Idea (before building): the Scope Gate's three screens

The Scope Gate screens for "corpus duplicates, prior upstream work, and scope fit".

- [ ] **No PR in any state.** Run `gh search prs --repo R "<terms>"` with 3 to 5 phrasings, and check the issue timeline's cross-references. A closed, unmerged PR that implements the idea still rules it out (R2).
- [ ] **No maintainer decline (R3).** This failure has already cost a full build cycle (about 47 tokens).
  - Search *closed* issues with synonyms of the ask (reuse, share, compose, map, config, support, allow): `gh search issues --repo R "<terms>" --state closed`.
  - Check `stateReason == NOT_PLANNED`, and read the project lead's comments.
  - Search GitHub Discussions as well.
  - A friendlier, still-open later issue does **not** count as a reversal.
  - *2026-11-28: Litestar nested DTO configs. #3500 was open with maintainer design talk, but #1796 had been declined by the creator. Scope Gate: REJECTED, PUBLICLY-SOLVED.*
- [ ] **Not publicly solved.** Look for implementations on forks linked from the issue ("I have an implementation on my fork…") and for umbrella refactor PRs that already include the feature. *2026-11-28: litestar #4048 had a fork implementation and a closed refactor PR that covered it, so it was dropped before building.*
- [ ] **Follow the maintainer's design.** When the thread settles a design, build that one. *2026-11-28: the first #3500 design contradicted the maintainer's "parent overrules child".*
- [ ] **Corpus duplicates.** Precheck P7 runs a similarity check against existing submissions. Read the close matches it surfaces.

## 3. Difficulty (before building)

- [ ] **Cross-cutting.** The change must run through several subsystems that have to agree (config → parsing → runtime → serialisation → schema). A single-module feature fails the bar.
- [ ] **Orion run length.** Every solving Orion run must reach 256K sequence tokens. The precheck "Predicted Orion run length" is advisory, but it is the first signal: *2026-11-28: a DTO-backend-only task predicted 197K.* Scope the task so an agent has to read and change several layers.
- [ ] **Scope.** One coherent ask with a few load-bearing edge cases. Keep it to about 7 asks or fewer, because the prompt check fails on too many.

## 4. Prompt

- [ ] **Style.** Follow the accepted docs example (frostdb):
  1. A paragraph on how the system behaves today.
  2. "Add support for X", followed by the observable outcomes: what the API returns or accepts, the edge cases, and that existing behaviour keeps working.
- [ ] **Not prescriptive.** Describe no internals, merge mechanics or lookup rules. Inline code only for the public surface the tests need, such as an option name or an exception type. *2026-11-28: Task Prompt Quality failed twice as "too prescriptive… write it the way you would prompt an LLM".*
- [ ] **Every tested behaviour is stated**, and every stated behaviour is tested. Say merge rules plainly, e.g. union vs intersection. Avoid wording an implementer could read two ways.
- [ ] **Formatting.** ASCII only, no lists, headings or fenced code, paragraphs under 120 words, and 1,000 words or fewer including the title.

## 5. Tests and harness

- [ ] **Name.** The hidden test file name carries a random suffix: `openssl rand -hex 3`, e.g. `test_feature_f62394.py`. Shipd and datacurve are banned in names. *2026-11-28: the precheck failed on `test_nested_configs.py`.*
- [ ] **Per-test failures at base.** Every new test fails on its own at the base commit. Nothing may error at import or collection, so build new-API objects inside the test bodies, not in parametrize lists. *2026-11-28: a collection error at base was caught locally.*
- [ ] **Base-mode scope.** `test.sh base` runs the existing tests of every area the change touches. `new` runs only the new file. Use JUnit output, the no-colour flags, no `set -e`, no fail-fast flags, and a `python` that resolves in any shell.
- [ ] **Fairness.** Tests go through public interfaces, don't pin message text or component names, and accept any correct alternative implementation.
- [ ] **Unrelated upstream bugs.** Don't trip existing bugs in the repo. *2026-11-28: a Litestar codegen bug triggered when a nested model was left with a single nested field.*
- [ ] **Existing tests stay untouched.** Keep existing test files unchanged so an implementer's changes cannot conflict with the test patch.
- [ ] **Repo CI linters.** Run them on both patches: ruff, ruff format, mypy (including tests if CI type-checks them) and pyright, at the versions pinned in the lockfile. *2026-11-28: mypy strict covered `tests/` and needed `# type: ignore` plus a pyright header.*

## 6. Dockerfile

- [ ] **Base image.** Use `olympus-base-<language>:latest` with `WORKDIR /app`, install dependencies before `COPY . .`, and end with `CMD ["/bin/bash"]`.
- [ ] **Shadowing.** Install into the system interpreter, or outside `/app`, because the runner mounts the repo over `/app`.
- [ ] **Editable install.** It draws a `[dependencies_installed]` warning. Keep it only when the package needs its own metadata.

## 7. Page workflow (token discipline)

- [ ] **Local first.** Run the contributor gates (static checks plus Docker base/new with flake repeats) and an independent rubric review before the first paid check.
- [ ] **Order.** Fill every field, then run: prechecks (0.5), Build Image (0.5), Step 1 (5.5, which includes Task Prompt Quality), then the Scope Gate (4), then Steps 2 and 3. The prompt and patches must be final before the Scope Gate and Step 2, because any edit stales them.
- [ ] **No edits during checks.** Never edit the page while a check is running.
- [ ] **Verify every paste.** Compare each pasted patch with its local SHA-256.
