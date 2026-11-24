# Contributor mode entry point: `./run.sh --mode contributor <command>`.
#
# Shipd is driven through the backend chosen in setup (contribute/backend.py):
# the challenge page in a headless browser (contribute/shipd_browser.py, the
# default) or the official Shipd CLI (contribute/shipd_cli.py). Both expose the
# same calls and JSON shapes. Commands that spend Shipd tokens ask on the
# terminal first, unless `run --auto` is given a token budget.

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from contribute.cleanup import (
    HARD_MIN_FREE_GB, free_disk_warning, free_gb, reclaim_disk, release_after_interrupt, release_disk,
)
from contribute.gates import format_gates, gates_passed, run_local_gates
from review.docker_tests import docker_env
from contribute.pipeline import Outcome, Pipeline, SharedBudget, SpendGate, artifacts_hash
from contribute.run_rules import (
    RolloutRun,
    format_tally,
    minimum_attempt_cost,
    plan_next_rollout,
    rule_for,
    tokens_spent_on_runs,
)
from contribute.backend import BACKENDS, chosen_backend, make_shipd
from contribute.scout import ALLOWED_LANGUAGES, check_repo_eligibility, is_blocked, normalize_repo
from contribute import tui
from contribute.shipd_cli import (
    ShipdCli,
    ShipdCliError,
    can_submit,
    draft_is_empty,
    find_challenge_id,
    readiness_criteria,
    submit_verification,
    untitled_drafts,
)
from contribute.state import (
    STOP_REQUESTED,
    Contribution,
    StopRequested,
    contributions_dir,
    list_contributions,
    load_contribution,
    make_contribution_id,
    task_defaults,
)

STATUS_MARKS = {"pass": "✓", "passed": "✓", "fail": "✗", "failed": "✗", "pending": "○"}
DEFAULT_BATCH_WORKERS = 2
DEFAULT_REPO_RETRIES = 2
# Repos a slot may drop before building anything (no idea reached the bar, the
# prompt would not fit): cheap, so they do not use up the repo retries.
MAX_EARLY_DROPS = 4
# Waits before resuming a contribution stopped by Docker, network or API trouble.
TRANSIENT_RETRY_DELAYS_SEC = (60, 180)


def llm_key_rejected(exc: BaseException) -> bool:
    """A 401/403 from the model provider: a wrong or revoked key, not a hiccup."""
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status in (401, 403) or type(exc).__name__ in {"AuthenticationError", "PermissionDeniedError"} \
        or type(exc).__name__.endswith("AuthenticationError")


def pause(seconds: float) -> bool:
    """Wait, or return True at once when a stop is requested."""
    return STOP_REQUESTED.wait(seconds)
# Exit codes scripts/shipd.sh reads: a graceful stop keeps the storage; a forced one clears it.
STOPPED_EXIT = 130
FORCED_STOP_EXIT = 137


def _print(message: str = "") -> None:
    print(message, flush=True)


def ask(question: str) -> str:
    """Read one answer from the terminal ('' when there is none)."""
    if tui.event_stream() is not None:
        return tui.ask_via_events(question)
    # Separate read/write handles: "r+" needs a seekable file and a tty is not.
    try:
        with open("/dev/tty", "w", encoding="utf-8") as out, open("/dev/tty", encoding="utf-8") as tty:
            out.write(question)
            out.flush()
            return tty.readline().strip()
    except OSError:
        return ""


def confirm(question: str) -> bool:
    return ask(tui.question(question, "y/N")).lower() in {"y", "yes"}


class DraftPool:
    """Empty drafts that already exist on Shipd, handed to one submission each.

    The page's Create button leaves an "Untitled problem draft" behind every
    time it is clicked; filling those (and any draft named with --draft)
    keeps the account from collecting more. A draft that has content is never
    touched.
    """

    def __init__(self, cli: ShipdCli, ids: list[str] | None = None, *, discover: bool = True, log=_print) -> None:
        self.cli = cli
        self.ids: deque[str] = deque(ids or [])
        self.discover = discover
        self.log = log
        self._lock = threading.Lock()

    def take(self) -> str | None:
        with self._lock:
            if self.discover:
                self.discover = False
                taken = {c.challenge_id for c in list_contributions() if c.challenge_id}
                try:
                    found = untitled_drafts(self.cli.problems_list(status="draft", limit=100))
                except ShipdCliError as exc:
                    self.log(f"Could not list the drafts on Shipd ({exc}); creating a new one.")
                    found = []
                self.ids.extend(i for i in found if i not in taken and i not in self.ids)
            while self.ids:
                draft = self.ids.popleft()
                try:
                    if draft_is_empty(self.cli.content(draft)):
                        return draft
                except ShipdCliError as exc:
                    self.log(f"Could not read draft {draft} ({exc}); skipping it.")
                    continue
                self.log(f"Draft {draft} already has content; leaving it alone.")
            return None


def reuse_drafts() -> bool:
    return os.getenv("SHIPD_REUSE_DRAFTS", "1").strip().lower() not in {"0", "false", "no"}


def draft_ids(raw: str) -> list[str]:
    """--draft/--drafts values: ids, or the challenge page's URL."""
    return [part.strip().rstrip("/").rsplit("/", 1)[-1] for part in (raw or "").split(",") if part.strip()]


# --- commands ---------------------------------------------------------------


def _driver_name(cli) -> str:
    return "Shipd page (headless browser)" if getattr(cli, "backend", "cli") == "browser" else "Shipd CLI"


def _sign_in_hint(cli) -> str:
    if getattr(cli, "backend", "cli") == "browser":
        return "Run `./run.sh --mode contributor login` to sign in with a visible browser once."
    return "Run `shipd login` to sign in again."


def cmd_doctor(args: argparse.Namespace, cli: ShipdCli) -> int:
    ok = True
    name = _driver_name(cli)
    if not cli.available():
        _print(f"✗ {name} not available. {cli.install_hint}")
        ok = False
    else:
        try:
            who = cli.whoami() or {}
            days = who.get("daysLeft")
            expiry = f", token expires in {days} days" if days is not None else ""
            _print(f"✓ {name}: signed in as @{who.get('username', '?')} ({who.get('edition', '?')}{expiry})")
        except ShipdCliError as exc:
            _print(f"✗ {name}: {exc}\n  {exc.hint or _sign_in_hint(cli)}")
            ok = False
    for name, argv in (("GitHub CLI", ["gh", "auth", "status"]), ("Docker", ["docker", "info"])):
        try:
            env = docker_env() if argv[0] == "docker" else None
            code = subprocess.run(argv, capture_output=True, timeout=30, env=env).returncode
        except (FileNotFoundError, subprocess.TimeoutExpired):
            code = 1
        _print(f"{'✓' if code == 0 else '✗'} {name}")
        ok = ok and code == 0
    low = free_disk_warning(contributions_dir())
    _print(f"✗ {low}" if low else "✓ Disk space")
    ok = ok and low is None
    _print(f"\nA clean attempt costs at least {minimum_attempt_cost():g} Shipd tokens.")
    return 0 if ok else 1


