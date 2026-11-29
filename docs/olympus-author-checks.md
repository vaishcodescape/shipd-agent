# Olympus author checks: observed behaviour

[← Back to README](../README.md)

This is a field log of the Shipd Olympus challenge-page checks. Everything here was seen live while a submission was authored on 2026-11-28 (draft `kh7cagydp4sq19gsf2zvtj15ed8jp8ng`, Litestar #3500). It is not official policy. Check IDs match `contribute/browser_checks.py`. Add new observations as dated entries, and do not rewrite older ones.

## Rules that apply to every check

- **Edits make verdicts stale.** Any edit to the page content marks the finished verdicts that read it as `STALE` ("Stale — the content was edited since this verdict. Re-run before agent runs and submit."). A stale verdict has to be paid for again.
  - A test-patch edit staled `scope-gate`, Verify Tests and Task Prompt Quality.
  - A prompt edit staled `scope-gate` and Task Prompt Quality.
  - **Never edit the page while a check is running.** Finish every edit first, then run each check once.
- **Re-run buttons only re-run what failed.** After a partial failure the button reads `Re-run (n)` with a reduced price. For example, `Re-run (1)` cost 4 when only Task Prompt Quality had failed.
- **Balance.** The header shows the token balance (e.g. `1,498.5/500`).

## `prechecks`: Run Checks, 0.50

There are 15 items in 5 groups, and the run takes about 1 to 2 minutes.

| Group | Item | Notes |
| --- | --- | --- |
| GitHub Repository (1) | eligibility | |
| Problem Description & Tests (10) | word cap | Passes at 1,000 words or fewer, title included. |
| | doesn't look AI-generated | Checks line wrapping and em-dashes. |
| | matches the selected category | |
| | valid UTF-8 | |
| | not plagiarized | |
| | test patch sanity | |
| | test patch applies | |
| | problem description sanity (AI) | Up to 1 minute. |
| | **test file names don't collide with predictable defaults (AI)** | Fails on names an implementer would also pick (`tests/.../test_nested_configs.py`). The fix is a random hex suffix from `openssl rand -hex 3`, e.g. `test_nested_configs_f62394.py`. Shipd and datacurve are banned in names. If the toolchain fixes a file's name, randomise the parent directory instead. |
| | **predicted Orion run length (advisory)** | Up to 2 minutes. It printed "about 197K tokens, under 200K" against the 256K bar for every solving Orion run. It does not block. |
| Plagiarism Review (1) | | |
| Dockerfile (2) | Dockerfile guidelines | Gives a WARNING `[dependencies_installed]` on an explicit `pip install -e .` / `uv pip install -e .`. It is a warning only; keep the install when the package needs its metadata (Litestar reads `importlib.metadata.version` on import). |
| | Python installs are editable or test invocation is documented | |
| Solution Patch (1) | | |

## `image-build`: Build Image, 0.5

- **Progress text:** "Flattening image" while building.
- **Result:** "Build ready · Image built and up to date · 419 MB · Built · Rebuild-safe".
- **Inputs:** the Dockerfile and the repo commit only. Test, solution and prompt edits did not stale it.

## `scope-gate`: Scope Gate, 4

- **Starting it:** the prechecks must pass first, because it reads their duplicate-detection results. It also needs GitHub connected; Connect GitHub opens an OAuth page for `shipd-olympus-app`, which the author approves.
- **Progress text:** "Screening for corpus duplicates, prior upstream work, and scope fit…" (several minutes).
- **Inputs:** both the prompt and the patches. An edit to either stales it.
- **Verdict format (2026-11-28).** A rejection shows `REJECTED` plus a reason tag, e.g. `PUBLICLY-SOLVED`, and a `BLOCKER` finding that quotes its evidence. Here the evidence was a closed not-planned upstream issue and the maintainer comment that declined it (litestar #1796, comment 1647229140: "I do not see this feature as something we should add"). The gate counted a later, still-open issue discussing the same feature (#3500) as "not a maintainer reversal".
- **A rejection locks the rest of the funnel.** Every quality-step button changes to "The Scope Gate rejected this submission", and a running Step 2 stops. By the time it reported, about 47 tokens had been spent on prechecks, the build, Step 1, Step 2 and two Scope Gate runs.
- **Lesson for idea scouting.** Before building, search closed `not planned` issues, and not only PRs and open issues. Use synonyms of the ask (`reuse`, `share`, `compose`, `map … config`), and read the project lead's comments. An open issue with a friendly design discussion does not override an older decline.

## `quality-1`: Step 1, 5.5 (starts right away)

- **Verify Tests (0.5).** Runs the test patch on the clean repo. Shows a Build Log and a Test Log.
- **Verify Solution (0.5).**
  - Progress text: "Creating sandbox", "Phase 1 (v4 runner): reference run, solution applied", "Phase 2: wrapper run (without/with solution)", "Applying solution patch", "Running Harbor oracle".
  - Result: P2P (pass-to-pass, 756 here) and F2P (fail-to-pass, 36 here), plus Build, Base Test and New Test logs.
- **Verify Flakiness (0.5).** Runs the tests 6 times on the clean repo and 6 times with the test patch. Progress reads "test.patch: run k/6 (base)" and then "with solution: run k/6 (base)".
- **Task Prompt Quality (4).**
  - It answers in about 7.5 seconds, and its Raw Output is empty, so it behaves like a fast classifier.
  - Verdict seen: FAIL "Task prompt is too prescriptive. Focus on behavior instead of implementation details, write the description the way you would prompt an LLM, then rerun the check."
  - It failed on a 284-word spec-style prompt that read like merge rules and internals.
  - It also failed on a 257-word first-person rewrite that still listed rules about internals ("keys only refer to fields of their own model", "on a model the DTO transfers").
  - The style that gets accepted is the docs example (frostdb):
    1. A paragraph on how the system behaves today.
    2. "Add support for X", followed by the observable outcomes: what the API returns and accepts, how nulls behave, and that existing behaviour keeps working.
    3. Inline code only for the public surface.

## `quality-2`: Step 2, 14 (starts after Verify Solution passes)

- **Solution Quality (12).** An agent runs the reference solution on realistic inputs for each behaviour the prompt requires. Progress reads "Testing the reference". Because it reads the prompt, write the prompt before running it.
- **Reward Hacking (2).**

## `quality-3`: Step 3, 12 (starts after Solution Quality passes)

- **Test Quality (12).** An agent runs the hidden tests without the solution and lists wrong outputs.

## Docs facts (Olympus guide in the page's "Learn more" panel)

- **Prompt rules P1 to P7.**
  - P1: aligns with the repo's philosophy.
  - P2 and P7: not already fixed in a PR, and not a duplicate. A similarity check runs against existing submissions.
  - P3: self-contained.
  - P4: unambiguous.
  - P5: verifiable.
  - P6: not prescriptive, so don't leak the solution.
- **Writing:**
  - Natural prose in a maintainer's issue voice, opening with the ask.
  - No motivation preamble.
  - No lists, headings or code snippets doing the describing.
  - Don't name internals a developer would find on their own. Do name a field when the task can't be pinned down without it.
- **Repo rule R2:** any PR, including a closed unmerged one, that already implements the idea rules it out.
- **Solvability:** Orion or Vega must solve it, and Orion in at most 25% of its runs. Every Orion solve must reach a 256K sequence. Trial QA blocks submit on any unfair fail or wrong pass.

## Editor mechanics (for browser automation)

- **Text fields:** Task Prompt is a textarea that accepts `form_input` / `fill`.
- **Code editors:** Dockerfile, Test Patch and Solution Patch are CodeMirror 6 editors, in that order of `.cm-content`. From an extension's isolated world, focus `.cm-content`, dispatch a synthetic Meta+A keydown, then a `ClipboardEvent('paste')` with a `DataTransfer`.
- **Verifying a paste:** hash the text in the page and compare it with the local SHA-256. The DOM renders only visible lines, so it cannot be read back from the DOM.
- **Saving:** the page autosaves and shows "Saved".
- **Prefilled values:** Language is auto-detected from the repo, and a new draft pre-fills a Dockerfile template.
