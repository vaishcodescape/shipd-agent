# Thin wrapper over the official Shipd author CLI (`shipd`, npm @shipd-ai/cli).
#
# Every command runs with --json. Commands that spend Shipd tokens refuse to
# run unless the caller passes confirmed=True, and `problems submit` (the one
# irreversible step) needs its own confirm_submit=True.

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

DEFAULT_QUEST = "olympus"
DEFAULT_TIMEOUT_SEC = 300
# `checks wait` blocks until builds, checks and agent runs finish.
DEFAULT_WAIT_TIMEOUT_MIN = 180

INSTALL_HINT = (
    "Install the Shipd CLI with `npm install -g @shipd-ai/cli@latest`, then run "
    "`shipd login` (it opens the token page; the token is stored in ~/.shipd). "
    "Without CLI access on your tier, use the browser: --backend browser."
)

EXIT_MEANINGS = {
    0: "it ran, but its output could not be read",
    1: "a check failed or the quest refused the command",
    2: "usage, auth or bundle error (nothing was dispatched)",
    3: "cancelled",
    124: "timed out",
}

# Quality checks `checks run-check` accepts, in Shipd's check order.
QUALITY_CHECKS: tuple[str, ...] = (
    "verifyTests",
    "verifySolution",
    "verifyFlakiness",
    "descriptionQuality",
    "solutionQuality",
    "rewardHacking",
    "verifyFairness",
)

# Content files `problems pull/push/create` read and write, as the editor
# names its fields.
CONTENT_FILES: tuple[str, ...] = (
    "task.json",
    "description.md",
    "Dockerfile",
    "test.patch",
    "solution.patch",
    "approach.md",
    "environment.md",
    "hint.md",
    "hint-justification.md",
)

# Editor field → content file, as `problems pull --json` names them under "files".
CONTENT_FIELDS: dict[str, str] = {
    "description": "description.md",
    "dockerfile": "Dockerfile",
    "testPatch": "test.patch",
    "solutionPatch": "solution.patch",
    "solutionApproach": "approach.md",
    "environmentDescription": "environment.md",
    "hintText": "hint.md",
    "hintJustification": "hint-justification.md",
}

Runner = Callable[..., subprocess.CompletedProcess]

_CHALLENGE_ID_RE = re.compile(r"^[a-z0-9]{32}$")


# Network and server trouble that a later attempt can get past.
TRANSIENT_OUTPUT_RE = re.compile(
    r"ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|ENETUNREACH|socket hang up|fetch failed|"
    r"network (?:error|request failed)|too many requests|rate limit|bad gateway|service unavailable|"
    r"gateway time-?out|internal server error|\b(?:429|500|502|503|504)\b",
    re.I,
)
# Commands that are safe to send again: reads, and pushes of the same content.
IDEMPOTENT_COMMANDS = {
    ("whoami",), ("problems", "list"), ("problems", "view"), ("problems", "pull"), ("problems", "push"),
    ("checks", "view"), ("checks", "wait"), ("image", "status"), ("runs", "presets"), ("runs", "list"),
    ("runs", "download"),
}
RETRY_DELAYS_SEC = (5, 20)


class ShipdCliError(RuntimeError):
    # What the person should do next, when the error says it (shown as an option).
    hint = ""

    def __init__(self, args: list[str], exit_code: int, output: str) -> None:
        meaning = EXIT_MEANINGS.get(exit_code, "unexpected error")
        super().__init__(
            f"shipd {' '.join(args)} → exit {exit_code} ({meaning})"
            + (f": {output.strip()}" if output.strip() else "")
        )
        self.args_list = args
        self.exit_code = exit_code
        self.output = output

    @property
    def wait_timed_out(self) -> bool:
        """`checks wait` gave up while jobs were still active. The CLI reports
        its own timeout as a refusal (exit 1), not as 124."""
        if tuple(self.args_list[:2]) != ("checks", "wait"):
            return False
        return self.exit_code == 124 or "timed out waiting" in (self.output or "").lower()

    @property
    def transient(self) -> bool:
        """A network or server problem (or no answer) rather than a verdict."""
        wait = tuple(self.args_list[:2]) == ("checks", "wait")
        # Exit 0 is an answer that could not be read: asking again can.
        return (self.exit_code in (0, 124) and not wait) or bool(TRANSIENT_OUTPUT_RE.search(self.output or ""))