def _tool_ok(argv: list[str]) -> bool:
    try:
        env = docker_env() if argv[0] == "docker" else None
        return subprocess.run(argv, capture_output=True, timeout=30, env=env).returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def ensure_browser_session(cli, *, confirm=confirm) -> None:
    """Browser backend on a terminal: when Shipd is not signed in, offer the
    one-time sign-in window now rather than failing the preflight."""
    if getattr(cli, "backend", "cli") != "browser" or not interactive_terminal():
        return
    try:
        cli.whoami()
        return
    except ShipdCliError as exc:
        if exc.exit_code != 2:
            return  # the preflight reports it
    if confirm("Shipd is not signed in for the browser. Sign in now in a browser window?"):
        try:
            cli.login()
        except ShipdCliError as exc:
            _print(f"✗ {exc}")


def batch_preflight(cli: ShipdCli) -> list[str]:
    """What would stop every submission midway, checked before any clone or LLM spend."""
    problems = []
    if not _tool_ok(["docker", "info"]):
        problems.append("Docker is not running: start Docker Desktop (every build and local test needs it).")
    if not _tool_ok(["gh", "auth", "status"]):
        problems.append("The GitHub CLI is not signed in: run `gh auth login` (discovery, clones and "
                        "duplicate searches need it).")
    try:
        who = cli.whoami() or {}
    except ShipdCliError as exc:
        problems.append(f"{_driver_name(cli)}: {exc}. {exc.hint or _sign_in_hint(cli)}")
    else:
        days = who.get("daysLeft") if isinstance(who, dict) else None
        if isinstance(days, (int, float)) and days < 1:
            problems.append("The Shipd token expires within a day, likely midway through the batch: "
                            "run `shipd login` first.")
    return problems


def _needs_browser(cli, command: str) -> bool:
    if getattr(cli, "backend", "cli") == "browser":
        return True
    _print(f"✗ `{command}` is for the browser backend; with the Shipd CLI run `shipd login` instead.")
    return False


def cmd_login(args: argparse.Namespace, cli) -> int:
    """Sign in to Shipd in a visible browser; headless runs reuse the session."""
    if not _needs_browser(cli, "login"):
        return 1
    cli.login()
    who = cli.whoami() or {}
    _print(f"✓ Signed in to Shipd as @{who.get('username', '?')}; headless runs reuse this session.")
    return 0


def cmd_connect_github(args: argparse.Namespace, cli) -> int:
    """Connect GitHub on Shipd (the Scope Gate needs it) in a visible browser."""
    if not _needs_browser(cli, "connect-github"):
        return 1
    challenge_id = draft_ids(args.draft)[0] if draft_ids(args.draft) else ""
    if not find_challenge_id(challenge_id):
        _print("✗ Give a challenge id or its page URL.")
        return 1
    if cli.connect_github(challenge_id):
        _print("✓ GitHub is connected; the Scope Gate can run now.")
        return 0
    _print("✗ GitHub was not connected (the window closed or the wait ran out).")
    return 1


def cmd_check_page(args: argparse.Namespace, cli) -> int:
    """Check every field and button the pipeline uses on a challenge page, spending nothing."""
    if not _needs_browser(cli, "check-page"):
        return 1
    ids = draft_ids(args.draft)
    if not ids or not find_challenge_id(ids[0]):
        _print("✗ Give a challenge id or its page URL.")
        return 1
    report = cli.probe(ids[0])
    _print(f"Challenge {report['challenge']} ({report['status']}, v{report['version']})")
    _print("  page data: " + (", ".join(report["loaded"]) or "none"))
    missing = [k for k, v in report["fields"].items() if v == "missing"]
    for key, found in report["fields"].items():
        _print(f"  {'✓' if found != 'missing' else '✗'} field {key}: {'found' if found is True else found}")
    for entry in report["actions"]:
        mark = {"ok": "✓", "disabled": "·", "missing": "✗"}.get(entry["state"], "?")
        detail = entry.get("warning") or entry.get("note") or entry.get("dialog", "")
        buttons = f" [buttons: {', '.join(b for b in entry.get('buttons', []) if b)}]" if entry.get("buttons") else ""
        _print(f"  {mark} {entry['action']}: {entry['state']}" + (f" — {detail}" if detail else "") + buttons)
    warnings = [e for e in report["actions"] if e.get("warning")]
    return 1 if missing or warnings else 0


def interactive_terminal() -> bool:
    if tui.event_stream() is not None:
        return True
    try:
        with open("/dev/tty", encoding="utf-8"):
            return True
    except OSError:
        return False


def attach_github_prompt(cli, *, confirm, log=_print, open_window: bool = False, wait: bool = False) -> None:
    """When the Scope Gate shows Connect GitHub, get the one-time approval
    (browser backend): --wait-for-github logs the challenge link and waits
    while the person connects it in their own browser; --open-github-window
    opens a window for it; otherwise a terminal is asked, and without one
    the contribution stops with the command to run."""
    if getattr(cli, "backend", "cli") != "browser":
        return

    def needed(challenge_id: str) -> bool:
        message = ("Shipd needs your GitHub account connected for the Scope Gate (one time): "
                   f"{cli.challenge_url(challenge_id)}")
        if wait:
            log(message + "\nOpen that link in your browser, click Connect GitHub in the Scope Gate card and "
                "approve Shipd on GitHub. Waiting up to 30 min; the run continues once it is connected.")
            connected = cli.wait_for_github(challenge_id)
            log("GitHub connected; running the Scope Gate." if connected else "GitHub was not connected in time.")
            return connected
        if not open_window:
            if not interactive_terminal():
                return False
            if not confirm(message + "\nOpen a browser window to connect it now?"):
                return False
        log(message + "\nOpening a browser window: click Connect GitHub there and approve Shipd on GitHub.")
        connected = cli.connect_github(challenge_id)
        log("GitHub connected; running the Scope Gate." if connected else "GitHub was not connected.")
        return connected

    cli.on_github_needed = needed


def cmd_check_repo(args: argparse.Namespace, cli: ShipdCli) -> int:
    result = check_repo_eligibility(args.repo)
    _print(result.format())
    return 0 if result.eligible else 1


def start_contribution(repo: str, *, log=_print) -> Contribution | None:
    """Check ``repo``, clone it at HEAD and create the contribution (or None)."""
    eligibility = check_repo_eligibility(repo)
    log(eligibility.format())
    if not eligibility.eligible:
        return None

    c = Contribution(
        id=make_contribution_id(eligibility.repo),
        repo=eligibility.repo,
        default_branch=eligibility.default_branch or "",
    )
    c.root.mkdir(parents=True, exist_ok=True)
    clone_url = eligibility.clone_url or f"https://github.com/{eligibility.repo}.git"
    log(f"Cloning {clone_url} → {c.repo_dir}")
    # Single branch, no tags: the clone holds no commits after the base, so
    # nothing in .git can leak a later upstream solution.
    try:
        subprocess.run(
            ["git", "clone", "--single-branch", "--no-tags", clone_url, str(c.repo_dir)],
            capture_output=True,
            text=True,
            check=True,
            timeout=300,
        )
        c.base_commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=c.repo_dir,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout.strip()
    except (subprocess.SubprocessError, OSError):
        # No state.json yet: nothing else would ever find and remove this.
        shutil.rmtree(c.root, ignore_errors=True)
        raise

    c.artifacts_dir.mkdir(parents=True, exist_ok=True)
    task = {
        "title": "",
        "githubRepoUrl": f"https://github.com/{eligibility.repo}",
        "githubCommitHash": c.base_commit,
        "language": eligibility.language,
        **task_defaults(),
        "testOutputMode": "junit_xml",
    }
    c.artifact("task.json").write_text(json.dumps(task, indent=2) + "\n", encoding="utf-8")
    c.advance("created", f"cloned at {c.base_commit[:12]}")
    c.save()
    log(f"Created contribution {c.id} (base {c.base_commit[:12]}).")
    return c


