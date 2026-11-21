# Terminal UI for contributor mode: styled questions, plus a live
# board with one row per submission showing which step it is on.
#
# On a terminal the board stays pinned under the scrolling log and redraws
# every second; without one (pipes, cron, SHIPD_PLAIN=1) every step change is
# printed as a plain line instead. SHIPD_NO_COLOR=1 / NO_COLOR drop colours,
# matching scripts/shipd.sh.
#
# Under the TypeScript TUI (tui/, started by scripts/shipd.sh) the board is
# drawn by Node instead: SHIPD_TUI_FD names a pipe that gets one JSON event per
# line (see tui/src/protocol.ts), and questions are answered on stdin.

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Iterator, TextIO

# Steps of one submission, in order. Creator (content) reports the first six,
# Pipeline (Shipd) the rest.
STEPS: tuple[tuple[str, str], ...] = (
    ("idea", "Pick idea"),
    ("env", "Docker env"),
    ("prompt", "Task prompt"),
    ("solution", "Solution"),
    ("tests", "Tests"),
    ("self_check", "Self-check"),
    ("draft", "Shipd draft"),
    ("checks", "Shipd checks"),
    ("rollouts", "Rollouts"),
    ("trial_qa", "Trial QA"),
    ("submit", "Submit"),
)
STEP_IDS = tuple(step for step, _ in STEPS)
STEP_LABELS = dict(STEPS)

# Where a resumed contribution starts on the board (state.STAGES → step).
STAGE_STEPS = {
    "created": "idea",
    "task_approved": "env",
    "building": "prompt",
    "gates_passed": "self_check",
    "self_reviewed": "draft",
    "probed": "draft",
    "drafted": "checks",
    "checks_passed": "rollouts",
    "rollouts_done": "trial_qa",
    "revising": "self_check",
    "verifying": "submit",
    "submitted": "submit",
    "accepted": "submit",
    "abandoned": "submit",
}

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN = (f"\033[{n}m" for n in (31, 32, 33, 34, 35, 36))


_events_lock = threading.Lock()
_events_stream: TextIO | None = None


def event_stream() -> TextIO | None:
    """The TypeScript TUI's event pipe, or None when Python draws the board."""
    global _events_stream
    fd = os.getenv("SHIPD_TUI_FD", "").strip()
    if not fd.isdigit():
        return None
    with _events_lock:
        if _events_stream is None:
            try:
                _events_stream = os.fdopen(int(fd), "w", encoding="utf-8", buffering=1)
            except OSError:
                return None
        return _events_stream


def emit(event: dict, stream: TextIO | None = None) -> None:
    stream = stream or event_stream()
    if stream is None:
        return
    with _events_lock:
        try:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            stream.flush()
        except (OSError, ValueError):
            pass  # the TUI went away; keep working, just undrawn


_ask_ids = iter(range(1, 1 << 62))


def ask_via_events(prompt: str, stream: TextIO | None = None, answers: TextIO | None = None) -> str:
    """Ask the TypeScript TUI a question; it writes the answer to our stdin."""
    emit({"type": "ask", "id": next(_ask_ids), "prompt": ANSI.sub("", prompt).strip()}, stream)
    line = (answers or sys.stdin).readline()
    return line.strip()


def _env_on(name: str) -> bool:
    return os.getenv(name, "").strip() not in ("", "0")


def is_live(stream: TextIO = sys.stdout) -> bool:
    """Redraw in place: a real terminal, and not asked for plain output."""
    try:
        tty = stream.isatty()
    except (AttributeError, ValueError):
        tty = False
    return tty and os.getenv("TERM", "") != "dumb" and not _env_on("SHIPD_PLAIN")


def use_color(stream: TextIO = sys.stdout) -> bool:
    return is_live(stream) and not (_env_on("SHIPD_NO_COLOR") or "NO_COLOR" in os.environ)


def paint(text: str, *styles: str, color: bool | None = None) -> str:
    if color is None:
        color = use_color()
    return "".join(styles) + text + RESET if color and styles else text


def visible_len(text: str) -> int:
    return len(ANSI.sub("", text))


def clip(text: str, width: int) -> str:
    """Cut plain ``text`` to ``width`` columns, ending in … when cut."""
    text = " ".join(text.split())
    if width <= 0:
        return ""
    return text if len(text) <= width else text[: max(0, width - 1)] + "…"


