# Drive Shipd's challenge page in a headless browser: the same steps and the
# same JSON shapes as contribute/shipd_cli.py, for accounts whose tier has no
# Shipd CLI access.
#
# Writes go through the page itself: inputs, the Language/Category selects,
# the three CodeMirror editors, and the Run Checks / Build Image / Run
# Rollouts / Trial QA / Submit buttons with their confirmation dialogs.
# Reads come from the page's own Convex subscriptions (contribute/convex_tap.py),
# which carry the payloads `shipd … --json` prints, so the pipeline's parsers
# work unchanged. Every paid click is confirmed by Shipd's answer to the call
# the page made: a refusal is exit 1 (nothing charged), a click that started
# nothing is exit 2, a call with no answer is exit 0 (counted as spent).
#
# Playwright's sync API belongs to one thread, so one worker thread owns the
# browser and every call is handed to it; waits poll from the caller's thread.

from __future__ import annotations

import atexit
import json
import os
import queue
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from auth import AUTH_STATE_PATH, REPO_ROOT
from contribute.convex_tap import Call, ConvexTap, refusal_text, started_call
from contribute.shipd_cli import (
    AGENT_RUNS,
    CONTENT_FIELDS,
    DEFAULT_QUEST,
    DEFAULT_WAIT_TIMEOUT_MIN,
    IMAGE_BUILD,
    QUALITY_CHECKS_STEP,
    SCOPE_GATE,
    TRIAL_QA,
    PaidStep,
    ShipdCliError,
    UnconfirmedSpend,
)
from contribute.state import STOP_REQUESTED, raise_if_stopped

SHIPD_ORIGIN = "https://shipd.ai"
DEBUG_DIR = REPO_ROOT / "logs" / "debug-contrib"
INSTALL_HINT = "Install the browser with `./run.sh --setup` (it installs Playwright's Chromium)."
LOGIN_HINT = "Sign in once with a visible browser: ./run.sh --mode contributor login"

# Fields task.json may carry, as the CLI's content.js lists them.
TASK_JSON_FIELDS = (
    "title", "language", "category", "difficulty", "githubRepoUrl", "githubCommitHash",
    "githubIssueUrl", "testOutputMode", "estimatedLOC",
)
# What the page's editor shows (2026-11-22): everything else in task.json or
# the content files is not on the page, so it is not pushed.
PAGE_TEXT_FIELDS = {"title": "Title", "githubCommitHash": "Commit Hash"}
PAGE_SELECT_FIELDS = {"language": "Language", "category": "Category"}
PAGE_EDITORS = {"dockerfile": "Dockerfile", "testPatch": "Test Patch", "solutionPatch": "Solution Patch"}

# The page's quality steps and the checks each runs (its per-check prices:
# 0.5 + 0.5 + 0.5 + 4, then 12 + 2, then 12).
QUALITY_STEPS: tuple[tuple[str, ...], ...] = (
    ("verifyTests", "verifySolution", "verifyFlakiness", "descriptionQuality"),
    ("solutionQuality", "rewardHacking"),
    ("verifyFairness",),
)

# Backend functions each click starts, as the CLI calls them.
PRECHECK_CALLS = ("contributorTokens:runAllChecksWithToken",)
SCOPE_GATE_CALLS = ("scopeGate:triggerScopeGate",)
IMAGE_CALLS = ("dockerImage:buildVersionImage",)
QUALITY_CALLS = ("runDynamicChecks:triggerAllDynamicChecks", "runDynamicChecks:triggerDynamicCheck")
RUN_CALLS = ("runAgentRuns:triggerRuns",)
TRIAL_QA_CALLS = ("fpReview:requestFpCheck",)
SUBMIT_CALLS = ("problems:submitDraft",)

PAGE_LOAD_SEC = 45
# Seconds for the page's subscriptions to arrive after a load.
SETTLE_SEC = 15
CLICK_START_SEC = 20
CALL_ANSWER_SEC = 90
SAVE_SEC = 60
# A page left open this long is reloaded before it is read again.
PAGE_MAX_AGE_SEC = 30 * 60
MAX_OPEN_PAGES = 6
WAIT_POLL_SEC = 10
CONNECT_GITHUB_SEC = 15 * 60

_CHALLENGE_URL_RE = re.compile(r"/challenges/([a-z0-9]{32})(?:[/?#]|$)")
_CANCEL_RE = re.compile(r"^(cancel|close|back|no\b|keep|not now|dismiss)", re.I)


class ShipdBrowserError(ShipdCliError):
    """A browser step that failed, with the CLI's exit-code meaning:
    1 Shipd refused (nothing charged), 2 nothing was started, 0 started but
    no answer, 124 no answer in time."""

    def __init__(self, args: list[str], exit_code: int, output: str, *, hint: str = "") -> None:
        RuntimeError.__init__(self, f"Shipd page ({' '.join(args)}): {output.strip()}")
        self.args_list = args
        self.exit_code = exit_code
        self.output = output
        self.hint = hint


class GitHubNotConnected(ShipdBrowserError):
    def __init__(self, challenge_id: str) -> None:
        super().__init__(
            ["checks", "run-scope-gate", challenge_id], 2,
            "The Scope Gate needs your GitHub account connected to Shipd (a one-time approval).",
            hint=f"Connect it: ./run.sh --mode contributor connect-github {challenge_id} "
            "(or click Connect GitHub on the challenge page in any signed-in browser)",
        )


# --- page scripts -------------------------------------------------------------

# Shared helpers, prepended to every script below. They find a field by its
# label and a button by the card it sits in, and mark the element found with
# data-shipd-agent so Playwright can act on it with real pointer events.
_JS_HELPERS = r"""
const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
const shown = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
const labelText = (l) => norm(l.innerText).replace(/\*/g, '').replace(/learn more/ig, '').trim().toLowerCase();
function findLabel(text) {
  const want = text.toLowerCase();
  const labels = [...document.querySelectorAll('label')];
  return labels.find((l) => labelText(l) === want) || labels.find((l) => labelText(l).startsWith(want)) || null;
}
function fieldControl(text, selector) {
  const label = findLabel(text);
  if (!label) return null;
  if (label.htmlFor) {
    const byId = document.getElementById(label.htmlFor);
    if (byId && byId.matches(selector)) return byId;
  }
  let node = label;
  for (let i = 0; i < 6 && node; i++) {
    node = node.parentElement;
    const found = node && node.querySelector(selector);
    if (found) return found;
  }
  return null;
}
function mark(el, tag) {
  document.querySelectorAll('[data-shipd-agent="' + tag + '"]').forEach((e) => e.removeAttribute('data-shipd-agent'));
  if (el) el.setAttribute('data-shipd-agent', tag);
  return !!el;
}
// The button matching `buttonRe` closest to the element whose text matches
// `anchorRe`: walk up from the anchor to the first ancestor holding one.
function buttonNear(anchorRe, buttonRe) {
  const anchors = [...document.querySelectorAll('h1,h2,h3,h4,h5,h6,p,span,div,button,label')]
    .filter((e) => shown(e) && anchorRe.test(norm(e.innerText)) && norm(e.innerText).length < 80);
  for (const anchor of anchors) {
    let node = anchor;
    for (let i = 0; i < 10 && node; i++) {
      const found = [...node.querySelectorAll('button')].filter((b) => shown(b) && buttonRe.test(norm(b.innerText)));
      if (found.length) return found[0];
      node = node.parentElement;
    }
  }
  return null;
}
"""

_JS_MARK_FIELD = _JS_HELPERS + r"""
([label, selector, tag]) => mark(fieldControl(label, selector), tag)
"""

# Replace a CodeMirror 6 document through its EditorView (exact, one change).
_JS_SET_EDITOR = r"""
([tag, text]) => {
  const editor = document.querySelector('[data-shipd-agent="' + tag + '"]');
  const content = editor && editor.querySelector('.cm-content');
  const view = content && content.cmView && content.cmView.view;
  if (!view) return 'no-view';
  view.dispatch({changes: {from: 0, to: view.state.doc.length, insert: text}});
  return view.state.doc.toString() === text ? 'ok' : 'mismatch';
}
"""