def cmd_new(args: argparse.Namespace, cli: ShipdCli) -> int:
    c = start_contribution(args.repo)
    if c is None:
        return 1
    _print(f"Next: ./run.sh --mode contributor create {c.id}   (agents write the content)")
    _print(f"  or write it yourself in {c.artifacts_dir} (Shipd CLI file names).")
    return 0


def _interactive_pick(ideas: list[dict]) -> int | None:
    _print("\nTask ideas (hardest checked difficulty first):")
    for i, idea in enumerate(ideas, start=1):
        _print(
            f"\n  {i}) {idea['title']}  [difficulty {idea['effective_difficulty']}/5, "
            f"{idea['duplicate_hits']} PR/issue hits]"
        )
        if idea.get("difficulty_notes"):
            _print(f"     rated down: {'; '.join(idea['difficulty_notes'])}")
        if idea.get("issue_url"):
            _print(f"     from {idea['issue_url']}")
        _print(f"     {idea['ask']}")
        _print(f"     crosses: {', '.join(idea['subsystems'][:6])}")
        _print(f"     why hard: {idea['why_hard']}")
        if idea.get("risks"):
            _print(f"     risks: {idea['risks']}")
    answer = ask(f"\nPick an idea (1-{len(ideas)}), or Enter to stop: ")
    if answer.isdigit() and 1 <= int(answer) <= len(ideas):
        return int(answer) - 1
    return None


def _auto_pick(ideas: list[dict]) -> int | None:
    from contribute.create import auto_pick, min_difficulty

    choice = auto_pick(ideas)
    if choice is None and ideas:
        unchecked = [i for i in ideas if i["effective_difficulty"] >= min_difficulty()]
        if unchecked:
            _print(f"{len(unchecked)} idea(s) reached difficulty {min_difficulty()}/5, but their duplicate "
                   "searches on GitHub failed; not building a task an existing PR may already solve.")
        else:
            _print(
                f"No idea reached difficulty {min_difficulty()}/5 (best: "
                f"{ideas[0]['effective_difficulty']}); not building a task Nova would likely solve."
            )
    return choice


def make_creator(
    c: Contribution, *, auto: bool, critic_rounds: int, gates, log=_print, pick=None,
    progress=lambda step: None,
):
    from contribute.agents import LLM
    from contribute.create import Creator

    return Creator(
        c,
        llm=LLM(log=log),
        pick=pick or (_auto_pick if auto else _interactive_pick),
        rescout_on_reject=auto,
        gates=gates,
        critic_rounds=critic_rounds,
        log=log,
        progress=progress,
    )


def llm_setup_error() -> str | None:
    """Why the contributor LLM cannot run (None when it can)."""
    from contribute.agents import contributor_config
    from review.llm import llm_config_error

    return llm_config_error(contributor_config())


def llm_hooks(args: argparse.Namespace, cli: ShipdCli, *, log=_print):
    """(run_reviewer, reviser) for the pipeline, or (None, None) without an LLM key."""
    from contribute.agents import LLM

    error = llm_setup_error()
    if error:
        log(f"Review LLM not configured ({error.split(':')[0]}): rollout review and "
            "auto-revision are off. Set it up with ./run.sh --configure-llm.")
        return None, None

    def run_reviewer(c: Contribution, parsed):
        from contribute.run_review import review_runs

        return review_runs(c, cli, parsed, LLM(log=log))

    def reviser(c: Contribution, feedback: str):
        return make_creator(
            c, auto=True, critic_rounds=getattr(args, "critic_rounds", 2),
            gates=_gate_runner(args), log=log,
        ).revise(feedback)

    return run_reviewer, reviser


def cmd_revise(args: argparse.Namespace, cli: ShipdCli) -> int:
    """Rework a returned submission from the reviewer's feedback."""
    from contribute.shipd_cli import extract_feedback

    c = load_contribution(args.id)
    if c.stage == "verifying":
        _print("Shipd is verifying this submission. Resume it with run to check the result.")
        return 1
    if args.feedback_file:
        feedback = open(args.feedback_file, encoding="utf-8").read().strip()
    elif c.challenge_id:
        feedback = extract_feedback(cli.problems_view(c.challenge_id)) or extract_feedback(
            cli.checks_view(c.challenge_id)
        )
    else:
        feedback = ""
    if not feedback:
        _print("✗ No feedback found on Shipd; pass --feedback-file with the reviewer's notes.")
        return 1
    if c.stage != "revising":
        c.revisions.append({"status": "manual", "feedback": feedback, "content": c.pushed_hash})
        c.advance("revising", "revision requested")
        c.save()
    result = make_creator(
        c, auto=True, critic_rounds=args.critic_rounds, gates=_gate_runner(args)
    ).revise(feedback)
    _print(f"\n{'✓' if result.ok else '✗'} {result.message}")
    if result.ok:
        _print(f"Next: ./run.sh --mode contributor run {c.id}   (pushes the revision, re-runs checks and rollouts)")
    return 0 if result.ok else 1


def follow_up_submitted(cli: ShipdCli) -> list[Contribution]:
    """Mark accepted submissions; return the ones sent back for changes."""
    from contribute.shipd_cli import challenge_status

    returned = []
    for c in list_contributions():
        if c.stage != "submitted" or not c.challenge_id:
            continue
        try:
            view = cli.problems_view(c.challenge_id)
            status = challenge_status(view)
        except ShipdCliError as exc:
            _print(f"! Could not check {c.id} on Shipd ({exc}); skipping it today.")
            continue
        if submit_verification(view)[0] == "verifying":
            c.advance("verifying", "Shipd is still verifying the submission")
            c.save()
            returned.append(c)
        elif status == "accepted":
            c.reach("accepted", "accepted on Shipd")
            c.save()
            _print(f"✓ {c.id} was accepted.")
        elif status in ("returned", "draft"):
            _print(f"↺ {c.id} came back for changes; it goes first today.")
            returned.append(c)
    return returned


def cmd_clean(args: argparse.Namespace, cli: ShipdCli) -> int:
    """Free the disk a contribution uses: clone, downloads, dev image, build caches."""
    if args.interrupted:
        release_after_interrupt(list_contributions(), log=_print)
        return 0
    if args.ids:
        targets = [load_contribution(i) for i in args.ids]
    else:
        targets = [c for c in list_contributions() if c.stage in FINISHED_STAGES]
    if not targets:
        _print("Nothing to clean: no submitted, accepted or abandoned contributions.")
        return 0
    for c in targets:
        release_disk(c, log=_print)
    return 0