class ShipdCliMissing(ShipdCliError):
    def __init__(self, binary: str) -> None:
        RuntimeError.__init__(self, f"Shipd CLI {binary!r} not found. {INSTALL_HINT}")
        self.args_list = []
        self.exit_code = 127
        self.output = ""


class UnconfirmedSpend(RuntimeError):
    """A token-spending or irreversible command was called without confirmation."""


@dataclass(frozen=True)
class PaidStep:
    name: str
    # Known token cost, or None when Shipd prices it dynamically/unpublished.
    tokens: float | None


# Prices as the challenge page lists them (2026-11-22).
PRECHECKS = PaidStep("prechecks", 0.5)
SCOPE_GATE = PaidStep("scope gate", 4)
IMAGE_BUILD = PaidStep("image build", 0.5)
QUALITY_CHECKS_STEP = PaidStep("quality checks", None)
AGENT_RUNS = PaidStep("agent runs", None)
TRIAL_QA = PaidStep("Trial QA", None)


@dataclass(frozen=True)
class Criterion:
    id: str
    label: str
    status: str
    detail: str = ""
    stale: bool = False


def readiness_criteria(checks_view: Mapping[str, Any]) -> list[Criterion]:
    """Shipd's own submission-readiness verdicts from `checks view --json`.

    Ids seen 2026-11-21: prechecks, scopeGate, dynamicChecks, agentFair,
    agentSolvable, agentCodenameCoverage, agentNovaPassRate, agentPassStructure,
    agentVegaPassRate, agentPassSequenceLength, agentNoCheating,
    agentNoEnvBlocker, plus image rebuild checks.
    """
    readiness = checks_view.get("readiness") or {}
    return [
        Criterion(
            id=str(raw.get("id", "")),
            label=str(raw.get("label", "")),
            status=str(raw.get("status", "")),
            detail=str(raw.get("detail") or ""),
            stale=bool(raw.get("stale", False)),
        )
        for raw in readiness.get("criteria") or []
    ]


def can_submit(checks_view: Mapping[str, Any]) -> bool:
    return (checks_view.get("readiness") or {}).get("canSubmit") is True


# Status words normalised to pass / fail / active / pending. Only "pending"
# and "not_run" were seen live (2026-11-21); the rest are tolerant guesses.
_PASS_WORDS = {"pass", "passed", "met", "ok", "success", "succeeded", "done", "complete", "completed", "ready", "built",
               "verified"}
_FAIL_WORDS = {"fail", "failed", "error", "errored", "unmet", "blocked", "rejected"}
_ACTIVE_WORDS = {"running", "in_progress", "queued", "building", "starting", "waiting", "active", "dispatched",
                 "verifying"}


def normalize_status(raw: Any) -> str:
    word = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if word in _PASS_WORDS:
        return "pass"
    if word in _FAIL_WORDS:
        return "fail"
    if word in _ACTIVE_WORDS:
        return "active"
    return "pending"


def criterion_status(checks_view: Mapping[str, Any], criterion_id: str) -> str:
    """pass | fail | active | pending (stale verdicts count as pending)."""
    for criterion in readiness_criteria(checks_view):
        if criterion.id == criterion_id:
            return "pending" if criterion.stale else normalize_status(criterion.status)
    return "pending"


def prechecks_running(checks_view: Mapping[str, Any]) -> bool:
    """A precheck stage is pending or running (`prechecks` is keyed by stage id;
    older payloads were a list)."""
    stages = checks_view.get("prechecks") or []
    if isinstance(stages, Mapping):
        stages = list(stages.values())
    return any(
        isinstance(stage, Mapping) and str(stage.get("status", "")).lower() in {"pending", "running"}
        for stage in stages
    )