_JS_EDITOR_TEXT = r"""
(tag) => {
  const editor = document.querySelector('[data-shipd-agent="' + tag + '"]');
  const content = editor && editor.querySelector('.cm-content');
  const view = content && content.cmView && content.cmView.view;
  return view ? view.state.doc.toString() : null;
}
"""

# action → the button to click. Returns 'ok', 'disabled', or 'missing'.
_JS_MARK_ACTION = _JS_HELPERS + r"""
([action, index]) => {
  const runRe = /^(run|re-?run|start|retry)\b/i;
  let button = null;
  if (action === 'prechecks') {
    button = buttonNear(/^Plagiarism Review\b/i, /^(run|re-?run) checks\b/i)
      || buttonNear(/^Checks not yet run\b/i, /^(run|re-?run) checks\b/i);
  } else if (action === 'connect-github') {
    button = [...document.querySelectorAll('button')].find((b) => shown(b) && /^connect github\b/i.test(norm(b.innerText)));
  } else if (action === 'scope-gate') {
    button = buttonNear(/^Scope Gate$/i, /^(run|re-?run|start)\b/i);
  } else if (action === 'build-image') {
    button = [...document.querySelectorAll('button')].find((b) => shown(b) && /^(re)?build image\b/i.test(norm(b.innerText)));
  } else if (action === 'quality-step') {
    const heading = [...document.querySelectorAll('h1,h2,h3,h4,h5,h6,p,span,div')]
      .find((e) => shown(e) && /^Quality Checks$/i.test(norm(e.innerText)));
    let node = heading;
    for (let i = 0; i < 10 && node; i++) {
      const steps = [...node.querySelectorAll('button')].filter((b) => shown(b) && /^(run|re-?run) checks\b/i.test(norm(b.innerText)));
      if (steps.length >= 2) { button = steps[index] || null; break; }
      node = node.parentElement;
    }
  } else if (action === 'rollouts') {
    const all = [...document.querySelectorAll('button')].filter((b) => shown(b) && /^run rollouts\b/i.test(norm(b.innerText)));
    button = all.find((b) => !b.disabled) || all[0] || null;
  } else if (action === 'trial-qa') {
    button = buttonNear(/^Trial QA\b/i, runRe);
  } else if (action === 'submit') {
    button = [...document.querySelectorAll('header button, button')].find((b) => shown(b) && /^submit$/i.test(norm(b.innerText)));
  }
  if (!mark(button, 'action')) return 'missing';
  return button.disabled || button.getAttribute('aria-disabled') === 'true' ? 'disabled' : 'ok';
}
"""

# Whether the marked button only opens a dialog (a Radix trigger) rather than acting at once.
_JS_OPENS_DIALOG = r"""
() => {
  let node = document.querySelector('[data-shipd-agent="action"]');
  for (let i = 0; i < 3 && node; i++, node = node.parentElement) {
    if (node.getAttribute('aria-haspopup') === 'dialog') return true;
  }
  return false;
}
"""

# A summary of the page for debug snapshots: buttons, dialogs, field labels.
_JS_PAGE_SUMMARY = _JS_HELPERS + r"""
() => ({
  url: location.pathname,
  title: document.title,
  buttons: [...document.querySelectorAll('button')].filter(shown)
    .map((b) => norm(b.innerText).slice(0, 60) + (b.disabled ? ' [disabled]' : '')).filter(Boolean),
  dialogs: [...document.querySelectorAll('[role=dialog],[role=alertdialog]')].map((d) => norm(d.innerText).slice(0, 2000)),
  labels: [...document.querySelectorAll('label')].map((l) => labelText(l)),
  toasts: [...document.querySelectorAll('[data-sonner-toast],[role=status],[role=alert]')].map((t) => norm(t.innerText).slice(0, 300)),
})
"""

# The rollout dialog's codename rows: set each count input, report what it holds.
_JS_SET_MIX = _JS_HELPERS + r"""
(mix) => {
  const dialog = [...document.querySelectorAll('[role=dialog]')].filter(shown).pop();
  if (!dialog) return {ok: false, reason: 'no dialog'};
  const rows = {};
  for (const name of ['Nova', 'Orion', 'Vega']) {
    const label = [...dialog.querySelectorAll('*')].find((e) => e.children.length === 0 && norm(e.innerText) === name);
    if (!label) continue;
    let node = label;
    for (let i = 0; i < 6 && node && node !== dialog; i++) {
      const input = node.querySelector('input[type=number], input[inputmode=numeric], input[inputmode=decimal]');
      if (input) { rows[name] = input; break; }
      node = node.parentElement;
    }
  }
  if (!Object.keys(rows).length) return {ok: false, reason: 'no count inputs', text: norm(dialog.innerText).slice(0, 1500)};
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  for (const [name, input] of Object.entries(rows)) {
    setter.call(input, String(mix[name] || 0));
    input.dispatchEvent(new Event('input', {bubbles: true}));
    input.dispatchEvent(new Event('change', {bubbles: true}));
  }
  return {ok: true, rows: Object.fromEntries(Object.entries(rows).map(([k, v]) => [k, v.value])),
          text: norm(dialog.innerText).slice(0, 1500)};
}
"""


# --- payload assembly (pure; mirrors the CLI's --json output) -------------------


def content_from_challenge(problem: Mapping[str, Any], version: Mapping[str, Any] | None) -> dict:
    """`problems pull --json`: {"task": {...}, "files": {...}} (CLI content.js)."""
    source = {**problem, **(version or {})}
    task: dict[str, Any] = {}
    if isinstance(problem.get("title"), str):
        task["title"] = problem["title"]
    for key in TASK_JSON_FIELDS:
        if key == "title":
            continue
        value = source.get(key)
        if key == "estimatedLOC":
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                task[key] = value
            continue
        if isinstance(value, str) and value:
            task[key] = value
    files = {
        key: (version or {})[key] for key in CONTENT_FIELDS
        if isinstance((version or {}).get(key), str) and (version or {})[key]
    }
    return {"task": task, "files": files}


def dynamic_check_entries(dynamic_checks: Any) -> dict[str, dict]:
    """runDynamicChecks:getDynamicChecks → {key: check} (CLI model.js)."""
    if not isinstance(dynamic_checks, Mapping):
        return {}
    return {
        key: value for key, value in dynamic_checks.items()
        if not str(key).startswith("_") and isinstance(value, Mapping) and "status" in value
    }


def precheck_stages(results: Any) -> list:
    if isinstance(results, list):
        return results
    if isinstance(results, Mapping):
        return list(results.values())
    return []


def active_jobs(state: Mapping[str, Any], *, now_ms: float | None = None) -> int:
    """What `checks wait` counts as still running (CLI author-checks.js)."""
    checks = dynamic_check_entries(state.get("dynamicChecks"))
    running = sum(1 for c in checks.values() if c.get("status") in ("pending", "running"))
    waiting = len((state.get("checkOrder") or {}).get("waiting") or []) if isinstance(state.get("checkOrder"), Mapping) else 0
    trial = 1 if (state.get("trialQa") or {}).get("state") == "running" else 0
    prechecks = sum(
        1 for stage in precheck_stages(state.get("prechecks"))
        if isinstance(stage, Mapping) and str(stage.get("status", "")).lower() == "pending"
    )
    gate = 1 if (state.get("scopeGate") or {}).get("inFlight") else 0
    build = state.get("build") or {}
    building = 1 if isinstance(build, Mapping) and build.get("status") in ("pending", "running") else 0
    image = state.get("image") or {}
    harbor = image.get("harborStatus") if isinstance(image, Mapping) else None
    rebuild_check = 0
    if harbor == "verifying":
        rebuild_check = 1
    elif harbor not in ("verified", "failed") and isinstance(build, Mapping) and build.get("status") == "completed":
        completed = build.get("completedAt")
        now_ms = time.time() * 1000 if now_ms is None else now_ms
        if isinstance(completed, (int, float)) and now_ms - completed < 60_000:
            rebuild_check = 1
    runs = state.get("agentRuns") if isinstance(state.get("agentRuns"), list) else []
    active_runs = sum(1 for r in runs if isinstance(r, Mapping) and r.get("status") in ("pending", "running"))
    return running + waiting + trial + prechecks + gate + building + rebuild_check + active_runs