def cmd_abandon(args: argparse.Namespace, cli: ShipdCli) -> int:
    """Stop working on contributions for good and free their disk."""
    for c in [load_contribution(i) for i in args.ids]:
        if c.stage in FINISHED_STAGES:
            _print(f"· {c.id} is already {c.stage}.")
            continue
        c.reach("abandoned", args.reason)
        c.save()
        _print(f"✓ Abandoned {c.id}" + (f" (draft {c.challenge_id} stays on Shipd)" if c.challenge_id else ""))
        release_disk(c, log=_print, prune_build_cache=False)
    return 0


def cmd_create(args: argparse.Namespace, cli: ShipdCli) -> int:
    """Agents write the content (idea → Dockerfile → prompt → solution → tests)."""
    c = load_contribution(args.id)
    if c.stage == "verifying":
        _print("Shipd is verifying this submission. Resume it with run to check the result.")
        return 1
    if is_blocked(c.repo):
        _print(f"✗ {c.repo} is on Shipd's blocklist.")
        return 1
    result = make_creator(
        c, auto=args.auto, critic_rounds=args.critic_rounds, gates=_gate_runner(args)
    ).run()
    _print(f"\n{'✓' if result.ok else '✗'} {result.message}")
    if result.ok:
        _print(f"Next: ./run.sh --mode contributor run {c.id} --auto")
    return 0 if result.ok else 1


def cmd_list(args: argparse.Namespace, cli: ShipdCli) -> int:
    contributions = list_contributions()
    if not contributions:
        _print("No contributions yet. Start one: ./run.sh --mode contributor new owner/name")
        return 0
    for c in contributions:
        flag = tui.paint("  [repo now BLOCKED]", tui.RED) if is_blocked(c.repo) else ""
        challenge = c.challenge_id or "not on Shipd yet"
        step = tui.STAGE_STEPS.get(c.stage, "")
        where = "accepted" if c.stage == "accepted" else tui.STEP_LABELS.get(step, c.stage)
        _print(
            f"  {c.id}  {c.stage:<14} {where:<12} {c.tokens_spent():>5g} tokens  {challenge}{flag}"
        )
    return 0


def cmd_status(args: argparse.Namespace, cli: ShipdCli) -> int:
    c = load_contribution(args.id)
    _print(f"{c.id}: {c.repo} @ {c.base_commit[:12]}  stage={c.stage}")
    if is_blocked(c.repo):
        _print(
            "  ! This repo is now on Shipd's blocklist. Only a task worked on in "
            "the past 30 days can still be accepted, within 21 days of the notice."
        )
    missing = c.missing_artifacts()
    _print(f"  content: {'complete' if not missing else 'missing ' + ', '.join(missing)}")
    _print(f"  Shipd tokens spent: {c.tokens_spent():g}")
    if c.last_blocker:
        _print("  Last stop:\n    " + c.last_blocker.replace("\n", "\n    "))
    if c.batch_failure and c.batch_failure == artifacts_hash(c):
        _print("  Auto batch skipped this attempt after a local failure. Run create or update its artifacts to retry.")
    if c.rollouts:
        _print("  rollouts:\n    " + format_tally(c.rollout_runs()).replace("\n", "\n    "))
    if not c.challenge_id:
        return 0
    view = cli.checks_view(c.challenge_id)
    _print(f"\n  Shipd readiness for {c.challenge_id}:")
    for criterion in readiness_criteria(view):
        mark = STATUS_MARKS.get(criterion.status.lower(), "·")
        detail = f"  ({criterion.detail})" if criterion.detail else ""
        stale = "  [stale]" if criterion.stale else ""
        _print(f"    {mark} {criterion.label}{detail}{stale}")
    _print(f"  can submit: {'yes' if can_submit(view) else 'no'}")
    return 0


def cmd_push(args: argparse.Namespace, cli: ShipdCli) -> int:
    """Create the Shipd draft from artifacts/, or save edits to it (free)."""
    c = load_contribution(args.id)
    if c.stage == "verifying":
        _print("Shipd is verifying this submission. Resume it with run to check the result.")
        return 1
    if is_blocked(c.repo):
        _print(f"✗ {c.repo} is on Shipd's blocklist; new submissions are not accepted.")
        return 1
    missing = c.missing_artifacts()
    if missing:
        _print(f"✗ Missing content files in {c.artifacts_dir}: {', '.join(missing)}")
        return 1
    if c.challenge_id:
        cli.push(c.challenge_id, c.artifacts_dir)
        c.pushed_hash = artifacts_hash(c)
        _print(f"Saved content to Shipd draft {c.challenge_id}.")
    else:
        payload = cli.create(c.artifacts_dir)
        challenge_id = find_challenge_id(payload)
        if not challenge_id:
            _print(f"✗ Draft created but its id was not found in: {json.dumps(payload)}")
            return 1
        c.challenge_id = challenge_id
        c.pushed_hash = artifacts_hash(c)
        c.reach("drafted", f"draft {challenge_id} created")
        _print(f"Created Shipd draft {challenge_id}.")
    c.save()
    return 0


def cmd_run(args: argparse.Namespace, cli: ShipdCli) -> int:
    """Drive the contribution through Shipd until it is submitted or must stop."""
    c = load_contribution(args.id)
    if not cli.available():
        _print(f"✗ {_driver_name(cli)} not available. {cli.install_hint}")
        return 1
    attach_github_prompt(cli, confirm=confirm, log=_print, open_window=args.open_github_window,
                         wait=args.wait_for_github)
    budget = args.token_budget
    if args.auto and budget is None:
        # Token saver default: one more clean attempt, never more. Lifetime
        # spend counts earlier attempts, so a revision gets its own.
        budget = c.tokens_spent() + minimum_attempt_cost()
    if budget is not None:
        _print(f"Token budget: {budget:g} (spent so far {c.tokens_spent():g}).")
    mode = "auto" if args.auto else "confirm each paid step"
    saver = "one rollout at a time" if args.token_saver else "all rollouts at once"
    _print(f"Mode: {mode}, {saver}, submit {'automatic' if args.auto_submit else 'asks first'}.")

    gate = SpendGate(c, auto=args.auto, budget=budget, confirm=confirm, log=_print,
                     flexible=args.token_budget is None)
    run_reviewer, reviser = llm_hooks(args, cli)
    drafts = DraftPool(cli, draft_ids(args.draft), discover=False)
    pipeline = Pipeline(
        c,
        cli,
        gate,
        auto_submit=args.auto_submit,
        token_saver=args.token_saver,
        gates=_gate_runner(args),
        run_reviewer=run_reviewer,
        reviser=reviser,
        cleanup=lambda c: release_disk(c, log=_print, prune_build_cache=False),
        wait_timeout_min=args.wait_timeout,
        confirm=confirm,
        log=_print,
        adopt_draft=drafts.take,
    )
    outcome = pipeline.run()
    _print(f"\n{'✓' if outcome.ok else '■'} {outcome.message}")
    for option in outcome.options:
        _print(f"  - {option}")
    _print(f"Shipd tokens spent on this contribution: {c.tokens_spent():g}")
    return 0 if outcome.ok else 1


def _gate_runner(args: argparse.Namespace, *, log=_print):
    return partial(
        run_local_gates, require_docker=not args.skip_docker_gate, repeats=args.flaky_repeats, log=log,
    )