def question(text: str, hint: str = "") -> str:
    """A prompt string: '? text (hint) '."""
    mark = paint("?", CYAN, BOLD)
    tail = " " + paint(f"({hint})", DIM) if hint else ""
    return f"{mark} {paint(text, BOLD)}{tail} "


def format_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m{secs:02d}s" if minutes else f"{secs}s"


@dataclass
class Row:
    key: str
    label: str
    step: str = STEP_IDS[0]
    detail: str = ""
    # running | done | failed
    state: str = "running"
    tokens: Callable[[], float] = lambda: 0.0
    started: float = field(default_factory=time.monotonic)
    step_started: float = field(default_factory=time.monotonic)
    finished: float | None = None

    @property
    def index(self) -> int:
        return STEP_IDS.index(self.step)


def moved_lines(row: Row, step: str, now: float) -> list[str]:
    """The checklist lines for leaving ``row.step`` for ``step``, like the
    reviewer's phase list: the step just finished, then any it jumped over."""
    lines = [f"✓ {STEP_LABELS[row.step]} ({format_duration(now - row.step_started)})"]
    lines += [f"− {STEP_LABELS[s]} (skipped)" for s in STEP_IDS[row.index + 1:STEP_IDS.index(step)]]
    return lines


def finished_line(row: Row, ok: bool, message: str, now: float) -> str:
    first = next((ln.strip() for ln in message.splitlines() if ln.strip()), "")
    line = f"{'✓' if ok else '✗'} {STEP_LABELS[row.step]} ({format_duration(now - row.step_started)})"
    return f"{line} — {first}" if first else line