def submit_outcome(result: Any) -> str:
    """The CLI's `problems submit --json` outcome for a submitDraft result."""
    return "verifying" if isinstance(result, Mapping) and result.get("verifying") else "submitted"


def _same_saved(key: str, local: Any, saved: Any) -> bool:
    if isinstance(local, str) and isinstance(saved, str):
        a, b = local.replace("\r\n", "\n").strip(), saved.replace("\r\n", "\n").strip()
        if key == "githubRepoUrl":
            return a.lower().rstrip("/").removesuffix(".git") == b.lower().rstrip("/").removesuffix(".git")
        if key in ("language", "category", "githubCommitHash"):
            return a.lower() == b.lower()
        return a == b
    return local == saved


def page_updates(local: Mapping[str, Any], saved: Mapping[str, Any]) -> dict[str, Any]:
    """The editor fields whose saved value differs from ``local``, in the
    order the page needs them (the issue picker opens once a repo is set)."""
    order = (
        "githubRepoUrl", "githubIssueUrl", "githubCommitHash", "title", "description",
        "language", "category", "dockerfile", "testPatch", "solutionPatch",
    )
    return {
        key: local[key] for key in order
        if key in local and local[key] not in (None, "") and not _same_saved(key, local[key], saved.get(key))
    }


def read_content_dir(content_dir: Path) -> dict[str, Any]:
    """task.json + content files → the fields `problems push -d` would send."""
    updates: dict[str, Any] = {}
    task_path = content_dir / "task.json"
    if task_path.is_file():
        task = json.loads(task_path.read_text(encoding="utf-8"))
        if not isinstance(task, dict):
            raise ShipdBrowserError(["problems", "push"], 2, f"{task_path} must hold a JSON object.")
        updates.update({k: v for k, v in task.items() if k in TASK_JSON_FIELDS and v not in (None, "")})
    for key, filename in CONTENT_FIELDS.items():
        path = content_dir / filename
        if path.is_file():
            updates[key] = path.read_text(encoding="utf-8")
    return updates


# --- browser worker -------------------------------------------------------------


@dataclass
class _Tab:
    page: Any
    tap: ConvexTap
    opened_at: float = field(default_factory=time.monotonic)