def cmd_gates(args: argparse.Namespace, cli: ShipdCli) -> int:
    """Run the free local gates without touching Shipd."""
    c = load_contribution(args.id)
    results = _gate_runner(args)(c)
    _print(format_gates(results))
    ok = gates_passed(results)
    c.gates = {
        "content": artifacts_hash(c),
        "ok": ok,
        "infrastructure_error": not ok and any(r.infrastructure_error for r in results),
        "results": {r.name: r.status for r in results},
    }
    if ok:
        c.reach("gates_passed", "local gates passed")
    c.save()
    _print(f"\n{'✓ Ready to push' if ok else '✗ Fix the findings above before spending tokens'}.")
    return 0 if ok else 1


FINISHED_STAGES = {"submitted", "accepted", "abandoned"}
# Stages where the content agents still have work to do.
CONTENT_STAGES = {"created", "task_approved", "building"}
ALL_LANGUAGES = list(ALLOWED_LANGUAGES)


def cmd_discover(args: argparse.Namespace, cli: ShipdCli) -> int:
    """Rank eligible repos by depth and list their open, PR-free feature requests."""
    from contribute.discover import discover, format_candidates, save_discovery

    languages = args.language or ALL_LANGUAGES
    used = {c.repo for c in list_contributions()}
    candidates = discover(
        languages,
        per_language=args.per_language,
        min_stars=args.min_stars,
        max_stars=args.max_stars,
        exclude=used,
        log=_print,
    )
    save_discovery(candidates, languages)
    _print("\n" + format_candidates(candidates, top=args.top))
    _print("\nStart one: ./run.sh --mode contributor new owner/name")
    return 0 if any(not c.rejected for c in candidates) else 1


def discovered_repos(need: int, *, used: set[str], log=_print) -> list[str]:
    """Return unused candidates in rank order, including any spare repos."""
    from contribute.discover import cached_repo_ranking, discover_enough, save_discovery

    ranking = [repo for repo in cached_repo_ranking(languages=ALL_LANGUAGES) or [] if repo not in used]
    if len(ranking) < need:
        log("Searching GitHub for repos deep enough for Olympus difficulty…")
        candidates = discover_enough(need, ALL_LANGUAGES, exclude=used, log=log)
        save_discovery(candidates, ALL_LANGUAGES)
        ranking = [c.repo for c in candidates if not c.rejected]
    return ranking


def needs_content(c: Contribution) -> bool:
    if c.stage in {"verifying", "submitted"}:
        return False
    return bool(c.missing_artifacts()) or c.stage in CONTENT_STAGES


def contribution_language(c: Contribution) -> str:
    try:
        return str(json.loads(c.artifact("task.json").read_text(encoding="utf-8")).get("language") or "")
    except (OSError, ValueError):
        return ""


# Batches that may give up on a contribution (every resume failed the same
# way) before batches stop picking it up; `run <id>` still resumes it.
MAX_FAILED_BATCHES = 2
DISCOVERY_ATTEMPTS = 3
DISCOVERY_RETRY_DELAY_SEC = 20


def resumable(c: Contribution) -> bool:
    """Unfinished, not blocklisted, and in a language we still submit."""
    return (
        c.stage not in FINISHED_STAGES
        and not is_blocked(c.repo)
        and contribution_language(c) in ALLOWED_LANGUAGES
        and (not c.batch_failure or c.batch_failure != artifacts_hash(c))
        and c.failed_batches < MAX_FAILED_BATCHES
    )


def ask_submission_count() -> int | None:
    """Ask how many submissions to make (None: no answer, or cancelled)."""
    for _ in range(3):
        answer = ask(
            tui.question("How many submissions would you like to make today?", "a number, q to quit")
        )
        if answer.isdecimal() and int(answer) > 0:
            return int(answer)
        if not answer or answer.lower() in {"q", "quit", "exit"}:
            return None
        _print(tui.paint("  Please enter a whole number greater than 0.", tui.YELLOW))
    return None