class Board:
    """Live per-submission progress, safe to update from worker threads."""

    def __init__(
        self,
        title: str = "",
        *,
        stream: TextIO | None = None,
        budget: Callable[[], tuple[float, float]] | None = None,
        live: bool | None = None,
        tick: float = 1.0,
    ) -> None:
        self.stream = stream or sys.stdout
        self.title = title
        # () -> (spent, total) for the shared token budget line.
        self.budget = budget
        self.live = is_live(self.stream) if live is None else live
        self.color = self.live and use_color(self.stream)
        self.rows: dict[str, Row] = {}
        self._lock = threading.RLock()
        self._drawn = 0  # board lines currently on screen
        self._frame = 0
        self._tick = tick
        self._stop = threading.Event()
        self._ticker: threading.Thread | None = None

    # --- lifecycle -------------------------------------------------------------

    def __enter__(self) -> "Board":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def start(self) -> None:
        if not self.live or self._ticker is not None:
            return
        with self._lock:
            self._draw()
        self._ticker = threading.Thread(target=self._run_ticker, daemon=True)
        self._ticker.start()

    def stop(self) -> None:
        """Stop redrawing; the last frame stays on screen."""
        self._stop.set()
        if self._ticker is not None:
            self._ticker.join(timeout=2)
            self._ticker = None
        if self.live:
            with self._lock:
                self._erase()
                self._draw()
                self._drawn = 0  # leave it in the scrollback

    def _run_ticker(self) -> None:
        while not self._stop.wait(self._tick):
            with self._lock:
                self._frame += 1
                self._redraw()

    # --- updates ---------------------------------------------------------------

    def add(self, key: str, label: str, *, stage: str = "", tokens: Callable[[], float] | None = None) -> None:
        with self._lock:
            self.rows[key] = Row(
                key=key,
                label=label,
                step=STAGE_STEPS.get(stage, STEP_IDS[0]),
                tokens=tokens or (lambda: 0.0),
            )
            self._redraw()

    def step(self, key: str, step: str) -> None:
        with self._lock:
            row = self.rows[key]
            if step == row.step or step not in STEP_LABELS:
                return
            now = time.monotonic()
            done = moved_lines(row, step, now)
            row.step, row.step_started = step, now
            row.detail = ""
            if self.live:
                self._above(self._prefixed(row.label, done))
            else:
                done.append(f"▸ step {row.index + 1}/{len(STEPS)}: {STEP_LABELS[step]}")
                self._write("\n".join(f"[{row.label}] {line}" for line in done))

    def _prefixed(self, label: str, lines: list[str]) -> str:
        prefix = paint(f"[{label}]", DIM, color=self.color)
        out = []
        for line in lines:
            style = GREEN if line.startswith("✓") else RED if line.startswith("✗") else DIM
            out.append(f"{prefix} {paint(line, style, color=self.color)}")
        return "\n".join(out)

    def log(self, key: str, message: str) -> None:
        with self._lock:
            row = self.rows.get(key)
            label = row.label if row else key
            if row is not None:
                first = next((ln for ln in message.splitlines() if ln.strip()), "")
                row.detail = first.strip()
            if self.live:
                prefix = paint(f"[{label}]", DIM, color=self.color)
                self._above("\n".join(f"{prefix} {line}" for line in message.splitlines() or [""]))
            else:
                self._write("\n".join(f"[{label}] {line}" for line in message.splitlines() or [""]))

    def finish(self, key: str, ok: bool, message: str = "") -> None:
        with self._lock:
            row = self.rows[key]
            row.state = "done" if ok else "failed"
            row.finished = time.monotonic()
            row.detail = message.splitlines()[0] if message else row.detail
            line = finished_line(row, ok, message, row.finished)
            if self.live:
                self._above(self._prefixed(row.label, [line]))
            else:
                self._write(f"[{row.label}] {line}")

    def print(self, message: str = "") -> None:
        """A line that is not tied to one submission."""
        with self._lock:
            if self.live:
                self._above(message)
            else:
                self._write(message)

    @contextmanager
    def paused(self) -> Iterator[None]:
        """Hide the board while the terminal is asked a question.

        Workers that log meanwhile wait for the answer, so the question and the
        typed reply are never overdrawn.
        """
        with self._lock:
            if self.live:
                self._erase()
            try:
                yield
            finally:
                if self.live:
                    self._draw()

    # --- rendering -------------------------------------------------------------

    def _write(self, text: str) -> None:
        self.stream.write(text + "\n")
        self.stream.flush()

    def _above(self, text: str) -> None:
        self._erase()
        self.stream.write(text + "\n")
        self._draw()

    def _erase(self) -> None:
        if self._drawn:
            # Up to the board's first line, then clear to the end of the screen.
            self.stream.write(f"\033[{self._drawn}F\033[J")
            self._drawn = 0

    def _draw(self) -> None:
        lines = self.render()
        self.stream.write("\n".join(lines) + "\n")
        self.stream.flush()
        self._drawn = len(lines)

    def _redraw(self) -> None:
        if not self.live:
            return
        self._erase()
        self._draw()

    def render(self, width: int | None = None) -> list[str]:
        """The board as lines, each at most ``width`` visible columns."""
        width = width or shutil.get_terminal_size((100, 24)).columns
        width = max(40, width) - 1  # never touch the last column (no wrapping)
        c = self.color
        rows = list(self.rows.values())
        running = sum(r.state == "running" for r in rows)
        done = sum(r.state == "done" for r in rows)
        failed = sum(r.state == "failed" for r in rows)

        parts = [f"{len(rows)} submission(s)", f"{running} running", f"{done} done"]
        if failed:
            parts.append(f"{failed} stopped")
        if self.budget is not None:
            spent, total = self.budget()
            parts.append(f"tokens {spent:g}/{total:g}")
        title = self.title or "Today's batch"
        top = clip(f"── {title} · " + " · ".join(parts), width - 1) + " "
        lines = [paint(top + "─" * max(0, width - len(top)), CYAN, color=c)]

        name_w = min(28, max((len(r.label) for r in rows), default=8))
        for i, row in enumerate(rows, start=1):
            lines.append(self._render_row(i, row, name_w, width))
        legend = "   " + " → ".join(label for _, label in STEPS)
        if len(legend) <= width:
            lines.append(paint(legend, DIM, color=c))
        return lines

    def _render_row(self, i: int, row: Row, name_w: int, width: int) -> str:
        c = self.color
        if row.state == "done":
            mark, mark_style = "✓", GREEN
        elif row.state == "failed":
            mark, mark_style = "■", RED
        else:
            mark, mark_style = SPINNER[self._frame % len(SPINNER)], YELLOW

        # One cell per step: done ━ (green), current ━ (yellow), to do ─ (dim).
        cells: list[tuple[str, tuple[str, ...]]] = []
        for n in range(len(STEPS)):
            if n < row.index or (row.state == "done" and n == row.index):
                cells.append(("━", (GREEN,)))
            elif n == row.index:
                cells.append(("━", (RED if row.state == "failed" else YELLOW, BOLD)))
            else:
                cells.append(("─", (DIM,)))

        end = row.finished or time.monotonic()
        segments: list[tuple[str, tuple[str, ...]]] = [
            (" ", ()),
            (mark, (mark_style, BOLD)),
            (f" {i:>2} ", ()),
            (f"{clip(row.label, name_w):<{name_w}}", (BOLD,)),
            ("  ", ()),
            *cells,
            (f"  {row.index + 1:>2}/{len(STEPS)} {STEP_LABELS[row.step]:<12} ", ()),
            (f"{format_duration(end - row.step_started):>6}", (BOLD,)),
            (f"  of {format_duration(end - row.started):>6}  {row.tokens():g}t".ljust(18), (DIM,)),
            (" " + " ".join(row.detail.split()), (DIM,)),
        ]
        return _fit(segments, width, color=c)