class _Worker:
    """One thread that owns Playwright; every call runs there in turn."""

    def __init__(self) -> None:
        self._jobs: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def call(self, fn: Callable[[], Any]) -> Any:
        if threading.current_thread() is self._thread:
            return fn()
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="shipd-browser", daemon=True)
                self._thread.start()
        done = threading.Event()
        box: dict[str, Any] = {}
        self._jobs.put((fn, done, box))
        done.wait()
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def stop(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            done = threading.Event()
            self._jobs.put((None, done, {}))
            done.wait(timeout=30)

    def _loop(self) -> None:
        while True:
            fn, done, box = self._jobs.get()
            if fn is None:
                done.set()
                return
            try:
                box["value"] = fn()
            except BaseException as exc:  # handed back to the caller's thread
                box["error"] = exc
            finally:
                done.set()


class ShipdBrowser:
    """The ShipdCli interface, carried out on shipd.ai in Chromium."""

    backend = "browser"
    install_hint = INSTALL_HINT

    def __init__(
        self,
        *,
        quest: str = DEFAULT_QUEST,
        headless: bool | None = None,
        auth_state_path: Path = AUTH_STATE_PATH,
        use_general_tokens: bool | None = None,
        sleep: Callable[[float], None] | None = None,
        log: Callable[[str], None] | None = None,
        on_github_needed: Callable[[str], bool] | None = None,
        lightweight: bool | None = None,
        setup_context: Callable[[Any], None] | None = None,
        origin: str = SHIPD_ORIGIN,
    ) -> None:
        self.quest = quest
        self.origin = origin.rstrip("/")
        if headless is None:
            headless = os.getenv("SHIPD_BROWSER_HEADED", "").strip().lower() not in {"1", "true", "yes"}
        self.headless = headless
        # Skip images/fonts/media when nobody watches the window.
        self.lightweight = headless if lightweight is None else lightweight
        # Called with each new browser context (tests route a fake shipd.ai here).
        self.setup_context = setup_context
        self.auth_state_path = auth_state_path
        if use_general_tokens is None:
            use_general_tokens = os.getenv("SHIPD_USE_GENERAL_TOKENS", "").strip().lower() in {"1", "true", "yes"}
        self.use_general_tokens = use_general_tokens
        self.sleep = sleep or (lambda seconds: STOP_REQUESTED.wait(seconds))
        self.log = log or (lambda message: None)
        # Asked when the Scope Gate shows Connect GitHub; True once connected.
        self.on_github_needed = on_github_needed
        self._worker = _Worker()
        self._playwright = None
        self._browser = None
        self._context = None
        self._tabs: OrderedDict[str, _Tab] = OrderedDict()
        self._warned: set[str] = set()
        atexit.register(self.close)

    @property
    def base_url(self) -> str:
        return f"{self.origin}/quests/{self.quest}"

    def challenge_url(self, challenge_id: str) -> str:
        return f"{self.base_url}/challenges/{challenge_id}"

    def where(self, challenge_id: str, what: str = "checks") -> str:
        return f"the challenge page {self.challenge_url(challenge_id)}"

    # --- lifecycle ------------------------------------------------------------

    def available(self) -> bool:
        try:
            import playwright.sync_api  # noqa: F401
        except ImportError:
            return False
        return True

    def close(self) -> None:
        def shut() -> None:
            self._save_state()
            for tab in self._tabs.values():
                try:
                    tab.page.close()
                except Exception:
                    pass
            self._tabs.clear()
            for closer in (self._context, self._browser):
                try:
                    if closer is not None:
                        closer.close()
                except Exception:
                    pass
            if self._playwright is not None:
                try:
                    self._playwright.stop()
                except Exception:
                    pass
            self._playwright = self._browser = self._context = None

        if self._playwright is not None:
            try:
                self._worker.call(shut)
            except Exception:
                pass
        self._worker.stop()

    def _start(self) -> None:
        if self._context is not None:
            return
        from playwright.sync_api import sync_playwright

        from browser.session import create_browser_context, launch_lightweight_browser

        self._playwright = sync_playwright().start()
        self._browser = launch_lightweight_browser(self._playwright, headless=self.headless)
        self._context = create_browser_context(self._browser, auth_state_path=self.auth_state_path)
        self._context.set_default_timeout(20_000)
        if self.setup_context is not None:
            self.setup_context(self._context)

    def _reset(self) -> None:
        """Drop the browser session (on the worker thread) so the next call relaunches it."""
        for closer in [tab.page for tab in self._tabs.values()] + [self._context, self._browser]:
            try:
                if closer is not None:
                    closer.close()
            except Exception:
                pass
        self._tabs.clear()
        try:
            if self._playwright is not None:
                self._playwright.stop()
        except Exception:
            pass
        self._playwright = self._browser = self._context = None

    def _save_state(self) -> None:
        if self._context is None:
            return
        try:
            self.auth_state_path.parent.mkdir(parents=True, exist_ok=True)
            self._context.storage_state(path=str(self.auth_state_path))
        except Exception:
            pass

    def _run(self, fn: Callable[[], Any]) -> Any:
        """Run ``fn`` on the browser thread, mapping Playwright trouble to a
        transient error (the page did not load, the browser crashed)."""

        def guarded() -> Any:
            self._start()
            try:
                return fn()
            except ShipdCliError:
                raise
            except Exception as exc:
                from playwright.sync_api import Error as PlaywrightError

                if isinstance(exc, PlaywrightError):
                    if self._browser is None or not self._browser.is_connected() or re.search(
                        r"closed|crash|disconnected|Target page", str(exc), re.I
                    ):
                        # A crashed or closed Chromium: the next call starts a fresh one.
                        self._reset()
                    raise ShipdBrowserError(["browser"], 124, f"browser step failed: {str(exc).splitlines()[0]}") from exc
                raise

        return self._worker.call(guarded)

    # --- pages ------------------------------------------------------------------

    def _new_tab(self) -> _Tab:
        page = self._context.new_page()
        page.set_default_navigation_timeout(PAGE_LOAD_SEC * 1000)
        tap = ConvexTap()

        def on_socket(ws) -> None:
            if "convex" not in ws.url:
                return
            tap.sockets_open += 1
            ws.on("framesent", tap.on_sent)
            ws.on("framereceived", tap.on_received)
            ws.on("close", lambda _ws: setattr(tap, "sockets_open", max(0, tap.sockets_open - 1)))

        page.on("websocket", on_socket)
        if self.lightweight:
            from browser.session import configure_lightweight_page

            configure_lightweight_page(page)
        return _Tab(page=page, tap=tap)

    def _goto(self, tab: _Tab, url: str) -> None:
        tab.page.goto(url, wait_until="domcontentloaded")
        if "sign-in" in tab.page.url:
            self._sign_in(tab.page)
            tab.page.goto(url, wait_until="domcontentloaded")
            if "sign-in" in tab.page.url:
                raise ShipdBrowserError(["login"], 2, "Sign-in did not complete.", hint=LOGIN_HINT)
        tab.opened_at = time.monotonic()

    @property
    def sign_in_url(self) -> str:
        # Back to the quest dashboard: a contributor may not have the reviews page
        # the reviewer's sign-in (auth.SIGN_IN_URL) waits for.
        return f"{self.base_url}/sign-in?redirect=%2F"

    def _sign_in(self, page, *, headed: bool | None = None, otp: Callable[..., str] | None = None) -> None:
        """Email-code sign-in as the contributor. Headless it reads the code
        from the mailbox (AUTH_EMAIL + AUTH_PASSWORD, an IMAP app password);
        in a visible window the person may type it instead."""
        from auth import (
            enter_verification_code, fetch_otp_from_imap, load_auth_config, submit_email,
            wait_for_verification_input,
        )

        headed = (not self.headless) if headed is None else headed
        config = load_auth_config()
        if not headed and not (config.auth_email and config.auth_password):
            raise ShipdBrowserError(
                ["login"], 2,
                "The browser session is not signed in to Shipd, and headless sign-in needs AUTH_EMAIL and "
                "AUTH_PASSWORD (an IMAP app password for that mailbox) in .env.",
                hint=LOGIN_HINT,
            )
        self.log("Signing in to Shipd…")
        page.goto(self.sign_in_url, wait_until="domcontentloaded")
        if "sign-in" not in page.url:
            return  # the saved session was still good
        timeout_ms = 300_000 if headed else 90_000
        if config.auth_email:
            submit_email(page, config.auth_email)
            since = time.time()
            wait_for_verification_input(page)
            if config.auth_password:
                code = (otp or fetch_otp_from_imap)(
                    mailbox_email=config.auth_email, password=config.auth_password,
                    imap_host=config.imap_host, imap_port=config.imap_port,
                    since_epoch=since, otp_sender=config.otp_sender,
                )
                enter_verification_code(page, code)
            else:
                print("Enter the code Shipd emailed you in the browser window…", flush=True)
        else:
            print("Sign in to Shipd in the browser window…", flush=True)
        try:
            page.wait_for_url(lambda url: "sign-in" not in url, timeout=timeout_ms)
        except Exception as exc:
            raise ShipdBrowserError(["login"], 2, "Sign-in did not complete (the code may have expired).",
                                    hint=LOGIN_HINT) from exc
        self.auth_state_path.parent.mkdir(parents=True, exist_ok=True)
        page.context.storage_state(path=str(self.auth_state_path))

    def _pump(self, tab: _Tab, ms: int = 250) -> None:
        """Let Playwright deliver the socket frames that arrived meanwhile."""
        tab.page.wait_for_timeout(ms)

    def _tab(self, key: str, url: str, *, ready: Callable[[_Tab], bool], what: list[str]) -> _Tab:
        tab = self._tabs.get(key)
        if tab is not None:
            self._tabs.move_to_end(key)
            stale = time.monotonic() - tab.opened_at > PAGE_MAX_AGE_SEC
            if not stale and tab.tap.sockets_open > 0 and not tab.page.is_closed():
                self._pump(tab)
                if ready(tab):
                    return tab
            try:
                tab.page.close()
            except Exception:
                pass
            del self._tabs[key]
        while len(self._tabs) >= MAX_OPEN_PAGES:
            _, old = self._tabs.popitem(last=False)
            try:
                old.page.close()
            except Exception:
                pass
        tab = self._new_tab()
        self._tabs[key] = tab
        self._goto(tab, url)
        deadline = time.monotonic() + PAGE_LOAD_SEC
        while not ready(tab):
            if time.monotonic() > deadline:
                self._snapshot(tab, key, "load")
                raise ShipdBrowserError(
                    what, 124,
                    f"{url} did not load its data in {PAGE_LOAD_SEC}s (loaded: "
                    f"{', '.join(tab.tap.subscribed()) or 'nothing'}).",
                )
            self._pump(tab, 300)
        return tab

    def _challenge(self, challenge_id: str, what: list[str]) -> tuple[_Tab, dict, dict]:
        """The challenge page, its problem and its latest version."""
        def loaded(tab: _Tab) -> bool:
            return tab.tap.has("problems:getWithLatestVersion", problemId=challenge_id)

        tab = self._tab(challenge_id, self.challenge_url(challenge_id), ready=loaded, what=what)
        problem = tab.tap.value("problems:getWithLatestVersion", problemId=challenge_id)
        if not isinstance(problem, Mapping):
            raise ShipdBrowserError(what, 2, f"Challenge not found: {challenge_id}")
        version = problem.get("latestVersion")
        if not isinstance(version, Mapping):
            raise ShipdBrowserError(what, 2, "No version found.")
        return tab, dict(problem), dict(version)

    def _settle(self, tab: _Tab, wanted: list[tuple[str, dict]], *, seconds: float = SETTLE_SEC) -> None:
        """Wait (briefly) until the page has loaded each wanted query."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if all(tab.tap.has(name, **match) for name, match in wanted):
                return
            self._pump(tab, 300)
        missing = [name for name, match in wanted if not tab.tap.has(name, **match)]
        new = [name for name in missing if name not in self._warned]
        if new:
            self._warned.update(new)
            self.log(f"The challenge page did not load {', '.join(new)}; reading those as not started.")

    def _value(self, tab: _Tab, name: str, **match: Any) -> Any:
        """A query's value for this version, or the page's only one for it."""
        found = tab.tap.find(name, **match)
        if found is None and match:
            found = tab.tap.find(name)
        return None if found is None else found.value

    # --- debug ------------------------------------------------------------------

    def _snapshot(self, tab: _Tab, key: str, step: str) -> Path | None:
        """Screenshot + page summary + Convex traffic, for a failed step."""
        try:
            DEBUG_DIR.mkdir(parents=True, exist_ok=True)
            stem = DEBUG_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{key[:12]}-{step}"
            tab.page.screenshot(path=str(stem.with_suffix(".png")), full_page=True)
            summary = tab.page.evaluate(_JS_PAGE_SUMMARY)
            summary["subscribed"] = tab.tap.subscribed()
            summary["calls"] = [
                {"fn": c.name, "answered": c.answered, "success": c.success, "error": c.error[:300]}
                for c in tab.tap.calls[-20:]
            ]
            stem.with_suffix(".json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
            self.log(f"Saved a snapshot of the page: {stem}.png")
            return stem
        except Exception:
            return None

    # --- reads ------------------------------------------------------------------

    def whoami(self) -> Any:
        def read() -> dict:
            tab = self._tab("dashboard", f"{self.base_url}/", ready=lambda t: t.tap.sockets_open > 0
                            or t.page.url.rstrip("/").endswith(self.quest), what=["whoami"])
            self._pump(tab, 500)
            name = tab.page.evaluate(
                "() => (window.Clerk && window.Clerk.user && (window.Clerk.user.username || "
                "window.Clerk.user.fullName)) || ''"
            )
            return {"authenticated": True, "username": name or "?", "edition": "browser", "daysLeft": None}

        return self._run(read)

    def problems_list(self, *, status: str | None = None, limit: int | None = None) -> Any:
        def read() -> list:
            tab = self._tab("dashboard", f"{self.base_url}/", ready=lambda t: t.tap.sockets_open > 0,
                            what=["problems", "list"])
            self._settle(tab, [("problems:listByUser", {})], seconds=10)
            problems = tab.tap.value("problems:listByUser")
            if not isinstance(problems, list):
                # The dashboard's own links when it reads the list another way.
                problems = tab.page.evaluate(r"""() => [...document.querySelectorAll('a[href*="/challenges/"]')]
                    .map(a => ({href: a.getAttribute('href'), text: (a.innerText || '').replace(/\s+/g, ' ').trim()}))""")
                problems = [
                    {"_id": m.group(1), "title": item["text"].split(" Draft")[0].strip(),
                     "status": "draft" if re.search(r"\bdraft\b", item["text"], re.I) else ""}
                    for item in problems if (m := _CHALLENGE_URL_RE.search(item.get("href") or ""))
                ]
            items = [p for p in problems if isinstance(p, Mapping)]
            if status:
                items = [p for p in items if str(p.get("status", "")).lower() == status.lower()]
            items.sort(key=lambda p: p.get("_creationTime") or 0, reverse=True)
            return items[: limit or 30]

        return self._run(read)

    def problems_view(self, challenge_id: str) -> Any:
        what = ["problems", "view", challenge_id]

        def read() -> dict:
            tab, problem, version = self._challenge(challenge_id, what)
            vid = version.get("_id")
            self._settle(tab, [
                ("stages:getValidationResults", {"versionId": vid}),
                ("runDynamicChecks:getDynamicChecks", {"versionId": vid}),
                ("submissionReadiness:getSubmissionReadiness", {"problemId": challenge_id}),
            ])
            return {
                **problem,
                "checks": {
                    "stages": self._value(tab, "stages:getValidationResults", versionId=vid),
                    "dynamicChecks": self._value(tab, "runDynamicChecks:getDynamicChecks", versionId=vid),
                    "trialQa": self._value(tab, "fpReview:getFpCheckForVersion", versionId=vid),
                    "readiness": self._value(tab, "submissionReadiness:getSubmissionReadiness", problemId=challenge_id),
                },
                "rolloutCriteria": self._value(tab, "runAgentRuns:getAgentRunCriteria", versionId=vid),
                "submitVerification": self._value(tab, "deliveryVerify:getSubmitVerification", problemId=challenge_id),
            }

        return self._run(read)

    def _checks(self, tab: _Tab, challenge_id: str, version: Mapping) -> dict:
        vid = version.get("_id")
        self._settle(tab, [
            ("stages:getValidationResults", {"versionId": vid}),
            ("scopeGate:getScopeGate", {"versionId": vid}),
            ("runDynamicChecks:getDynamicChecks", {"versionId": vid}),
            ("fpReview:getFpCheckForVersion", {"versionId": vid}),
            ("submissionReadiness:getSubmissionReadiness", {"problemId": challenge_id}),
        ])
        return {
            "version": version.get("version"),
            "prechecks": self._value(tab, "stages:getValidationResults", versionId=vid),
            "scopeGate": self._value(tab, "scopeGate:getScopeGate", versionId=vid),
            "dynamicChecks": self._value(tab, "runDynamicChecks:getDynamicChecks", versionId=vid),
            "trialQa": self._value(tab, "fpReview:getFpCheckForVersion", versionId=vid),
            "readiness": self._value(tab, "submissionReadiness:getSubmissionReadiness", problemId=challenge_id),
        }

    def checks_view(self, challenge_id: str) -> Any:
        def read() -> dict:
            tab, _, version = self._challenge(challenge_id, ["checks", "view", challenge_id])
            return self._checks(tab, challenge_id, version)

        return self._run(read)

    def _image(self, tab: _Tab, version: Mapping) -> dict:
        vid = version.get("_id")
        self._settle(tab, [("dockerImage:getImageStatus", {"versionId": vid})], seconds=8)
        return {
            "version": version.get("version"),
            "image": self._value(tab, "dockerImage:getImageStatus", versionId=vid),
            "build": self._value(tab, "dockerImage:getLatestBuildJobForVersion", versionId=vid),
            "gate": self._value(tab, "dockerImage:getImageBuildGate", versionId=vid),
        }

    def image_status(self, challenge_id: str) -> Any:
        def read() -> dict:
            tab, _, version = self._challenge(challenge_id, ["image", "status", challenge_id])
            return self._image(tab, version)

        return self._run(read)

    def runs_list(self, challenge_id: str) -> Any:
        def read() -> list:
            tab, _, version = self._challenge(challenge_id, ["runs", "list", challenge_id])
            vid = version.get("_id")
            self._settle(tab, [("runAgentRuns:getAgentRuns", {"versionId": vid})], seconds=8)
            runs = self._value(tab, "runAgentRuns:getAgentRuns", versionId=vid)
            return runs if isinstance(runs, list) else []

        return self._run(read)

    def runs_presets(self, challenge_id: str) -> Any:
        def read() -> Any:
            tab, _, version = self._challenge(challenge_id, ["runs", "presets", challenge_id])
            return self._value(tab, "runAgentRuns:getRunPresets", versionId=version.get("_id"))

        return self._run(read)

    def runs_download(self, challenge_id: str, run_id: str, dest: Path) -> Any:
        raise ShipdBrowserError(
            ["runs", "download", challenge_id], 2,
            "Run trajectories are only downloadable with the Shipd CLI; the review uses the run summaries.",
        )

    def content(self, challenge_id: str) -> Any:
        def read() -> dict:
            _, problem, version = self._challenge(challenge_id, ["problems", "pull", challenge_id])
            return content_from_challenge(problem, version)

        return self._run(read)

    def pull(self, challenge_id: str, dest: Path) -> Any:
        content = self.content(challenge_id)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "task.json").write_text(json.dumps(content["task"], indent=2) + "\n", encoding="utf-8")
        for key, filename in CONTENT_FIELDS.items():
            if key in content["files"]:
                (dest / filename).write_text(content["files"][key], encoding="utf-8")
        return f"Pulled {challenge_id} into {dest}"

    def _state(self, challenge_id: str) -> dict:
        """Everything `checks wait --json` reports, from the open page."""
        def read() -> dict:
            tab, _, version = self._challenge(challenge_id, ["checks", "wait", challenge_id])
            vid = version.get("_id")
            state = self._checks(tab, challenge_id, version)
            image = self._image(tab, version)
            state.update({
                "build": image["build"],
                "image": image["image"],
                "agentRuns": self._value(tab, "runAgentRuns:getAgentRuns", versionId=vid),
                "checkOrder": self._value(tab, "runDynamicChecks:getCheckOrder", versionId=vid),
            })
            return state

        return self._run(read)

    def wait(self, challenge_id: str, *, timeout_min: int = DEFAULT_WAIT_TIMEOUT_MIN) -> Any:
        deadline = time.monotonic() + timeout_min * 60
        while True:
            raise_if_stopped()
            state = self._state(challenge_id)
            if active_jobs(state) == 0:
                state.pop("checkOrder", None)
                return state
            if time.monotonic() >= deadline:
                raise ShipdBrowserError(["checks", "wait", challenge_id], 1, "Timed out waiting for checks.")
            self.sleep(min(WAIT_POLL_SEC, max(1.0, deadline - time.monotonic())))

    # --- content ------------------------------------------------------------------

    def _editable(self, problem: Mapping, version: Mapping, what: list[str]) -> None:
        if str(problem.get("status", "draft")).lower() != "draft":
            raise ShipdBrowserError(what, 1, f"The challenge is {problem.get('status')}, not a draft.")
        if version.get("isLocked"):
            raise ShipdBrowserError(what, 1, "The latest version is locked; unlock it on the page to edit.")

    def _fill(self, tab: _Tab, key: str, value: Any, what: list[str]) -> None:
        page = tab.page
        value = str(value)
        if key in PAGE_EDITORS:
            if not page.evaluate(_JS_MARK_FIELD, [PAGE_EDITORS[key], ".cm-editor", "field"]):
                raise ShipdBrowserError(what, 2, f"No {PAGE_EDITORS[key]} editor on the page.")
            result = page.evaluate(_JS_SET_EDITOR, ["field", value])
            if result != "ok":
                # No EditorView handle: replace the text the way a person would.
                content = page.locator('[data-shipd-agent="field"] .cm-content')
                content.click()
                page.keyboard.press("ControlOrMeta+a")
                page.keyboard.press("Delete")
                page.keyboard.insert_text(value)
            return
        if key in PAGE_SELECT_FIELDS:
            if not page.evaluate(_JS_MARK_FIELD, [PAGE_SELECT_FIELDS[key], "button[role=combobox], [role=combobox]", "field"]):
                raise ShipdBrowserError(what, 2, f"No {PAGE_SELECT_FIELDS[key]} select on the page.")
            page.locator('[data-shipd-agent="field"]').click()
            option = page.get_by_role("option", name=value, exact=True)
            try:
                option.first.click(timeout=5000)
            except Exception:
                page.keyboard.press("Escape")
                raise ShipdBrowserError(what, 2, f"The {PAGE_SELECT_FIELDS[key]} select has no option {value!r}.")
            return
        if key == "description":
            if not page.evaluate(_JS_MARK_FIELD, ["Task Prompt", "textarea", "field"]):
                raise ShipdBrowserError(what, 2, "No Task Prompt field on the page.")
            page.locator('[data-shipd-agent="field"]').fill(value)
            return
        if key in ("githubRepoUrl", "githubIssueUrl"):
            label = "GitHub Repository URL" if key == "githubRepoUrl" else "GitHub Issue URL"
            if not page.evaluate(_JS_MARK_FIELD, [label, "input", "field"]):
                raise ShipdBrowserError(what, 2, f"No {label} field on the page.")
            field_input = page.locator('[data-shipd-agent="field"]')
            field_input.fill(value)
            page.wait_for_timeout(1500)
            # A search box: pick the suggestion for this URL when it offers one.
            slug = re.sub(r"^https?://github\.com/", "", value).rstrip("/").lower()
            options = page.locator('[role=option], [cmdk-item]')
            picked = False
            for i in range(min(options.count(), 10)):
                text = (options.nth(i).inner_text() or "").lower()
                if slug and slug.split("/issues/")[0] in text or (key == "githubIssueUrl" and slug.rsplit("/", 1)[-1] in text):
                    options.nth(i).click()
                    picked = True
                    break
            if not picked:
                field_input.press("Enter")
            page.wait_for_timeout(300)
            page.keyboard.press("Tab")
            return
        if key in PAGE_TEXT_FIELDS:
            if not page.evaluate(_JS_MARK_FIELD, [PAGE_TEXT_FIELDS[key], "input", "field"]):
                raise ShipdBrowserError(what, 2, f"No {PAGE_TEXT_FIELDS[key]} field on the page.")
            field_input = page.locator('[data-shipd-agent="field"]')
            field_input.fill(value)
            field_input.press("Tab")  # the commit field expands short SHAs on blur

    def _push(self, challenge_id: str, local: Mapping[str, Any], what: list[str]) -> dict:
        tab, problem, version = self._challenge(challenge_id, what)
        self._editable(problem, version, what)
        saved_fields = {**content_from_challenge(problem, version)["task"], **content_from_challenge(problem, version)["files"]}
        updates = page_updates(local, saved_fields)
        if not updates:
            return {"problemId": challenge_id, "versionId": version.get("_id"), "unchanged": True}
        self.log(f"Filling {len(updates)} field(s) on the challenge page: {', '.join(updates)}.")
        mark = tab.tap.mark()
        for key, value in updates.items():
            try:
                self._fill(tab, key, value, what)
            except ShipdCliError:
                self._snapshot(tab, challenge_id, f"fill-{key}")
                raise
            self._pump(tab, 400)
        return self._await_saved(tab, challenge_id, updates, mark, what)

    def _await_saved(self, tab: _Tab, challenge_id: str, updates: Mapping[str, Any], mark: int, what: list[str]) -> dict:
        """Wait until Shipd holds every pushed value (autosave), or report what is off."""
        deadline = time.monotonic() + SAVE_SEC
        differing: list[str] = list(updates)
        while time.monotonic() < deadline:
            self._pump(tab, 700)
            refused = [c for c in tab.tap.calls_after(mark) if c.name == "problems:updateDraft" and c.answered and not c.success]
            if refused:
                self._snapshot(tab, challenge_id, "save")
                raise ShipdBrowserError(what, 1, f"Shipd refused the edit: {refusal_text(refused[-1])}")
            problem = tab.tap.value("problems:getWithLatestVersion", problemId=challenge_id) or {}
            saved = content_from_challenge(problem, problem.get("latestVersion"))
            saved_fields = {**saved["task"], **saved["files"]}
            differing = [key for key, value in updates.items() if not _same_saved(key, value, saved_fields.get(key))]
            pending = [c for c in tab.tap.calls_after(mark) if c.name == "problems:updateDraft" and not c.answered]
            if not differing and not pending:
                version = problem.get("latestVersion") or {}
                return {"problemId": challenge_id, "versionId": version.get("_id")}
        self._snapshot(tab, challenge_id, "save")
        raise ShipdBrowserError(what, 1, f"The page did not save {', '.join(differing)} within {SAVE_SEC}s.")

    def push(self, challenge_id: str, content_dir: Path) -> Any:
        local = read_content_dir(content_dir)
        return self._run(lambda: self._push(challenge_id, local, ["problems", "push", challenge_id]))

    def create(self, content_dir: Path) -> Any:
        local = read_content_dir(content_dir)
        what = ["problems", "create"]

        def make() -> dict:
            tab = self._new_tab()
            # The dashboard's Start Creating button (a link to challenges/new)
            # opens a new draft; the URL is the fallback when it is not shown.
            self._goto(tab, f"{self.base_url}/")
            start = tab.page.get_by_role("link", name=re.compile(r"^(start creating|create challenge)", re.I))
            try:
                start.first.click(timeout=10_000)
            except Exception:
                self._goto(tab, f"{self.base_url}/challenges/new")
            try:
                tab.page.wait_for_url(_CHALLENGE_URL_RE, timeout=30_000)
            except Exception:
                self._snapshot(tab, "new", "create")
                tab.page.close()
                raise ShipdBrowserError(what, 2, "Start Creating did not open a new draft.")
            challenge_id = _CHALLENGE_URL_RE.search(tab.page.url).group(1)
            self._tabs[challenge_id] = tab
            self.log(f"Created draft {challenge_id} on the page.")
            result = self._push(challenge_id, local, what)
            return {**result, "problemId": challenge_id}

        return self._run(make)

    # --- paid steps -----------------------------------------------------------------

    @staticmethod
    def _require(confirmed: bool, step: PaidStep) -> None:
        if not confirmed:
            cost = f"{step.tokens:g} tokens" if step.tokens is not None else "Shipd tokens"
            raise UnconfirmedSpend(f"{step.name} spends {cost}; pass confirmed=True after asking the user.")

    def _confirm_dialog(self, tab: _Tab, *, prefer: str) -> str | None:
        """Click the confirming button of the dialog a click opened, if one did."""
        page = tab.page
        dialog = page.locator('[role="dialog"]:visible, [role="alertdialog"]:visible').last
        try:
            dialog.wait_for(state="visible", timeout=4000)
        except Exception:
            return None
        if self.use_general_tokens:
            toggle = dialog.get_by_label(re.compile(r"general tokens|use tokens", re.I))
            if toggle.count() and not toggle.first.is_checked():
                toggle.first.check()
        buttons = dialog.locator("button")
        candidates = []
        for i in range(buttons.count()):
            button = buttons.nth(i)
            text = " ".join((button.inner_text() or "").split())
            name = text or (button.get_attribute("aria-label") or "")
            if not name or _CANCEL_RE.search(name) or not button.is_enabled() or not button.is_visible():
                continue
            candidates.append((bool(re.search(prefer, name, re.I)), i, name))
        if not candidates:
            return None
        candidates.sort(key=lambda c: (not c[0], -c[1]))
        _, index, name = candidates[0]
        buttons.nth(index).click()
        return name

    def _click(self, challenge_id: str, action: str, what: list[str], expected: tuple[str, ...], *,
               prefer: str = r"run|confirm|start|build|submit|continue|yes|launch|spend", index: int = 0,
               before_confirm: Callable[[_Tab], None] | None = None) -> Call:
        """Click the page's button for ``action``, confirm its dialog, and wait
        for Shipd's answer to the call it made."""
        tab, _, _ = self._challenge(challenge_id, what)
        state = tab.page.evaluate(_JS_MARK_ACTION, [action, index])
        if state != "ok":
            self._snapshot(tab, challenge_id, action)
            raise ShipdBrowserError(what, 2, f"The page's {action} button is {state}.")
        mark = tab.tap.mark()
        tab.page.locator('[data-shipd-agent="action"]').click()
        if before_confirm is not None:
            before_confirm(tab)
        confirmed = self._confirm_dialog(tab, prefer=prefer)
        if confirmed:
            self.log(f"Confirmed “{confirmed}” in the {action} dialog.")
        call = None
        deadline = time.monotonic() + CLICK_START_SEC
        while call is None and time.monotonic() < deadline:
            self._pump(tab, 300)
            call = started_call(tab.tap.calls_after(mark), expected)
        if call is None:
            self._snapshot(tab, challenge_id, action)
            try:
                tab.page.keyboard.press("Escape")
            except Exception:
                pass
            raise ShipdBrowserError(what, 2, f"Clicking {action} started nothing on Shipd.")
        if call.name not in expected:
            self.log(f"The {action} button called {call.name} (expected {', '.join(expected)}).")
        deadline = time.monotonic() + CALL_ANSWER_SEC
        while not call.answered and time.monotonic() < deadline:
            self._pump(tab, 500)
        if not call.answered:
            raise ShipdBrowserError(what, 0, f"{call.name} was sent but Shipd did not answer in {CALL_ANSWER_SEC}s.")
        if not call.success:
            self._snapshot(tab, challenge_id, action)
            raise ShipdBrowserError(what, 1, refusal_text(call))
        return call

    def run_prechecks(self, challenge_id: str) -> Any:
        what = ["checks", "run-prechecks", challenge_id]
        return self._run(lambda: self._click(challenge_id, "prechecks", what, PRECHECK_CALLS).result)

    def github_connected(self, challenge_id: str) -> bool | None:
        """False while the page shows Connect GitHub; None when it cannot tell."""
        def read() -> bool | None:
            tab, _, _ = self._challenge(challenge_id, ["github", challenge_id])
            if tab.page.evaluate(_JS_MARK_ACTION, ["connect-github", 0]) != "missing":
                return False
            return True if tab.page.get_by_text("Scope Gate", exact=True).count() else None

        return self._run(read)

    def run_scope_gate(self, challenge_id: str, *, confirmed: bool = False) -> Any:
        self._require(confirmed, SCOPE_GATE)
        what = ["checks", "run-scope-gate", challenge_id]
        if self.github_connected(challenge_id) is False:
            if self.on_github_needed is None or not self.on_github_needed(challenge_id):
                raise GitHubNotConnected(challenge_id)
            # Connected in another window: the page here learns it on reload.
            self._run(lambda: self._drop_tab(challenge_id))
            if self.github_connected(challenge_id) is False:
                raise GitHubNotConnected(challenge_id)
        return self._run(lambda: self._click(challenge_id, "scope-gate", what, SCOPE_GATE_CALLS).result)

    def image_build(self, challenge_id: str, *, confirmed: bool = False) -> Any:
        self._require(confirmed, IMAGE_BUILD)
        what = ["image", "build", challenge_id]
        return self._run(lambda: self._click(challenge_id, "build-image", what, IMAGE_CALLS).result)

    def _quality(self, challenge_id: str) -> dict[str, str]:
        state = self.checks_view(challenge_id)
        checks = dynamic_check_entries(state.get("dynamicChecks"))
        return {key: str(check.get("status", "")) for key, check in checks.items()}

    def run_all_checks(self, challenge_id: str, *, confirmed: bool = False, timeout_min: int = 90) -> Any:
        """The page's three quality steps, each started once the step before it
        lets it (the CLI's run-all queues all seven checks at once)."""
        self._require(confirmed, QUALITY_CHECKS_STEP)
        what = ["checks", "run-all", challenge_id]
        deadline = time.monotonic() + timeout_min * 60
        started: list[str] = []
        for index, keys in enumerate(QUALITY_STEPS):
            while True:
                raise_if_stopped()
                status = self._quality(challenge_id)
                if all(status.get(k) == "completed" for k in keys) or any(status.get(k) in ("pending", "running") for k in keys):
                    break  # already passed, or already running
                if any(status.get(k) == "failed" for k in (k for step in QUALITY_STEPS[:index] for k in step)):
                    return {"started": started, "stopped": f"step {index} failed"}
                try:
                    self._run(lambda: self._click(challenge_id, "quality-step", what, QUALITY_CALLS, index=index))
                except ShipdBrowserError as exc:
                    if "is disabled" not in str(exc) or not index:
                        if started and exc.exit_code in (1, 2):
                            # Earlier steps are paid and running; report those.
                            self.log(f"Quality step {index + 1} not started yet: {exc.output}")
                            return {"started": started, "pending": f"step {index + 1}"}
                        raise
                    # Waits for the step before it: look again shortly.
                    if time.monotonic() >= deadline:
                        return {"started": started, "pending": f"step {index + 1}"}
                    self.sleep(30)
                    continue
                started.append(f"step {index + 1}")
                self.log(f"Started quality step {index + 1} ({', '.join(keys)}).")
                break
        return {"started": started, "checkKeys": [k for step in QUALITY_STEPS for k in step]}

    def run_check(self, challenge_id: str, check: str, *, confirmed: bool = False) -> Any:
        self._require(confirmed, QUALITY_CHECKS_STEP)
        index = next((i for i, keys in enumerate(QUALITY_STEPS) if check in keys), None)
        if index is None:
            raise ValueError(f"Unknown check {check!r}")
        what = ["checks", "run-check", challenge_id]
        return self._run(lambda: self._click(challenge_id, "quality-step", what, QUALITY_CALLS, index=index).result)

    def runs_start(self, challenge_id: str, mix: Mapping[str, int], *, batch_name: str | None = None,
                   confirmed: bool = False) -> Any:
        self._require(confirmed, AGENT_RUNS)
        from contribute.run_rules import rule_for

        what = ["runs", "start", challenge_id]
        wanted = {rule_for(agent).name: int(count) for agent, count in mix.items()}
        tokens = sum(n * rule_for(agent).cost for agent, n in wanted.items())

        def set_mix(tab: _Tab) -> None:
            page = tab.page
            page.wait_for_timeout(800)
            result = page.evaluate(_JS_SET_MIX, wanted)
            if not result.get("ok"):
                custom = page.locator('[role=dialog] >> text=/custom/i')
                if custom.count():
                    custom.first.click()
                    page.wait_for_timeout(500)
                    result = page.evaluate(_JS_SET_MIX, wanted)
            # The page re-renders its total after the inputs change: read it then.
            page.wait_for_timeout(600)
            dialogs = page.locator('[role="dialog"]:visible')
            text = " ".join((dialogs.last.inner_text() if dialogs.count() else "").split())
            # The dialog's total must be what the pipeline approved, or nothing is clicked.
            if not result.get("ok") or not re.search(rf"(?<![\d.]){tokens:g}(?![\d.])", text):
                self._snapshot(tab, challenge_id, "rollouts")
                page.keyboard.press("Escape")
                raise ShipdBrowserError(
                    what, 2,
                    f"Could not set {', '.join(f'{n} {a}' for a, n in wanted.items())} ({tokens:g} tokens) in the "
                    f"Run Rollouts dialog ({result.get('reason') or 'the total did not match'}).",
                    hint=f"Start them on {self.challenge_url(challenge_id)}, then resume.",
                )
            page.wait_for_timeout(300)

        def start() -> Any:
            call = self._click(challenge_id, "rollouts", what, RUN_CALLS, before_confirm=set_mix,
                               prefer=r"run|start|launch|confirm")
            sent = {str(row.get("solver")): row.get("count") for row in (call.args.get("mix") or [])
                    if isinstance(row, Mapping)}
            if sent and sent != {k: v for k, v in wanted.items() if v}:
                self.log(f"Shipd started {sent}, not the requested {wanted}.")
            return call.result

        return self._run(start)

    def run_trial_qa(self, challenge_id: str, *, confirmed: bool = False) -> Any:
        self._require(confirmed, TRIAL_QA)
        what = ["checks", "run-trial-qa", challenge_id]
        return self._run(lambda: self._click(challenge_id, "trial-qa", what, TRIAL_QA_CALLS).result)

    def submit(self, challenge_id: str, *, as_quest: str | None = None, confirm_submit: bool = False) -> Any:
        if not confirm_submit:
            raise UnconfirmedSpend("problems submit is irreversible; pass confirm_submit=True after the user confirms.")
        what = ["problems", "submit", challenge_id]

        def choose_quest(tab: _Tab) -> None:
            if not as_quest:
                return
            choice = tab.page.locator('[role=dialog]').get_by_text(re.compile(rf"^{as_quest}$", re.I))
            if choice.count():
                choice.first.click()

        def send() -> dict:
            call = self._click(challenge_id, "submit", what, SUBMIT_CALLS, before_confirm=choose_quest,
                               prefer=r"submit|confirm|yes")
            problem = None
            tab = self._tabs.get(challenge_id)
            if tab is not None:
                self._pump(tab, 1500)
                problem = tab.tap.value("problems:getWithLatestVersion", problemId=challenge_id)
            result = call.result
            return {
                "problemId": challenge_id,
                "outcome": submit_outcome(result),
                "intentId": result.get("intentId") if isinstance(result, Mapping) else None,
                "status": (problem or {}).get("status"),
            }

        return self._run(send)

    # --- checking the page without spending -----------------------------------------

    PROBE_ACTIONS = (
        ("prechecks", 0), ("connect-github", 0), ("scope-gate", 0), ("build-image", 0),
        ("quality-step", 0), ("quality-step", 1), ("quality-step", 2), ("rollouts", 0),
        ("trial-qa", 0), ("submit", 0),
    )

    def probe(self, challenge_id: str) -> dict:
        """Find every field and button the pipeline uses on a challenge page.

        An enabled button that only opens a dialog is clicked, the dialog read
        and closed with Escape, never confirmed; a button that would act
        directly is not clicked. Spends nothing and changes nothing."""
        what = ["check-page", challenge_id]

        def run() -> dict:
            tab, problem, version = self._challenge(challenge_id, what)
            page = tab.page
            fields = {}
            for key, (label, selector) in {
                "githubRepoUrl": ("GitHub Repository URL", "input"),
                "githubIssueUrl": ("GitHub Issue URL", "input"),
                "githubCommitHash": ("Commit Hash", "input"),
                "title": ("Title", "input"),
                "description": ("Task Prompt", "textarea"),
                "language": ("Language", "[role=combobox]"),
                "category": ("Category", "[role=combobox]"),
                **{k: (v, ".cm-editor") for k, v in PAGE_EDITORS.items()},
            }.items():
                found = page.evaluate(_JS_MARK_FIELD, [label, selector, "field"])
                if found and key in PAGE_EDITORS:
                    found = "editor api" if page.evaluate(_JS_EDITOR_TEXT, "field") is not None else "keyboard"
                fields[key] = found or "missing"
            actions = []
            for action, index in self.PROBE_ACTIONS:
                name = f"quality step {index + 1}" if action == "quality-step" else action
                state = page.evaluate(_JS_MARK_ACTION, [action, index])
                entry: dict[str, Any] = {"action": name, "state": state}
                if state == "ok" and action != "connect-github":
                    if not page.evaluate(_JS_OPENS_DIALOG):
                        entry["note"] = "acts on click (no dialog): not clicked"
                    else:
                        mark = tab.tap.mark()
                        page.locator('[data-shipd-agent="action"]').click()
                        dialog = page.locator('[role="dialog"]:visible, [role="alertdialog"]:visible').last
                        try:
                            dialog.wait_for(state="visible", timeout=4000)
                            entry["dialog"] = " ".join((dialog.inner_text() or "").split())[:400]
                            entry["buttons"] = [
                                " ".join((b or "").split()) for b in dialog.locator("button").all_inner_texts()
                            ]
                        except Exception:
                            entry["note"] = "no dialog opened"
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(600)
                        started = started_call(tab.tap.calls_after(mark), ())
                        if started is not None:
                            entry["warning"] = f"opening it called {started.name}"
                actions.append(entry)
            return {
                "challenge": challenge_id, "status": problem.get("status"), "version": version.get("version"),
                "loaded": tab.tap.subscribed(), "fields": fields, "actions": actions,
            }

        return self._run(run)

    # --- one-time steps a person approves ---------------------------------------------

    def login(self, *, headed: bool | None = None) -> bool:
        """Sign in as the contributor and keep the session for headless runs.

        Headless when .env has AUTH_EMAIL and AUTH_PASSWORD (the code is read
        from the mailbox); otherwise in a visible window where the person
        types the emailed code."""
        from auth import load_auth_config

        config = load_auth_config()
        if headed is None:
            headed = not (config.auth_email and config.auth_password)

        def sign_in() -> bool:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=not headed)
                context = browser.new_context(
                    storage_state=str(self.auth_state_path) if self.auth_state_path.exists() else None
                )
                if self.setup_context is not None:
                    self.setup_context(context)
                page = context.new_page()
                page.goto(f"{self.base_url}/", wait_until="domcontentloaded")
                if "sign-in" in page.url:
                    self._sign_in(page, headed=headed)
                self.auth_state_path.parent.mkdir(parents=True, exist_ok=True)
                context.storage_state(path=str(self.auth_state_path))
                browser.close()
            return True

        self.close()  # the headless session reloads the saved sign-in
        self._worker = _Worker()
        return self._worker.call(sign_in)

    def wait_for_github(self, challenge_id: str, *, timeout_sec: int = CONNECT_GITHUB_SEC,
                        poll_sec: float = 20) -> bool:
        """Wait while the person connects GitHub on the challenge page in their
        own browser (Shipd keeps the link on the account), reloading the page
        here to see it. True once connected."""
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            raise_if_stopped()
            self._run(lambda: self._drop_tab(challenge_id))
            if self.github_connected(challenge_id) is not False:
                return True
            self.sleep(min(poll_sec, max(1.0, deadline - time.monotonic())))
        return False

    def _drop_tab(self, key: str) -> None:
        tab = self._tabs.pop(key, None)
        if tab is not None:
            try:
                tab.page.close()
            except Exception:
                pass

    def connect_github(self, challenge_id: str, *, timeout_sec: int = CONNECT_GITHUB_SEC) -> bool:
        """Open the challenge in a visible browser and wait while the person
        connects GitHub there (Shipd keeps the link on the account)."""
        def connect() -> bool:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=False)
                context = browser.new_context(
                    storage_state=str(self.auth_state_path) if self.auth_state_path.exists() else None,
                    viewport={"width": 1400, "height": 900},
                )
                if self.setup_context is not None:
                    self.setup_context(context)
                page = context.new_page()
                page.goto(self.challenge_url(challenge_id), wait_until="domcontentloaded")
                print(
                    "In the browser window: click Connect GitHub in the Scope Gate card and approve "
                    f"Shipd on GitHub (waiting up to {timeout_sec // 60} min)…", flush=True,
                )
                deadline = time.monotonic() + timeout_sec
                connected = False
                while time.monotonic() < deadline and not STOP_REQUESTED.is_set():
                    page.wait_for_timeout(3000)
                    try:
                        on_challenge = self.challenge_url(challenge_id) in page.url
                        if on_challenge and page.evaluate(_JS_MARK_ACTION, ["connect-github", 0]) == "missing" \
                                and page.get_by_text("Scope Gate", exact=True).count():
                            connected = True
                            break
                    except Exception:
                        continue  # mid-navigation to or from GitHub
                context.storage_state(path=str(self.auth_state_path))
                browser.close()
            return connected

        return self._worker.call(connect)