def cmd_batch(args: argparse.Namespace, cli: ShipdCli) -> int:
    """Create and solve several submissions at once, one agent per contribution.

    Each worker owns a different clone: it writes that submission (idea,
    Dockerfile, solution, tests) and then drives it through Shipd. Workers
    share only the token budget and the Docker build slot.
    """
    count = args.count or ask_submission_count()
    if not count:
        _print("✗ No submission count (pass `./run.sh --mode contributor batch --count N` when there is no terminal).")
        return 1
    low = free_disk_warning(contributions_dir())
    if low:
        _print(f"! {low}\n  Freeing finished contributions' storage and the Docker build cache…")
        reclaim_disk(list_contributions(), finished=FINISHED_STAGES, log=_print)
        if free_gb(contributions_dir()) < HARD_MIN_FREE_GB:
            _print(f"✗ Still under {HARD_MIN_FREE_GB} GB free: an image build would fill the disk and stop "
                   "the batch midway. Free space first (`./run.sh --mode contributor clean --interrupted` "
                   "clears every contributor image and clone).")
            return 1
    if not cli.available():
        _print(f"✗ {_driver_name(cli)} not available. {cli.install_hint}")
        return 1
    ensure_browser_session(cli)
    problems = batch_preflight(cli)
    if problems:
        for problem in problems:
            _print(f"✗ {problem}")
        return 1

    # Returned submissions first: rework of a near-accepted task beats a new one.
    saved = list_contributions()
    saved.sort(key=lambda c: c.stage != "verifying")
    chosen = []
    attempted_repos: set[str] = set()
    for c in follow_up_submitted(cli) + [c for c in saved if resumable(c)]:
        if len(chosen) == count:
            break
        if c.repo not in attempted_repos:
            chosen.append(c)
            attempted_repos.add(c.repo)
    # New contributions and unfinished content need the LLM: fail before cloning.
    if len(chosen) < count or any(needs_content(c) for c in chosen):
        error = llm_setup_error()
        if error:
            _print(f"✗ The content agents need the LLM: {error}")
            return 1
    repos = args.repos
    if len(chosen) < count and not repos and not args.auto:
        repos = ask(
            f"{count - len(chosen)} more needed. Repos to build them from (owner/name, comma separated), "
            "or Enter to discover deep repos automatically: "
        )
    repo_queue: deque[str] = deque()
    for value in repos.split(","):
        if value.strip():
            try:
                repo_queue.append(normalize_repo(value))
            except ValueError as exc:
                _print(f"! Skipping {value.strip()}: {exc}")
    used_repos = {c.repo for c in saved}
    discovery_exhausted = bool(repos.strip())
    discovery_failures = 0
    repo_lock = threading.Lock()

    per_contribution = minimum_attempt_cost() if args.token_budget_each is None else args.token_budget_each
    total = per_contribution * count if args.token_budget is None else args.token_budget
    shared = SharedBudget(total)
    workers = min(args.parallel or DEFAULT_BATCH_WORKERS, count)
    _print()
    _print(tui.paint("Plan for today", tui.BOLD))
    _print(f"  submissions   {count} ({workers} in parallel)")
    _print(f"  repo retries  {args.repo_retries} per submission")
    _print(f"  token budget  {total:g} shared (≤ {per_contribution:g} each)")
    _print(f"  paid steps    {'auto, within the budget' if args.auto else 'ask each time'}")
    _print(f"  submit        {'automatic' if args.auto_submit else 'ask before each'}")
    for i, c in enumerate(chosen, start=1):
        _print(f"  {i:>2}. {c.repo}  ({c.id})")
    _print()

    board = tui.new_board("Today's batch", budget=lambda: (shared.spent, shared.total))
    drafts = DraftPool(cli, draft_ids(args.drafts), discover=reuse_drafts(), log=board.print)

    # One question on the terminal at a time across workers, with the board
    # hidden while it is asked.
    confirm_lock = threading.Lock()

    def locked_confirm(question: str) -> bool:
        with confirm_lock, board.paused():
            return confirm(question)

    def _locked_pick(ideas: list[dict]) -> int | None:
        with confirm_lock, board.paused():
            return _interactive_pick(ideas)

    attach_github_prompt(cli, confirm=locked_confirm, log=board.print, open_window=args.open_github_window,
                         wait=args.wait_for_github)

    def next_repo() -> str | None:
        nonlocal discovery_exhausted, discovery_failures
        with repo_lock:
            while True:
                while repo_queue:
                    repo = repo_queue.popleft()
                    if repo not in attempted_repos:
                        attempted_repos.add(repo)
                        return repo
                if discovery_exhausted:
                    return None
                excluded = used_repos | attempted_repos
                try:
                    ranked = discovered_repos(workers, used=excluded, log=board.print)
                except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    # One GitHub hiccup must not leave every later slot without a repo.
                    discovery_failures += 1
                    if discovery_failures < DISCOVERY_ATTEMPTS:
                        board.print(f"! GitHub discovery failed ({exc}); trying again "
                                    f"({discovery_failures + 1}/{DISCOVERY_ATTEMPTS})…")
                        if not pause(DISCOVERY_RETRY_DELAY_SEC):
                            continue
                    board.print(f"! GitHub discovery stopped: {exc}")
                    ranked = []
                repo_queue.extend(repo for repo in ranked if repo not in excluded)
                discovery_exhausted = not repo_queue

    # Per contribution, across the resumes of one batch.
    budget_bases: dict[str, float] = {}
    repaired: set[str] = set()

    def work(c: Contribution) -> Outcome:
        board.add(c.id, c.repo, stage=c.stage, tokens=c.tokens_spent)

        def log(message: str) -> None:
            board.log(c.id, message)

        def progress(step: str) -> None:
            board.step(c.id, step)

        try:
            hooks = llm_hooks(args, cli, log=log)

            if needs_content(c):
                # Content first (LLM agents), then the Shipd side.
                created = make_creator(
                    c, auto=args.auto, critic_rounds=args.critic_rounds, gates=_gate_runner(args),
                    log=log, pick=_auto_pick if args.auto else lambda ideas: _locked_pick(ideas),
                    progress=progress,
                ).run()
                if not created.ok:
                    return Outcome(done=True, message=f"Content not ready: {created.message}",
                                   retry_repo=created.retry_repo, transient=created.transient,
                                   early=created.early)

            # Caps are on today's spend: a returned submission already spent
            # its first attempt.
            each = per_contribution if args.auto else args.token_budget_each
            # From the first try: a resume after an interruption must not be
            # granted the whole allowance again on top of what it spent.
            spent_before = budget_bases.setdefault(c.id, c.tokens_spent())
            gate = SpendGate(
                c,
                auto=args.auto,
                budget=None if each is None else spent_before + each,
                confirm=locked_confirm,
                log=log,
                shared=shared,
                flexible=args.token_budget is None and args.token_budget_each is None,
            )
            pipeline = Pipeline(
                c,
                cli,
                gate,
                auto_submit=args.auto_submit,
                token_saver=args.token_saver,
                gates=_gate_runner(args, log=log),
                run_reviewer=hooks[0],
                reviser=hooks[1],
                cleanup=lambda c: release_disk(c, log=log, prune_build_cache=False),
                wait_timeout_min=args.wait_timeout,
                confirm=locked_confirm,
                log=log,
                progress=progress,
                adopt_draft=drafts.take,
            )
            # One automatic check repair per submission, not one per resume.
            pipeline.check_repair_attempted = c.id in repaired
            try:
                return pipeline.run()
            finally:
                if pipeline.check_repair_attempted:
                    repaired.add(c.id)
        except StopRequested as exc:
            return Outcome(done=True, message=str(exc))
        except Exception as exc:  # one failed worker must not take the batch down
            if llm_key_rejected(exc):
                # Every resume and every other slot would fail the same way.
                STOP_REQUESTED.set()
                return Outcome(done=True, message=f"The LLM provider rejected the API key ({type(exc).__name__}). "
                               "Store the right key with ./run.sh --configure-llm, then run again.")
            # Mostly an LLM API, network or Docker error after the SDK's own
            # retries; the work so far is saved, so the slot resumes it.
            return Outcome(done=True, message=f"{type(exc).__name__}: {exc}", transient=True)

    def run_slot(c: Contribution | None) -> list[tuple[Contribution, Outcome]]:
        results = []
        attempt = 0
        early_drops = 0
        while attempt <= args.repo_retries and not STOP_REQUESTED.is_set():
            if c is None:
                error = llm_setup_error()
                if error:
                    board.print(f"✗ Cannot start a new repo: {error}")
                    break
                repo = next_repo()
                if repo is None:
                    break
                try:
                    c = start_contribution(repo, log=board.print)
                except (subprocess.SubprocessError, RuntimeError, OSError, ValueError) as exc:
                    detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else ""
                    board.print(f"! Skipping {repo}: {detail or exc}")
                    attempt += 1
                    continue
                if c is None:
                    attempt += 1
                    continue
            outcome = work(c)
            for retry, delay in enumerate(TRANSIENT_RETRY_DELAYS_SEC, start=1):
                if outcome.ok or not outcome.transient or STOP_REQUESTED.is_set():
                    break
                first_line = outcome.message.strip().splitlines()[0][:160] if outcome.message.strip() else ""
                board.log(c.id, f"Interrupted ({first_line}); resuming in {delay}s "
                                f"({retry}/{len(TRANSIENT_RETRY_DELAYS_SEC)})…")
                if free_disk_warning(contributions_dir()):
                    try:
                        reclaim_disk(list_contributions(), finished=FINISHED_STAGES, log=lambda m: board.log(c.id, m))
                    except OSError as exc:  # another slot is clearing the same directories
                        board.log(c.id, f"Could not free disk space: {exc}")
                if pause(delay):
                    break
                outcome = work(c)
            results.append((c, outcome))
            # An error that comes back on every resume is not an interruption.
            # Unrecorded, the next batches would pick this up first each time.
            failed_batches = c.failed_batches
            if outcome.ok:
                failed_batches = 0
            elif outcome.transient and not STOP_REQUESTED.is_set():
                failed_batches += 1
            if failed_batches != c.failed_batches:
                try:
                    c.failed_batches = failed_batches
                    c.save()
                except OSError as exc:
                    board.print(f"! Could not save the failure for {c.id}: {exc}")
            board.finish(c.id, outcome.ok, outcome.message)
            if outcome.ok or not args.auto or not outcome.retry_repo or c.challenge_id or STOP_REQUESTED.is_set():
                break
            try:
                c.batch_failure = artifacts_hash(c)
                c.save()
            except OSError as exc:
                board.print(f"! Could not save the failure for {c.id}: {exc}")
            # A repo dropped before anything was built cost one scouting pass:
            # it does not use up a retry.
            if outcome.early and early_drops < MAX_EARLY_DROPS:
                early_drops += 1
                board.print(f"↻ {c.repo} had no task worth building. Trying another repo "
                            f"({early_drops}/{MAX_EARLY_DROPS} free replacements)…")
            else:
                if attempt < args.repo_retries:
                    board.print(f"↻ {c.repo} did not pass. Looking for a replacement "
                                f"({attempt + 1}/{args.repo_retries})…")
                attempt += 1
            c = None
        return results

    slots = chosen + [None] * (count - len(chosen))
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        with board:
            futures = [pool.submit(run_slot, slot) for slot in slots]
            try:
                results = [result for future in futures for result in future.result()]
            except KeyboardInterrupt:
                # Graceful: each worker stops at its next model call, Docker
                # run, paid step or Shipd wait; progress is already saved.
                STOP_REQUESTED.set()
                board.print("Stopping: each submission halts at its next step and keeps its progress. "
                            "Ctrl+C again to force (that also clears the Docker and disk storage).")
                try:
                    results = [result for future in futures for result in future.result()]
                except KeyboardInterrupt:
                    os._exit(FORCED_STOP_EXIT)  # scripts/shipd.sh clears the storage on this code
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    _print()
    _print(tui.paint("Today's results", tui.BOLD))
    submitted = 0
    for c, outcome in results:
        submitted += outcome.ok
        if outcome.ok:
            mark = tui.paint("✓", tui.GREEN, tui.BOLD)
        elif outcome.pending:
            mark = tui.paint("○", tui.YELLOW)
        else:
            mark = tui.paint("■", tui.RED, tui.BOLD)
        _print(f"  {mark} {c.repo}  ({c.id}, {c.tokens_spent():g} tokens)")
        for line in outcome.message.splitlines():
            _print(f"      {line}")
        for option in outcome.options:
            _print(f"      - {option}")
    _print(f"\n{submitted}/{count} submitted; {shared.spent:g} of {shared.total:g} shared tokens used.")
    if STOP_REQUESTED.is_set():
        _print("Stopped by request. Run the batch again to resume from the saved steps.")
        return STOPPED_EXIT
    return 0 if submitted == count else 1