def _fit(segments: list[tuple[str, tuple[str, ...]]], width: int, *, color: bool) -> str:
    """Join styled segments, cutting the line at ``width`` visible columns."""
    out, used = [], 0
    for text, styles in segments:
        room = width - used
        if room <= 0:
            break
        if len(text) > room:
            text = text[: max(0, room - 1)] + "…"
        out.append(paint(text, *styles, color=color))
        used += len(text)
    return "".join(out)


class EventBoard(Board):
    """Board updates sent to the TypeScript TUI instead of drawn here.

    Same interface as Board, so cmd_batch does not care which one it has.
    """

    def __init__(self, title: str = "", *, stream: TextIO, budget=None, tick: float = 1.0) -> None:
        super().__init__(title, stream=stream, budget=budget, live=False, tick=tick)
        self._last_stats: dict | None = None

    def _send(self, event: dict) -> None:
        emit(event, self.stream)

    def start(self) -> None:
        if self._ticker is not None:
            return
        self._send({"type": "board", "title": self.title or "Today's batch", "steps": [list(s) for s in STEPS]})
        for row in self.rows.values():
            self._send({"type": "add", "key": row.key, "label": row.label, "step": row.step})
        self._send_stats()
        self._ticker = threading.Thread(target=self._run_ticker, daemon=True)
        self._ticker.start()

    def stop(self) -> None:
        self._stop.set()
        if self._ticker is not None:
            self._ticker.join(timeout=2)
            self._ticker = None
        self._send_stats()
        self._send({"type": "stop"})

    def _run_ticker(self) -> None:
        while not self._stop.wait(self._tick):
            self._send_stats()

    def _send_stats(self) -> None:
        with self._lock:
            stats: dict = {"type": "stats", "tokens": {k: r.tokens() for k, r in self.rows.items()}}
            if self.budget is not None:
                stats["spent"], stats["total"] = self.budget()
            if stats == self._last_stats:
                return
            self._last_stats = stats
        self._send(stats)

    def add(self, key: str, label: str, *, stage: str = "", tokens: Callable[[], float] | None = None) -> None:
        with self._lock:
            step = STAGE_STEPS.get(stage, STEP_IDS[0])
            self.rows[key] = Row(key=key, label=label, step=step, tokens=tokens or (lambda: 0.0))
        if self._ticker is not None:
            self._send({"type": "add", "key": key, "label": label, "step": step})

    def step(self, key: str, step: str) -> None:
        with self._lock:
            row = self.rows[key]
            if step == row.step or step not in STEP_LABELS:
                return
            now = time.monotonic()
            done = moved_lines(row, step, now)
            row.step, row.step_started, row.detail = step, now, ""
        self._send({"type": "log", "key": key, "message": "\n".join(done)})
        self._send({"type": "step", "key": key, "step": step})

    def log(self, key: str, message: str) -> None:
        self._send({"type": "log", "key": key, "message": message})

    def finish(self, key: str, ok: bool, message: str = "") -> None:
        with self._lock:
            row = self.rows[key]
            row.state = "done" if ok else "failed"
            row.finished = time.monotonic()
            line = finished_line(row, ok, message, row.finished)
        self._send_stats()
        self._send({"type": "log", "key": key, "message": line})
        self._send({"type": "finish", "key": key, "ok": ok, "message": message})

    def print(self, message: str = "") -> None:
        self._send({"type": "print", "message": message})

    @contextmanager
    def paused(self) -> Iterator[None]:
        # The TUI shows questions under the board; nothing to hide.
        yield


def new_board(title: str = "", *, budget: Callable[[], tuple[float, float]] | None = None) -> Board:
    """The board for this process: events for the TypeScript TUI, else drawn here."""
    stream = event_stream()
    if stream is not None:
        return EventBoard(title, stream=stream, budget=budget)
    return Board(title, budget=budget)