def trial_qa_status(checks_view: Mapping[str, Any]) -> str:
    trial = checks_view.get("trialQa") or {}
    return normalize_status(trial.get("state"))


def _find_status_value(payload: Any, depth: int = 0) -> Any:
    if depth > 4:
        return None
    if isinstance(payload, Mapping):
        for key in ("state", "status", "buildState", "buildStatus"):
            value = payload.get(key)
            if isinstance(value, str):
                return value
        for value in payload.values():
            found = _find_status_value(value, depth + 1)
            if found is not None:
                return found
    return None


def image_status_word(payload: Any) -> str:
    """pass (image ready) | active (building) | fail | pending (no image)."""
    if isinstance(payload, Mapping) and "build" in payload:
        build = payload.get("build") or {}
        image = payload.get("image") or {}
        build_status = build.get("status")
        if build_status == "pending" or normalize_status(build_status) == "active":
            return "active"
        if image.get("lastBuildFailedForCurrentInputs"):
            return "fail"
        if "hasImage" in image:
            if image.get("hasImage") and not image.get("stale"):
                return "pass"
            return "fail" if normalize_status(build_status) == "fail" else "pending"
    return normalize_status(_find_status_value(payload))


def _first(raw: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if raw.get(key) not in (None, ""):
            return raw[key]
    return None


def _flag_words(raw: Mapping[str, Any]) -> list[str]:
    flags = raw.get("flags")
    words: list[str] = []
    if isinstance(flags, list):
        for flag in flags:
            words.append(json.dumps(flag).lower() if not isinstance(flag, str) else flag.lower())
    elif isinstance(flags, Mapping):
        words.extend(str(k).lower() for k, v in flags.items() if v)
    elif isinstance(flags, str):
        words.append(flags.lower())
    return words


@dataclass
class ParsedRuns:
    runs: list  # list[RolloutRun]
    in_flight: int = 0
    # Finished runs the parser could not read (agent or verdict unknown).
    unreadable: int = 0
    # Run ids, parallel to ``runs`` ("" when the payload had none).
    ids: list = field(default_factory=list)


def parse_agent_runs(payload: Any, *, current_version: Any = None) -> ParsedRuns:
    """Finished agent runs from `runs list --json`, as RolloutRuns.

    The JSON shape has not been seen yet; this reads the fields the page lists
    (codename, status, verdict, flags) under several likely key names.
    """
    from contribute.run_rules import RolloutRun, rule_for

    if isinstance(payload, Mapping):
        items = _first(payload, "runs", "agentRuns", "items", "data") or []
    else:
        items = payload or []
    parsed = ParsedRuns(runs=[])
    for raw in items:
        if not isinstance(raw, Mapping):
            parsed.unreadable += 1
            continue
        status = str(_first(raw, "status", "state") or "").lower()
        if normalize_status(status) == "active" or status == "pending":
            parsed.in_flight += 1
            continue
        if status in {"cancelled", "canceled", "stale"}:
            continue
        # Editing content stales every run; stale runs stop counting.
        if raw.get("stale") or raw.get("isStale") or raw.get("hinted") or raw.get("isHinted") or raw.get("scratched"):
            continue
        run_version = _first(raw, "version", "problemVersion", "versionNumber")
        # 3 and "3" are the same version: a mismatch drops every finished
        # run, and the pipeline would buy rollouts until the budget stops it.
        if current_version is not None and run_version is not None and str(run_version) != str(current_version):
            continue
        try:
            agent = rule_for(str(_first(raw, "taskAgentCodename", "codename", "agentCodename", "agent", "solver") or "")).name
        except ValueError:
            parsed.unreadable += 1
            continue
        if isinstance(raw.get("passed"), bool):
            passed = raw["passed"]
        else:
            verdict = str(_first(raw, "verdict", "result", "outcome") or "").lower()
            if not verdict:
                parsed.unreadable += 1
                continue
            passed = verdict in {"pass", "passed", "solved", "success", "resolved"}
        sequence = None
        # A flag such as meetsSequenceBar: true is not a length (bool is an int).
        lengths = {
            str(key).lower(): value for key, value in raw.items()
            if "sequence" in str(key).lower() and isinstance(value, (int, float)) and not isinstance(value, bool)
        }
        if lengths:
            named = [value for key, value in lengths.items() if "length" in key or "token" in key]
            sequence = int((named or list(lengths.values()))[0])
        flags = _flag_words(raw)
        if isinstance(raw.get("fault"), str):
            flags.append(raw["fault"].lower())
        parsed.ids.append(str(_first(raw, "runId", "id", "_id") or ""))
        parsed.runs.append(
            RolloutRun(
                agent=agent,
                passed=passed,
                sequence_tokens=sequence,
                cheated=any("cheat" in f or "reward" in f for f in flags),
                unfair=any("unfair" in f or "broken" in f for f in flags),
                env_blocked=any("env" in f or "blocker" in f or "verifier" in f for f in flags),
            )
        )
    return parsed


def find_draft_by_title(payload: Any, title: str) -> str | None:
    """The id of the listed problem titled ``title``, if exactly one matches."""
    matches: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if str(node.get("title", "")).strip() == title.strip():
                found = next((find_challenge_id(node.get(k)) for k in ("challengeId", "problemId", "id", "_id")
                              if find_challenge_id(node.get(k))), None)
                if found:
                    matches.append(found)
                    return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    if title.strip():
        walk(payload)
    return matches[0] if len(set(matches)) == 1 else None


def _keyed_challenge_id(payload: Any, depth: int = 0) -> str | None:
    if depth > 5:
        return None
    if isinstance(payload, dict):
        for key in ("challengeId", "problemId", "id", "_id"):
            value = payload.get(key)
            if isinstance(value, str) and _CHALLENGE_ID_RE.match(value):
                return value
        # The problem itself before whatever else the payload carries.
        nested = sorted(payload.items(), key=lambda item: str(item[0]).lower() not in {"problem", "challenge", "data"})
        for _, value in nested:
            found = _keyed_challenge_id(value, depth + 1)
            if found:
                return found
    if isinstance(payload, list):
        for value in payload:
            found = _keyed_challenge_id(value, depth + 1)
            if found:
                return found
    return None


def find_challenge_id(payload: Any) -> str | None:
    """Pull the new challenge id out of `problems create --json` output.

    An id under an id key wins, wherever it is nested: the first id-shaped
    string could be a quest or user id, and a wrong challenge id is saved and
    fails every later command.
    """
    keyed = _keyed_challenge_id(payload)
    if keyed:
        return keyed
    if isinstance(payload, str):
        return payload if _CHALLENGE_ID_RE.match(payload) else None
    if isinstance(payload, dict):
        for key in ("challengeId", "problemId", "id", "_id"):
            found = find_challenge_id(payload.get(key))
            if found:
                return found
        for value in payload.values():
            found = find_challenge_id(value)
            if found:
                return found
    if isinstance(payload, list):
        for value in payload:
            found = find_challenge_id(value)
            if found:
                return found
    return None


# What the challenge page marks required (*): without these it refuses every
# check. The other fields (difficulty, estimatedLOC, approach, environment,
# hint) are extras a quest may not keep, so a difference there is only reported.
REQUIRED_TASK_FIELDS = ("title", "language", "category", "githubRepoUrl", "githubCommitHash")
REQUIRED_CONTENT_FILES = ("description.md", "Dockerfile", "test.patch", "solution.patch")


def _same_value(key: str, local: Any, saved: Any) -> bool:
    if isinstance(local, str) and isinstance(saved, str):
        local, saved = local.strip(), saved.strip()
        if key == "githubRepoUrl":
            def canonical(url: str) -> str:
                return url.lower().rstrip("/").removesuffix(".git")

            return canonical(local) == canonical(saved)
        if key in ("language", "category", "githubCommitHash"):
            return local.lower() == saved.lower()
    return local == saved


def _same_text(local: str, saved: Any) -> bool:
    # The editor may normalise line endings and the final newline.
    return isinstance(saved, str) and local.replace("\r\n", "\n").rstrip() == saved.replace("\r\n", "\n").rstrip()


def field_differences(saved: Any, content_dir: Path) -> tuple[list[str], list[str]]:
    """Local fields missing or different in `problems pull --json`:
    (required ones, optional ones)."""
    saved = saved if isinstance(saved, Mapping) else {}
    task = saved.get("task") or {}
    files = saved.get("files") or {}
    required: list[str] = []
    optional: list[str] = []
    task_path = content_dir / "task.json"
    try:
        local = json.loads(task_path.read_text(encoding="utf-8")) if task_path.is_file() else {}
    except ValueError:
        local = {}
    for key, value in local.items():
        if value not in (None, "") and not _same_value(key, value, task.get(key)):
            (required if key in REQUIRED_TASK_FIELDS else optional).append(key)
    for field_name, filename in CONTENT_FIELDS.items():
        path = content_dir / filename
        if path.is_file():
            local_text = path.read_text(encoding="utf-8")
            if local_text.strip() and not _same_text(local_text, files.get(field_name) or ""):
                (required if filename in REQUIRED_CONTENT_FILES else optional).append(filename)
    return required, optional


def unsaved_fields(saved: Any, content_dir: Path) -> list[str]:
    """Required local fields missing or different in `problems pull --json`."""
    return field_differences(saved, content_dir)[0]


UNTITLED_DRAFT = "Untitled problem draft"


def untitled_drafts(payload: Any) -> list[str]:
    """Ids of the unarchived drafts the page's Create button left untitled,
    oldest first, from `problems list --json`. Whether one is really empty is
    for the caller to check with `problems pull`."""
    items = payload
    if isinstance(payload, Mapping):
        items = next((payload[k] for k in ("problems", "items", "data") if isinstance(payload.get(k), list)), [])

    def draft_id(raw: Mapping) -> str | None:
        return next((found for k in ("_id", "id", "problemId", "challengeId")
                     if (found := find_challenge_id(raw.get(k)))), None)

    found = [
        raw for raw in (items if isinstance(items, list) else [])
        if isinstance(raw, Mapping)
        and str(raw.get("status", "")).lower() == "draft"
        and str(raw.get("title", "")).strip() == UNTITLED_DRAFT
        and not raw.get("archived")
        and draft_id(raw)
    ]
    found.sort(key=lambda raw: raw.get("_creationTime") or 0)
    return [str(draft_id(raw)) for raw in found]


def draft_is_empty(content: Any) -> bool:
    """A draft nobody has written into: no files and no field but its title."""
    if not isinstance(content, Mapping):
        return False
    task = content.get("task") or {}
    return not (content.get("files") or {}) and not any(v for k, v in task.items() if k != "title")


def image_failure(payload: Any) -> str:
    """Why Shipd's image is unusable (build error or failed rebuild check), or ""."""
    if not isinstance(payload, Mapping):
        return ""
    image = payload.get("image") or {}
    build = payload.get("build") or {}
    parts = []
    if isinstance(build, Mapping) and build.get("error") and (
        image.get("lastBuildFailedForCurrentInputs") or normalize_status(build.get("status")) == "fail"
    ):
        parts.append(f"Image build failed: {build['error']}")
    if str(image.get("harborStatus") or "").lower() == "failed":
        reason = image.get("harborFailureReason") or "; ".join(map(str, image.get("harborWarnings") or []))
        parts.append(f"Rebuild check failed: {reason or 'no reason given'}")
    return "\n".join(parts)


def parse_json_output(text: str) -> Any:
    """--json output, skipping any notice lines the CLI prints before it."""
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.lstrip().startswith(("{", "[")):
                rest = "\n".join(lines[i:]).lstrip()
                try:
                    # raw_decode: a notice printed after the JSON is skipped too.
                    return json.JSONDecoder().raw_decode(rest)[0]
                except json.JSONDecodeError:
                    continue
        raise


def format_mix(mix: Mapping[str, int]) -> str:
    """{"Nova": 1, "Orion": 4} → "Nova:1,Orion:4" (the --mix syntax)."""
    parts = []
    for agent, count in mix.items():
        if count < 1:
            raise ValueError(f"Run count for {agent} must be ≥ 1 (got {count}).")
        parts.append(f"{agent}:{int(count)}")
    if not parts:
        raise ValueError("Empty run mix.")
    return ",".join(parts)


class ShipdCli:
    backend = "cli"
    install_hint = INSTALL_HINT

    def __init__(
        self,
        *,
        binary: str | None = None,
        quest: str = DEFAULT_QUEST,
        runner: Runner = subprocess.run,
        timeout: int = DEFAULT_TIMEOUT_SEC,
        sleep: Callable[[float], None] = time.sleep,
        use_general_tokens: bool | None = None,
    ) -> None:
        self.binary = binary or os.getenv("SHIPD_CLI", "").strip() or "shipd"
        # The page's "use tokens instead" toggle: charge general tokens, not
        # revision tokens (SHIPD_USE_GENERAL_TOKENS=1).
        if use_general_tokens is None:
            use_general_tokens = os.getenv("SHIPD_USE_GENERAL_TOKENS", "").strip().lower() in {"1", "true", "yes"}
        self.use_general_tokens = use_general_tokens
        self.quest = quest
        self.runner = runner
        self.timeout = timeout
        self.sleep = sleep

    # --- plumbing ---------------------------------------------------------

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def where(self, challenge_id: str, what: str = "checks") -> str:
        """The command that shows ``what`` for a challenge."""
        return {
            "checks": f"shipd checks view {challenge_id}",
            "image": f"shipd image status {challenge_id}",
            "runs": f"shipd runs list {challenge_id}",
            "problem": f"shipd problems view {challenge_id}",
            "content": f"shipd problems pull {challenge_id} --json",
        }.get(what, f"shipd checks view {challenge_id}")

    def close(self) -> None:
        """Nothing to release (the browser backend closes its Chromium here)."""

    def _run(
        self,
        args: list[str],
        *,
        json_output: bool = True,
        timeout: int | None = None,
    ) -> Any:
        retries = RETRY_DELAYS_SEC if tuple(args[:2]) in IDEMPOTENT_COMMANDS or tuple(args[:1]) in IDEMPOTENT_COMMANDS else ()
        for delay in (*retries, None):
            try:
                return self._run_once(args, json_output=json_output, timeout=timeout)
            except ShipdCliMissing:
                raise
            except ShipdCliError as exc:
                if delay is None or not exc.transient:
                    raise
                self.sleep(delay)
        raise AssertionError("unreachable")

    def _run_once(self, args: list[str], *, json_output: bool, timeout: int | None) -> Any:
        argv = [self.binary, *args, "--quest", self.quest]
        if json_output:
            argv.append("--json")
        try:
            result = self.runner(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout,
                env={**os.environ, "SHIPD_NO_UPDATE_CHECK": "1"},
            )
        except FileNotFoundError as exc:
            raise ShipdCliMissing(self.binary) from exc
        except subprocess.TimeoutExpired as exc:
            raise ShipdCliError(args, 124, f"no answer after {exc.timeout:g}s") from exc
        if result.returncode != 0:
            raise ShipdCliError(args, result.returncode, result.stderr or result.stdout)
        if not json_output:
            return result.stdout
        try:
            return parse_json_output(result.stdout or "")
        except json.JSONDecodeError as exc:
            # Exit 0: the command ran. Callers handle a ShipdCliError, not this.
            raise ShipdCliError(args, 0, f"unreadable --json output ({exc}): {(result.stdout or '')[:300]}") from exc

    def _charged(self, args: list[str]) -> list[str]:
        return args + ["--use-general-tokens"] if self.use_general_tokens else args

    @staticmethod
    def _require(confirmed: bool, step: PaidStep) -> None:
        if not confirmed:
            cost = f"{step.tokens:g} tokens" if step.tokens is not None else "Shipd tokens"
            raise UnconfirmedSpend(f"{step.name} spends {cost}; pass confirmed=True after asking the user.")

    # --- read-only ----------------------------------------------------------

    def whoami(self) -> Any:
        return self._run(["whoami"])

    def problems_list(self, *, status: str | None = None, limit: int | None = None) -> Any:
        args = ["problems", "list"]
        if status:
            args += ["--status", status]
        if limit:
            args += ["--limit", str(limit)]
        return self._run(args)

    def problems_view(self, challenge_id: str) -> Any:
        return self._view(["problems", "view", challenge_id])

    def _view(self, args: list[str]) -> dict:
        """A read whose answer must be an object: the pipeline decides what to
        pay for from it, so "nothing printed" is an error, not an empty view."""
        view = self._run(args)
        if not isinstance(view, dict):
            raise ShipdCliError(args, 0, f"expected a JSON object, got {view!r:.200}")
        return view

    def checks_view(self, challenge_id: str) -> Any:
        return self._view(["checks", "view", challenge_id])

    def image_status(self, challenge_id: str) -> Any:
        return self._run(["image", "status", challenge_id])

    def runs_presets(self, challenge_id: str) -> Any:
        return self._run(["runs", "presets", challenge_id])

    def runs_list(self, challenge_id: str) -> Any:
        return self._run(["runs", "list", challenge_id])

    def runs_download(self, challenge_id: str, run_id: str, dest: Path) -> Any:
        return self._run(
            ["runs", "download", challenge_id, "--run", run_id, "--all-artifacts", "-d", str(dest)]
        )

    def pull(self, challenge_id: str, dest: Path) -> Any:
        # With --json `pull` prints the content instead of writing it.
        return self._run(["problems", "pull", challenge_id, "-d", str(dest)], json_output=False)

    def content(self, challenge_id: str) -> Any:
        """The draft's saved fields: {"task": {...}, "files": {...}}."""
        return self._run(["problems", "pull", challenge_id])

    def wait(self, challenge_id: str, *, timeout_min: int = DEFAULT_WAIT_TIMEOUT_MIN) -> Any:
        return self._run(
            ["checks", "wait", challenge_id, "--timeout", str(timeout_min)],
            timeout=timeout_min * 60 + 60,
        )

    # --- draft content and prechecks (reversible) ----------------------------

    def create(self, content_dir: Path) -> Any:
        return self._run(["problems", "create", "-d", str(content_dir)])

    def push(self, challenge_id: str, content_dir: Path) -> Any:
        return self._run(["problems", "push", challenge_id, "-d", str(content_dir)])

    def run_prechecks(self, challenge_id: str) -> Any:
        return self._run(self._charged(["checks", "run-prechecks", challenge_id]))

    # --- token-spending ------------------------------------------------------

    def run_scope_gate(self, challenge_id: str, *, confirmed: bool = False) -> Any:
        self._require(confirmed, SCOPE_GATE)
        return self._run(self._charged(["checks", "run-scope-gate", challenge_id]))

    def image_build(self, challenge_id: str, *, confirmed: bool = False) -> Any:
        self._require(confirmed, IMAGE_BUILD)
        return self._run(["image", "build", challenge_id])

    def run_all_checks(self, challenge_id: str, *, confirmed: bool = False) -> Any:
        self._require(confirmed, QUALITY_CHECKS_STEP)
        return self._run(self._charged(["checks", "run-all", challenge_id]))

    def run_check(self, challenge_id: str, check: str, *, confirmed: bool = False) -> Any:
        if check not in QUALITY_CHECKS:
            raise ValueError(f"Unknown check {check!r} (expected one of {', '.join(QUALITY_CHECKS)})")
        self._require(confirmed, QUALITY_CHECKS_STEP)
        return self._run(self._charged(["checks", "run-check", challenge_id, "--check", check]))

    def runs_start(
        self,
        challenge_id: str,
        mix: Mapping[str, int],
        *,
        batch_name: str | None = None,
        confirmed: bool = False,
    ) -> Any:
        self._require(confirmed, AGENT_RUNS)
        args = ["runs", "start", challenge_id, "--mix", format_mix(mix)]
        if batch_name:
            args += ["--batch-name", batch_name]
        return self._run(self._charged(args))

    def run_trial_qa(self, challenge_id: str, *, confirmed: bool = False) -> Any:
        self._require(confirmed, TRIAL_QA)
        return self._run(self._charged(["checks", "run-trial-qa", challenge_id]))

    def submit(
        self,
        challenge_id: str,
        *,
        as_quest: str | None = None,
        confirm_submit: bool = False,
    ) -> Any:
        if not confirm_submit:
            raise UnconfirmedSpend(
                "problems submit is irreversible; pass confirm_submit=True after the user confirms."
            )
        args = ["problems", "submit", challenge_id, "--yes"]
        if as_quest:
            args += ["--as", as_quest]
        return self._run(args)


# Challenge lifecycle words. Only "draft" was seen live (2026-11-21); the rest
# are tolerant guesses at how Shipd names a submitted / returned challenge.
_ACCEPTED_STATUS_RE = re.compile(r"accept|approved|paid|complete", re.I)
_RETURNED_STATUS_RE = re.compile(
    r"revert|return|revision.?request|changes?.?request|request.?changes|reject|needs?.?(work|changes)|rework", re.I,
)
_PENDING_STATUS_RE = re.compile(r"submit|review|verif|pending|queued|in.?progress", re.I)
_FEEDBACK_KEY_RE = re.compile(r"feedback|review|reason|note|comment|finding|message|revert", re.I)


def submit_verification(problem_view: Any) -> tuple[str, str]:
    verification = (problem_view.get("submitVerification") or {}) if isinstance(problem_view, Mapping) else {}
    return str(verification.get("status") or ""), str(verification.get("failureSummary") or "")


def challenge_status(problem_view: Any) -> str:
    """accepted | returned | pending | draft | unknown, from `problems view --json`."""
    raw = ""
    if isinstance(problem_view, Mapping):
        for key in ("status", "state", "reviewStatus"):
            value = problem_view.get(key)
            if isinstance(value, str):
                raw = value
                break
        if not raw:
            raw = str(_find_status_value(problem_view) or "")
    if _RETURNED_STATUS_RE.search(raw):
        return "returned"
    if _ACCEPTED_STATUS_RE.search(raw):
        return "accepted"
    if re.search(r"draft", raw, re.I):
        return "draft"
    if _PENDING_STATUS_RE.search(raw):
        return "pending"
    return "unknown"


def extract_feedback(payload: Any, *, depth: int = 0, limit: int = 12_000) -> str:
    """Reviewer/revert text from a JSON payload: strings under feedback-like keys."""
    found: list[str] = []

    def walk(node: Any, level: int, under_feedback: bool) -> None:
        if level > 6 or sum(len(f) for f in found) > limit:
            return
        if isinstance(node, Mapping):
            for key, value in node.items():
                walk(value, level + 1, under_feedback or bool(_FEEDBACK_KEY_RE.search(str(key))))
        elif isinstance(node, list):
            for value in node:
                walk(value, level + 1, under_feedback)
        elif isinstance(node, str) and under_feedback and len(node.strip()) > 20:
            text = node.strip()
            if text not in found:
                found.append(text)

    walk(payload, depth, False)
    return "\n\n".join(found)[:limit]