def cmd_rollout_plan(args: argparse.Namespace, cli: ShipdCli) -> int:
    c = load_contribution(args.id)
    runs = c.rollout_runs()
    _print(format_tally(runs))
    _print(f"Tokens spent on runs so far: {tokens_spent_on_runs(runs)}")
    decision = plan_next_rollout(runs)
    if decision.action == "run":
        cost = rule_for(decision.agent).cost  # type: ignore[arg-type]
        _print(f"\nNext: 1 {decision.agent} run ({cost} tokens).")
    elif decision.action == "trial_qa":
        _print(f"\nNext: Trial QA. {decision.reason}")
    else:
        _print(f"\nStop ({decision.outcome}): {decision.reason}")
        for option in decision.options:
            _print(f"  - {option}")
    return 0


def cmd_record_run(args: argparse.Namespace, cli: ShipdCli) -> int:
    """Log a rollout result by hand until `runs list` parsing is wired in."""
    c = load_contribution(args.id)
    run = RolloutRun(
        agent=rule_for(args.agent).name,
        passed=args.result == "pass",
        sequence_tokens=args.sequence,
        cheated=args.cheated,
        unfair=args.unfair,
        env_blocked=args.env_blocked,
    )
    c.record_rollout(run)
    c.save()
    _print(f"Recorded {run.agent} {'pass' if run.passed else 'fail'}.")
    return cmd_rollout_plan(args, cli)


def cmd_interactive(args: argparse.Namespace, cli: ShipdCli) -> int:
    """No command: ask how many submissions, then run the whole workflow unattended.

    Discovery, ideas, paid steps and submitting all run without further
    questions (`batch --auto` without --auto-submit still asks before each submit).
    """
    batch = build_parser().parse_args(
        ["--quest", args.quest, "--backend", chosen_backend(args.backend), "batch", "--auto", "--auto-submit"]
    )
    batch.count = ask_submission_count()
    if not batch.count:
        _print("✗ No submission count (pass `./run.sh --mode contributor batch --count N` when there is no terminal).")
        return 1
    return cmd_batch(batch, cli)


# --- argument parsing ---------------------------------------------------------


def nonnegative_int(raw: str) -> int:
    value = int(raw)
    if value < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return value


def positive_int(raw: str) -> int:
    value = nonnegative_int(raw)
    if value == 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return value


