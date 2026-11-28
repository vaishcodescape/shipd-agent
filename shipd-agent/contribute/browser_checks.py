"""Operate the visible author controls for one user-selected Shipd draft."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, Locator, Page, Playwright, TimeoutError, async_playwright

Check = Literal[
    "prechecks", "scope-gate", "image-build", "quality-1", "quality-2", "quality-3",
    "rollouts", "trial-qa",
]
CHECKS = (
    "prechecks", "scope-gate", "image-build", "quality-1", "quality-2", "quality-3",
    "rollouts", "trial-qa",
)
DRAFT_ID = re.compile(r"[a-z0-9]{32}")
DRAFT_PATH = "/quests/olympus/challenges/"
DIALOG = '[role="dialog"]:visible, [role="alertdialog"]:visible'

# Use rendered labels and their nearest containing panel. The sections for
# prechecks and quality both have buttons named Run Checks.
FIND_CONTROL = r"""
(action) => {
  const text = (element) => (element.innerText || '').replace(/\s+/g, ' ').trim();
  const visible = (element) => element.getClientRects().length > 0 &&
    getComputedStyle(element).visibility === 'visible';
  const buttons = (root, label) =>
    [...root.querySelectorAll('button')].filter(el => visible(el) && label.test(text(el))
      && !el.closest('[role="dialog"], [role="alertdialog"]'));
  const anchors = (label) =>
    [...document.querySelectorAll('h1,h2,h3,h4,h5,h6,p,div,span')]
      .filter(el => visible(el) && text(el).length < 100 && label.test(text(el)));
  function near(anchorLabel, actionLabel, minimum = 1) {
    const candidates = anchors(anchorLabel).map(anchor => {
      for (let node = anchor, level = 0; node && node !== document.body && level < 10;
           node = node.parentElement, level++) {
        const found = buttons(node, actionLabel);
        if (found.length >= minimum) return found;
      }
      return [];
    }).filter(found => found.length);
    if (candidates.length && candidates.every(found =>
      found.length === candidates[0].length && found.every((el, i) => el === candidates[0][i]))) {
      return candidates[0];
    }
    return [];
  }

  const runChecks = /^(?:run|re-?run) checks(?:\b|$)/i;
  const run = /^(?:run|re-?run|start|retry)(?:\b|$)/i;
  let matches = [];
  if (action === 'prechecks') matches = near(/^(?:Plagiarism Review|Checks not yet run)\b/i, runChecks);
  if (action === 'scope-gate') matches = near(/^Scope Gate$/i, run);
  if (action === 'image-build') matches = buttons(document, /^(?:re)?build image\b/i);
  if (action === 'rollouts') matches = buttons(document, /^run rollouts\b/i);
  if (action === 'trial-qa') matches = near(/^Trial QA\b/i, run);
  if (action.startsWith('quality-')) {
    const steps = near(/^Quality Checks$/i, runChecks, 3);
    const step = Number(action.at(-1)) - 1;
    const stageLabels = [/^(?:Step 1|Verify Tests|Task Prompt Quality)\b/i,
      /^(?:Step 2|Solution Quality|Reward Hacking)\b/i,
      /^(?:Step 3|Test Quality|Test Fairness|Verify Fairness)\b/i];
    matches = steps.length === 3 ? [steps[step]] : near(stageLabels[step], runChecks);
  }
  if (matches.length !== 1) return {status: matches.length ? 'ambiguous' : 'unavailable'};
  const button = matches[0];
  const disabled = button.disabled || button.getAttribute('aria-disabled') === 'true';
  if (!disabled) button.setAttribute('data-shipd-mcp-action', action);
  return {status: disabled ? 'disabled' : 'available', label: text(button)};
}
"""


def draft_url(draft_id: str) -> str:
    if not DRAFT_ID.fullmatch(draft_id):
        raise ValueError("Use the 32-character ID of your saved Olympus draft.")
    return f"https://shipd.ai{DRAFT_PATH}{draft_id}"


def on_draft(url: str, draft_id: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.netloc in {"shipd.ai", "olympus.shipd.ai"}
        and parsed.path.rstrip("/") == f"{DRAFT_PATH}{draft_id}"
    )


async def find_control(page: Page, action: Check) -> tuple[dict, Locator]:
    control = page.locator(f'[data-shipd-mcp-action="{action}"]')
    await control.evaluate_all("elements => elements.forEach(el => el.removeAttribute('data-shipd-mcp-action'))")
    return await page.evaluate(FIND_CONTROL, action), control


class BrowserChecks:
    def __init__(self, profile: Path) -> None:
        self.profile = profile
        self._lock = asyncio.Lock()
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._draft_id: str | None = None
        self._clicked: set[tuple[str, Check]] = set()

    async def close(self) -> None:
        try:
            if self._context:
                await self._context.close()
        finally:
            if self._playwright:
                await self._playwright.stop()
            self._context = self._playwright = self._page = None

    async def _page_for(self, draft_id: str) -> Page:
        url = draft_url(draft_id)
        if not self._page or self._page.is_closed():
            await self.close()
            self.profile.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.profile.is_symlink():
                raise ValueError("The browser profile must be a local directory.")
            self._playwright = await async_playwright().start()
            try:
                self._context = await self._playwright.chromium.launch_persistent_context(
                    self.profile, headless=False,
                )
            except Exception:
                await self.close()
                raise
            self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
            self._draft_id = None
        page = self._page
        if self._draft_id != draft_id:
            if await page.locator(DIALOG).count():
                raise ValueError("Finish or dismiss the active dialog in the browser before switching drafts.")
            await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
            self._draft_id = draft_id
        return page

    async def _wait_for_checks(self, page: Page) -> None:
        label = re.compile(r"^(Scope Gate|Quality Checks|Checks not yet run|Trial QA)$", re.I)
        try:
            await page.get_by_text(label).first.wait_for(state="visible", timeout=7000)
        except TimeoutError:
            pass

    async def inspect(self, draft_id: str) -> dict:
        async with self._lock:
            page = await self._page_for(draft_id)
            if not on_draft(page.url, draft_id):
                return {"status": "open_draft_in_browser", "draft_url": draft_url(draft_id)}
            if await page.locator(DIALOG).count():
                return {"status": "dialog_open", "draft_url": draft_url(draft_id)}
            await self._wait_for_checks(page)
            controls = {}
            for action in CHECKS:
                summary, _ = await find_control(page, action)
                controls[action] = summary
            return {"status": "draft_open", "draft_url": draft_url(draft_id), "controls": controls}

    async def start(self, draft_id: str, action: Check, *, retry: bool) -> dict:
        async with self._lock:
            page = await self._page_for(draft_id)
            result = {"draft_url": draft_url(draft_id), "check": action}
            if not on_draft(page.url, draft_id):
                return {**result, "status": "open_draft_in_browser"}
            if await page.locator(DIALOG).count():
                return {**result, "status": "dialog_open"}
            if (draft_id, action) in self._clicked and not retry:
                return {**result, "status": "already_clicked", "detail": "Check the browser before retrying."}
            await self._wait_for_checks(page)
            summary, button = await find_control(page, action)
            if summary["status"] != "available":
                return {**result, **summary}
            # Remember the click before dispatch. An uncertain browser response
            # must not turn a retry into an accidental second charge.
            if not on_draft(page.url, draft_id):
                return {**result, "status": "open_draft_in_browser"}
            self._clicked.add((draft_id, action))
            try:
                await button.click(timeout=4_000)
            except TimeoutError:
                return {**result, "status": "click_unconfirmed", "detail": "Inspect the draft before retrying."}
            try:
                await page.locator(DIALOG).first.wait_for(state="visible", timeout=2500)
            except TimeoutError:
                pass
            return {
                **result, "label": summary["label"],
                "status": "awaiting_browser_confirmation" if await page.locator(DIALOG).count() else "clicked",
                "detail": "Use the saved draft's visible status for the actual result.",
            }