def token_limit(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("must be a finite, non-negative number")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="./run.sh --mode contributor",
        description="Build Olympus submissions from GitHub repos and drive them through Shipd.",
    )
    parser.add_argument("--quest", default="olympus")
    parser.add_argument("--backend", choices=BACKENDS, default=None,
                        help="Drive Shipd through the challenge page in a headless browser (default) or the "
                        "Shipd CLI; the setup's choice is saved as SHIPD_BACKEND in .env")
    parser.add_argument("--headed", action="store_true",
                        help="Show the browser window instead of running it headless (browser backend)")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("doctor", help="Check the Shipd sign-in (browser or CLI), gh and Docker")
    sub.add_parser("login", help="Sign in to Shipd once in a visible browser (browser backend)")
    p = sub.add_parser("check-page", help="Check every field and button on a challenge page without spending "
                       "(dialogs are opened and closed, never confirmed; browser backend)")
    p.add_argument("draft", help="Challenge id or page URL")
    p = sub.add_parser("connect-github",
                       help="Open a challenge in a visible browser to connect GitHub for the Scope Gate (one time)")
    p.add_argument("draft", help="Challenge id or page URL (any of your drafts)")

    p = sub.add_parser(
        "discover",
        help="Find repos deep enough for Olympus difficulty, with open feature requests no PR touches",
    )
    p.add_argument("--language", action="append", choices=ALL_LANGUAGES,
                   help="Repeatable; default: every allowed language")
    p.add_argument("--per-language", type=int, default=15)
    p.add_argument("--min-stars", type=int, default=500)
    p.add_argument("--max-stars", type=int, default=60_000,
                   help="Skip the most-used repos (harder to clear duplicates and the Scope Gate)")
    p.add_argument("--top", type=int, default=15)

    p = sub.add_parser("check-repo", help="Check a repo against the blocklist and Olympus bars")
    p.add_argument("repo")

    p = sub.add_parser("new", help="Start a contribution: check the repo and clone it")
    p.add_argument("repo")

    sub.add_parser("list", help="List contributions")

    p = sub.add_parser("status", help="Local state plus Shipd's readiness criteria")
    p.add_argument("id")

    p = sub.add_parser("push", help="Create or update the Shipd draft from artifacts/ (free)")
    p.add_argument("id")

    p = sub.add_parser(
        "run",
        help="Drive a contribution through Shipd (prechecks → … → submit), resumable",
    )
    p.add_argument("id")
    p.add_argument(
        "--auto",
        action="store_true",
        help="Approve paid steps without asking, within --token-budget "
        "(default: the cost of one clean attempt)",
    )
    p.add_argument("--token-budget", type=token_limit, default=None,
                   help="Never let this contribution's Shipd spend exceed N tokens")
    p.add_argument("--auto-submit", action="store_true",
                   help="Also submit without asking once Shipd allows it (irreversible)")
    p.add_argument("--token-saver", action="store_true",
                   help="Launch rollouts one run at a time instead of all at once "
                   "(an early stop saves the unlaunched runs, but it takes ~8x longer)")
    # Launching every rollout at once is now the default.
    p.add_argument("--fast", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--wait-timeout", type=int, default=180,
                   help="Minutes to wait for Shipd jobs per step (default 180)")
    p.add_argument("--draft", default="",
                   help="Fill this existing empty Shipd draft (id or page URL) instead of creating one")
    p.add_argument("--open-github-window", action="store_true",
                   help="When the Scope Gate needs GitHub connected, open the browser window for it "
                   "without asking first (browser backend)")
    p.add_argument("--wait-for-github", action="store_true",
                   help="When the Scope Gate needs GitHub connected, print the challenge link and wait (up to "
                   "30 min) while you connect it in your own browser (browser backend)")

    p = sub.add_parser(
        "batch",
        help="Asks how many submissions to make today, then runs them in parallel",
    )
    p.add_argument("--count", type=positive_int, default=None, help="Submissions to make (asked if omitted)")
    p.add_argument("--parallel", type=positive_int, default=None,
                   help=f"Workers at once (default: {DEFAULT_BATCH_WORKERS})")
    p.add_argument("--repo-retries", type=nonnegative_int, default=DEFAULT_REPO_RETRIES,
                   help="Extra repo attempts per submission (default: 2, 0 disables replacement)")
    p.add_argument("--auto", action="store_true",
                   help="Approve paid steps without asking, within the budgets")
    p.add_argument("--token-budget", type=token_limit, default=None,
                   help="Shared Shipd budget for the whole batch "
                   "(default: one clean attempt per submission)")
    p.add_argument("--token-budget-each", type=token_limit, default=None,
                   help="Cap per submission (default in auto: one clean attempt)")
    p.add_argument("--auto-submit", action="store_true",
                   help="Also submit without asking (irreversible)")
    p.add_argument("--token-saver", action="store_true",
                   help="Launch rollouts one run at a time (slower, early stops save tokens)")
    p.add_argument("--fast", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--wait-timeout", type=int, default=180)
    p.add_argument("--repos", default="",
                   help="owner/name,… to start new contributions from when more are needed")
    p.add_argument("--drafts", default="",
                   help="Existing empty Shipd drafts (ids or page URLs, comma separated) to fill first. "
                   "Untitled empty drafts on the account are reused anyway; SHIPD_REUSE_DRAFTS=0 turns that off")
    p.add_argument("--open-github-window", action="store_true",
                   help="When the Scope Gate needs GitHub connected, open the browser window for it "
                   "without asking first (browser backend)")
    p.add_argument("--wait-for-github", action="store_true",
                   help="When the Scope Gate needs GitHub connected, print the challenge link and wait (up to "
                   "30 min) while you connect it in your own browser (browser backend)")

    p = sub.add_parser(
        "create",
        help="Agents write the content: idea → Dockerfile → prompt → solution → tests, then self-check",
    )
    p.add_argument("id")
    p.add_argument("--auto", action="store_true", help="Take the top-ranked idea without asking")

    p = sub.add_parser("revise", help="Rework a returned submission from the reviewer's feedback")
    p.add_argument("id")
    p.add_argument("--feedback-file", default="",
                   help="Reviewer notes (default: read them from Shipd)")

    p = sub.add_parser("gates", help="Run the free local gates (prechecks + Docker test runs)")
    p.add_argument("id")

    p = sub.add_parser("rollout-plan", help="Show the next rollout step and its cost")
    p.add_argument("id")

    p = sub.add_parser(
        "clean",
        help="Delete clones, Docker images and build caches (default: finished contributions; "
        "artifacts/ is kept, and a later revise fetches the repo again)",
    )
    p.add_argument("ids", nargs="*", help="Contribution ids (default: every finished one)")
    p.add_argument(
        "--interrupted", action="store_true",
        help="After a forced stop: remove every contributor container, image, volume, the build cache, "
        "and all clones and reports, unfinished ones included (run.sh does this on a forced Ctrl+C)",
    )

    p = sub.add_parser("abandon", help="Stop working on contributions for good (batches skip them) and free their disk")
    p.add_argument("ids", nargs="+", help="Contribution ids")
    p.add_argument("--reason", default="abandoned by hand", help="Saved in the contribution's history")

    p = sub.add_parser("record-run", help="Log a rollout result by hand")
    p.add_argument("id")
    p.add_argument("--agent", required=True, choices=["Nova", "Orion", "Vega", "nova", "orion", "vega"])
    p.add_argument("--result", required=True, choices=["pass", "fail"])
    p.add_argument("--sequence", type=int, default=None, help="Sequence length in tokens")
    p.add_argument("--cheated", action="store_true")
    p.add_argument("--unfair", action="store_true")
    p.add_argument("--env-blocked", action="store_true")
    for name in ("create", "batch", "revise"):
        sub.choices[name].add_argument(
            "--critic-rounds", type=nonnegative_int, default=2,
            help="Fix rounds after the Trial-QA-style self-check (default 2)",
        )
    for name in ("run", "batch", "gates", "create", "revise"):
        sp = sub.choices[name]
        sp.add_argument("--skip-docker-gate", action="store_true",
                        help="Allow pushing without the local Docker test run")
        sp.add_argument("--flaky-repeats", type=positive_int, default=3,
                        help="Identical runs per test mode in the flakiness check (default 3)")

    return parser


COMMANDS = {
    "doctor": cmd_doctor,
    "login": lambda args, cli: cmd_login(args, cli),
    "connect-github": lambda args, cli: cmd_connect_github(args, cli),
    "check-page": lambda args, cli: cmd_check_page(args, cli),
    "check-repo": cmd_check_repo,
    "discover": cmd_discover,
    "new": cmd_new,
    "list": cmd_list,
    "status": cmd_status,
    "push": cmd_push,
    "run": cmd_run,
    "batch": cmd_batch,
    "gates": cmd_gates,
    "create": cmd_create,
    "clean": cmd_clean,
    "abandon": cmd_abandon,
    "revise": cmd_revise,
    "rollout-plan": cmd_rollout_plan,
    "record-run": cmd_record_run,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cli = make_shipd(args.quest, args.backend, headed=args.headed)
    handler = COMMANDS.get(args.command or "", cmd_interactive)
    try:
        return handler(args, cli)
    except ShipdCliError as exc:
        _print(f"✗ {exc}" + (f"\n  {exc.hint}" if exc.hint else ""))
        return 1
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        _print(f"✗ {exc}")
        return 1
    except subprocess.CalledProcessError as exc:
        _print(f"✗ {' '.join(map(str, exc.cmd))} failed (exit {exc.returncode})")
        return 1
    except subprocess.TimeoutExpired as exc:
        _print(f"✗ {' '.join(map(str, exc.cmd))} timed out after {exc.timeout:g}s")
        return 1
    finally:
        close = getattr(cli, "close", None)
        if callable(close):
            close()


if __name__ == "__main__":
    raise SystemExit(main())
