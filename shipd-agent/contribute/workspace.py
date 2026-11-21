# The contribution's working clone, the tools the builder agents use on it,
# and turning the agents' edits into test.patch / solution.patch.
#
# Agent commands never run on the host: run_in_container executes them with
# `docker exec` in one long-lived dev container per contribution (--network
# none, repo mounted read-only at /src). Before each command only the files
# changed since the clean commit are synced into /app, so dependencies the
# Dockerfile installed stay and no command pays for a container start.

from __future__ import annotations

import json
import re
import shlex
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from review.docker_tests import _default_run_cmd
from review.token_budget import truncate_text
from contribute.gates import (
    DOCKER_WORK_SLOTS,
    PLATFORM,
    QUEST_PATH_RE,
    QUEST_WORD_RE,
    built_dockerfile,
    docker_build,
    docker_seconds,
    dockerfile_digest,
    dockerfile_gate,
    format_gates,
    image_tag,
    run_build_with_progress,
    strip_ansi,
)
from contribute.state import ARTIFACT_FILES, Contribution, raise_if_stopped

READ_MAX_CHARS = 16_000
OUTPUT_MAX_CHARS = 8_000
MIN_RUN_TIMEOUT = 60
DEFAULT_COMMAND_TIMEOUT = 900

# Paths only the test phase may write: test.sh at the root, test files and
# test fixture directories.
_TEST_PATH_RE = re.compile(
    r"(^test\.sh$)|(^|/)(tests?|__tests__|spec|specs|testdata|test_data|fixtures)/"
    r"|(^|/)test_[^/]+$|_test\.[a-z]+$|\.(test|spec)\.[a-z]+$|Tests?\.(java|kt)$|(^|/)conftest\.py$",
    re.I,
)

# Files the agents may write into artifacts/ directly.
WRITABLE_ARTIFACTS = ("Dockerfile",)


def is_test_path(path: str) -> bool:
    return bool(_TEST_PATH_RE.search(path.replace("\\", "/")))


class ReadFileInput(BaseModel):
    path: str = Field(description="Path relative to the repo root")


class ListDirectoryInput(BaseModel):
    path: str = Field(default=".", description="Directory relative to the repo root")
    max_depth: int = Field(default=2, ge=0, le=4)


class SearchInput(BaseModel):
    pattern: str = Field(description="Regex to search for")
    glob: str = Field(default="*", description="File glob filter, e.g. '*.go'")


class WriteFileInput(BaseModel):
    path: str = Field(description="Path relative to the repo root")
    content: str = Field(description="Full new file content")


class EditFileInput(BaseModel):
    path: str = Field(description="Path relative to the repo root")
    old: str = Field(description="Exact text to replace; must occur exactly once")
    new: str = Field(description="Replacement text")


class DeleteFileInput(BaseModel):
    path: str


class WriteArtifactInput(BaseModel):
    name: str = Field(description="Artifact file name: Dockerfile")
    content: str


class RunInput(BaseModel):
    command: str = Field(description="Shell command, run in /app inside the offline container")
    timeout_sec: int = Field(default=600, ge=10, le=3600)


class GithubSearchInput(BaseModel):
    query: str = Field(description="Keywords, e.g. 'distinct aggregation'")


class Workspace:
    def __init__(self, c: Contribution, *, run_cmd: Callable | None = None, log=None) -> None:
        self.c = c
        self.repo = c.repo_dir
        self.run_cmd = run_cmd or _default_run_cmd
        self.run_build = self.run_cmd
        if run_cmd is None and log is not None:
            self.run_build = lambda argv, **kwargs: run_build_with_progress(argv, log=log, **kwargs)
        self.log = log
        self.dev_tag = image_tag(c)
        # Write policy for the current phase: None = any path.
        self.write_policy: Callable[[str], str | None] | None = None
        self.deadline: float | None = None
        # Whether this object started the dev container, and every path synced
        # into it (a path reverted on the host must be synced back).
        self._live = False
        self._synced: set[str] = set()

    # --- paths ----------------------------------------------------------------

    def _path(self, rel: str) -> Path:
        target = (self.repo / rel).resolve()
        try:
            target.relative_to(self.repo.resolve())
        except ValueError as exc:
            raise ValueError(f"Path escapes the repo: {rel}") from exc
        if ".git" in target.relative_to(self.repo.resolve()).parts:
            raise ValueError("The .git directory is off limits.")
        return target

    def _check_write(self, rel: str) -> str | None:
        if QUEST_PATH_RE.search(rel):
            return f"Refused: {rel} — no files or directories named challenge, quest or olympus."
        if self.write_policy is not None:
            return self.write_policy(rel)
        return None

    # --- read tools -------------------------------------------------------------

    def read_file(self, path: str) -> str:
        try:
            target = self._path(path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not target.is_file():
            return f"Error: not a file: {path}"
        text = target.read_text(encoding="utf-8", errors="replace")
        return truncate_text(text, READ_MAX_CHARS, label=path) if len(text) > READ_MAX_CHARS else text

    def list_directory(self, path: str = ".", max_depth: int = 2) -> str:
        try:
            root = self._path(path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not root.is_dir():
            return f"Error: not a directory: {path}"
        lines: list[str] = []

        def walk(directory: Path, depth: int) -> None:
            if depth > max_depth or len(lines) > 400:
                return
            for entry in sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                if entry.name in {".git", "node_modules", "target", "__pycache__"}:
                    continue
                lines.append("  " * depth + str(entry.relative_to(self.repo)) + ("/" if entry.is_dir() else ""))
                if entry.is_dir():
                    walk(entry, depth + 1)

        walk(root, 0)
        return "\n".join(lines[:400]) or "(empty)"

    def search(self, pattern: str, glob: str = "*") -> str:
        try:
            result = subprocess.run(
                ["rg", "--line-number", "--no-heading", "--max-count", "20", "--glob", glob, pattern, "."],
                cwd=self.repo, capture_output=True, text=True, timeout=60,
            )
            out = result.stdout.strip()
        except FileNotFoundError:
            from review.tools import _python_search

            out = _python_search(self.repo, pattern, glob)
        except subprocess.TimeoutExpired:
            return "Error: search timed out; narrow the pattern or glob."
        return truncate_text(out, OUTPUT_MAX_CHARS, label="search") if out else "(no matches)"

    # --- write tools ------------------------------------------------------------

    def write_file(self, path: str, content: str) -> str:
        refused = self._check_write(path)
        if refused:
            return refused
        if QUEST_WORD_RE.search(content):
            return "Refused: content mentions Shipd/Olympus; write it as a normal PR to this repo."
        try:
            target = self._path(path)
        except ValueError as exc:
            return f"Error: {exc}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        if target == self.repo.resolve() / "test.sh":
            target.chmod(target.stat().st_mode | 0o111)
        return f"Wrote {path} ({len(content.splitlines())} lines)."

    def edit_file(self, path: str, old: str, new: str) -> str:
        refused = self._check_write(path)
        if refused:
            return refused
        if QUEST_WORD_RE.search(new):
            return "Refused: content mentions Shipd/Olympus."
        try:
            target = self._path(path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not target.is_file():
            return f"Error: not a file: {path}"
        text = target.read_text(encoding="utf-8")
        count = text.count(old)
        if count != 1:
            return f"Error: the old text occurs {count} times in {path}; it must occur exactly once."
        target.write_text(text.replace(old, new, 1), encoding="utf-8")
        return f"Edited {path}."

    def delete_file(self, path: str) -> str:
        refused = self._check_write(path)
        if refused:
            return refused
        try:
            target = self._path(path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not target.is_file():
            return f"Error: not a file: {path}"
        target.unlink()
        return f"Deleted {path}."

    def write_artifact(self, name: str, content: str) -> str:
        if name not in WRITABLE_ARTIFACTS:
            return f"Refused: only {', '.join(WRITABLE_ARTIFACTS)} can be written here."
        path = self.c.artifact(name)
        if path.is_symlink() or path.resolve().parent != self.c.root.resolve() / "artifacts":
            return "Refused: the artifact must be kept in this contribution's artifacts directory."
        if QUEST_WORD_RE.search(re.sub(r"olympus-base-\w+", "", content)):
            return "Refused: content mentions Shipd/Olympus."
        gate = dockerfile_gate(self.c, text=content)
        if gate.blocking:
            return "Refused: fix the Dockerfile before saving it.\n" + format_gates([gate])
        self.c.artifacts_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return f"Wrote artifacts/{name}."

    def read_artifact(self, name: str) -> str:
        if name not in ARTIFACT_FILES:
            return "Error: use one of " + ", ".join(ARTIFACT_FILES)
        path = self.c.artifact(name)
        if path.is_symlink() or path.resolve().parent != self.c.root.resolve() / "artifacts":
            return "Refused: the artifact must be kept in this contribution's artifacts directory."
        if not path.is_file():
            return f"Error: artifacts/{name} has not been written yet."
        return truncate_text(path.read_text(encoding="utf-8"), READ_MAX_CHARS, label=name)

    # --- containers -------------------------------------------------------------

    def build_image(self) -> str:
        if not self.c.artifact("Dockerfile").is_file():
            return "Error: write the Dockerfile first (write_artifact)."
        # Source edits do not need a rebuild: run_in_container syncs the tree
        # into /app. Rebuilding the same Dockerfile re-uploads the context.
        timeout = docker_seconds(self.deadline, 30)
        if not timeout:
            return "docker build exit 124\nThe creation budget expired before the image check."
        if built_dockerfile(self.run_cmd, self.dev_tag, timeout=timeout) == dockerfile_digest(self.c):
            if self.log is not None:
                self.log("Reusing the existing Docker image.")
            return "docker build exit 0\n(reused the existing image for this Dockerfile)"
        timeout = docker_seconds(self.deadline, 3600)
        if timeout <= 0:
            return "docker build exit 124\nThe creation budget expired before the build could start."
        code, out = docker_build(self.run_build, self.c, self.dev_tag, timeout=timeout, log=self.log)
        if code == 0:
            self._stop_container()  # it runs the old image
        tail = strip_ansi(out[-OUTPUT_MAX_CHARS:])
        return f"docker build exit {code}\n{tail}"

    def ensure_image(self) -> str:
        """build_image, reusing an image built from this exact Dockerfile."""
        return self.build_image()

    @property
    def target_volume(self) -> str:
        # Cache volume of earlier versions (Rust builds); removed with the image.
        return f"{self.dev_tag}-target"

    @property
    def container_name(self) -> str:
        return f"{self.dev_tag}-dev"

    def _stop_container(self) -> None:
        self.run_cmd(["docker", "rm", "-f", self.container_name], timeout=10)
        self._live = False
        self._synced = set()

    def close(self) -> None:
        if self._live:
            self._stop_container()

    def _start_container(self) -> tuple[int, str]:
        # One left by an earlier process may hold stale files or an old image.
        self._stop_container()
        timeout = docker_seconds(self.deadline, 60)
        if not timeout:
            return 124, "The creation budget expired before the dev container could start."
        code, out = self.run_cmd([
            "docker", "run", "-d", "--name", self.container_name, "--platform", PLATFORM, "--pull", "never",
            "--network", "none", "-v", f"{self.repo.resolve()}:/src:ro",
            "--entrypoint", "tail", self.dev_tag, "-f", "/dev/null",
        ], cwd=self.repo, timeout=timeout)
        self._live = code == 0
        if code == 124:
            self._stop_container()
        return code, out

    def _sync_script(self) -> str:
        """Shell that brings /app in line with the host tree's changes."""
        paths = sorted(set(self.changed_files()) | self._synced)
        self._synced = set(paths)
        present = [p for p in paths if (self.repo / p).is_file()]
        gone = [p for p in paths if not (self.repo / p).exists()]
        steps = []
        if present:
            steps.append("tar -C /src -cf - -- " + " ".join(shlex.quote(p) for p in present) + " | tar -C /app -xf -")
        if gone:
            steps.append("rm -f -- " + " ".join(shlex.quote(f"/app/{p}") for p in gone))
        return " && ".join(steps)

    def run_in_container(self, command: str, timeout_sec: int = 600, *, _rebuilt: bool = False) -> str:
        # The command is timed out inside the container so it exits on its own;
        # a host timeout alone would leave it running next to the agent's retry.
        raise_if_stopped()
        timeout_sec = max(timeout_sec, MIN_RUN_TIMEOUT)
        expired = "exit 124\nThe creation budget expired before the Docker command could start."
        if not docker_seconds(self.deadline, timeout_sec):
            return expired
        if not self._live:
            code, out = self._start_container()
            if code != 0:
                if ("Unable to find image" in out or "No such image" in out or "pull access denied" in out):
                    # The image can vanish under a later step (a docker prune, a
                    # Docker Desktop reset), and only the environment agent has build_image.
                    if self.c.artifact("Dockerfile").is_file() and not _rebuilt:
                        built = self.build_image()
                        if built.startswith("docker build exit 0"):
                            return self.run_in_container(command, timeout_sec, _rebuilt=True)
                        return f"Error: the dev image was missing and rebuilding it failed.\n{built}"
                    return "Error: no dev image yet; call build_image first."
                return f"Error: the dev container did not start.\n{out[-OUTPUT_MAX_CHARS:]}"
        sync = self._sync_script()
        if not DOCKER_WORK_SLOTS.acquire(timeout=docker_seconds(self.deadline, timeout_sec)):
            return "exit 124\nTimed out waiting for a Docker command slot."
        try:
            timeout_sec = docker_seconds(self.deadline, timeout_sec)
            if not timeout_sec:
                return expired
            inner = max(1, timeout_sec - 20)
            script = (
                (f"{sync} && " if sync else "") + "cd /app && "
                f"timeout -k 10 {inner} bash -c {shlex.quote(command)}; rc=$?; "
                f'[ "$rc" = 124 ] && echo "timed out after {inner}s"; exit "$rc"'
            )
            code, out = self.run_cmd(
                ["docker", "exec", self.container_name, "/bin/bash", "-c", script], cwd=self.repo, timeout=timeout_sec,
            )
        finally:
            DOCKER_WORK_SLOTS.release()
        if code == 124 or "is not running" in out or "No such container" in out:
            # Stragglers die with the container; the next call starts a fresh one.
            self._stop_container()
            if code != 124 and not _rebuilt:
                return self.run_in_container(command, timeout_sec, _rebuilt=True)
        # The runner's first line echoes the whole exec script (sync file list
        # included); the agent would pay tokens for it on every call.
        first, _, rest = out.partition("\n")
        if first.startswith("docker exec ") and "→ exit" in first:
            out = rest
        out = strip_ansi(out)
        return f"exit {code}\n" + (out[-OUTPUT_MAX_CHARS:] if len(out) > OUTPUT_MAX_CHARS else out)

    def remove_image(self) -> None:
        self._stop_container()
        self.run_cmd(["docker", "rmi", "-f", self.dev_tag], timeout=120)
        self.run_cmd(["docker", "volume", "rm", "-f", self.target_volume], timeout=120)

    # --- git ----------------------------------------------------------------------

    def _git(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True, timeout=120)
        if check and result.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
        return result.stdout

    def changed_files(self) -> list[str]:
        """Modified, added (untracked) and deleted paths relative to HEAD."""
        out = self._git("status", "--porcelain", "-z", "--untracked-files=all")
        paths = []
        for entry in out.split("\0"):
            if len(entry) > 3:
                paths.append(entry[3:])
        return sorted(set(paths))

    def diff(self, files: list[str]) -> str:
        """Unified git diff of ``files`` (new files included), index left untouched."""
        if not files:
            return ""
        untracked = [f for f in files if (self.repo / f).exists() and not self._git("ls-files", "--", f).strip()]
        if untracked:
            self._git("add", "--intent-to-add", "--", *untracked)
        try:
            return self._git("diff", "--binary", "HEAD", "--", *files)
        finally:
            if untracked:
                self._git("reset", "-q", "--", *untracked)

    def reset_clean(self) -> None:
        """Drop every working-tree change (the work is saved in the patches)."""
        self._git("checkout", "-q", "--", ".")
        self._git("clean", "-fdq")

    def apply_patch(self, patch: Path) -> None:
        if patch.is_file() and patch.stat().st_size > 1:
            self._git("apply", "--whitespace=nowarn", str(patch.resolve()))

    # --- tool sets ----------------------------------------------------------------

    def read_tools(self) -> list[StructuredTool]:
        return [
            StructuredTool.from_function(self.read_file, name="read_repo",
                                         description="Read a file in this contribution's repository.",
                                         args_schema=ReadFileInput),
            StructuredTool.from_function(self.list_directory, name="list_directory",
                                         description="List a repo directory tree.", args_schema=ListDirectoryInput),
            StructuredTool.from_function(self.search, name="search_repo",
                                         description="Regex search across the repo (ripgrep).", args_schema=SearchInput),
        ]

    def write_tools(self) -> list[StructuredTool]:
        return [
            StructuredTool.from_function(self.write_file, name="write_repo",
                                         description="Create or overwrite a file in this contribution's repository.",
                                         args_schema=WriteFileInput),
            StructuredTool.from_function(self.edit_file, name="edit_repo",
                                         description="Replace one exact snippet in a repository file.",
                                         args_schema=EditFileInput),
            StructuredTool.from_function(self.delete_file, name="delete_repo",
                                         description="Delete a file in this contribution's repository.",
                                         args_schema=DeleteFileInput),
        ]

    def container_tools(self, *, with_build: bool = False) -> list[StructuredTool]:
        tools = [
            StructuredTool.from_function(
                self.run_in_container, name="run_in_container",
                description="Run a shell command in /app inside the offline dev container "
                "(your repo edits are synced in first; files the command writes stay for the "
                "next call). Allow at least 60 s. Prefer one test file or a name filter over "
                "the whole suite.",
                args_schema=RunInput,
            )
        ]
        if with_build:
            tools += [
                StructuredTool.from_function(
                    self.read_artifact, name="read_artifact",
                    description="Read a saved contribution artifact by name, such as Dockerfile or test.patch.",
                ),
                StructuredTool.from_function(self.write_artifact, name="write_artifact",
                                             description="Validate and save a complete Dockerfile. If rejected, repair "
                                             "the findings and try again; the previous file stays on disk.",
                                             args_schema=WriteArtifactInput),
                StructuredTool.from_function(self.build_image, name="build_image",
                                             description="Build the dev image from the Dockerfile."),
            ]
        return tools

    def github_tools(self) -> list[StructuredTool]:
        repo = self.c.repo

        def search_github(query: str) -> str:
            return github_search(repo, query)

        return [
            StructuredTool.from_function(
                search_github, name="search_github",
                description="Search this repo's PRs (open, merged, closed) and issues for a topic, "
                "to rule out work that already exists or was declined.",
                args_schema=GithubSearchInput,
            )
        ]


# GitHub's search API allows 30 requests a minute per user. Every worker in
# this process and every ideation agent's search shares that, so searches
# queue here instead of failing with HTTP 403 halfway through ideation.
SEARCH_PER_MINUTE = 28
SEARCH_RATE_LIMIT_RE = re.compile(r"rate limit|HTTP 403|HTTP 429", re.I)
SEARCH_RETRY_WAIT_SEC = 30
_search_lock = threading.Lock()
_search_times: deque[float] = deque()
_search_cache: dict[tuple[str, str, str, int], list[str]] = {}


def throttle_search(*, now: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
    """Wait until one more search request fits in the per-minute limit."""
    with _search_lock:
        while True:
            t = now()
            while _search_times and t - _search_times[0] >= 60:
                _search_times.popleft()
            if len(_search_times) < SEARCH_PER_MINUTE:
                _search_times.append(t)
                return
            sleep(60 - (t - _search_times[0]) + 0.5)


def github_search(
    repo: str, query: str, *, limit: int = 10, runner=subprocess.run, sleep: Callable[[float], None] = time.sleep,
) -> str:
    """PRs (any state) and issues matching ``query`` in ``repo``, one per line.

    A search that still fails after the rate-limit retries shows up as a
    "search failed" line: callers must not read it as "no duplicates".
    """
    lines = []
    for kind in ("prs", "issues"):
        key = (repo.lower(), kind, query, limit)
        if key in _search_cache:
            lines.extend(_search_cache[key])
            continue
        failure = ""
        for attempt in range(3):
            throttle_search(sleep=sleep)
            try:
                result = runner(
                    ["gh", "search", kind, query, "--repo", repo, "--limit", str(limit),
                     "--json", "number,title,state,url"],
                    capture_output=True, text=True, timeout=60,
                )
            except FileNotFoundError as exc:
                failure = f"{kind}: search failed ({exc})"
                break
            except subprocess.TimeoutExpired as exc:
                failure = f"{kind}: search failed ({exc})"
                continue
            if result.returncode == 0:
                hits = [
                    f"{kind[:-1]} #{hit['number']} [{hit['state']}] {hit['title']} — {hit['url']}"
                    for hit in json.loads(result.stdout or "[]")
                ]
                _search_cache[key] = hits
                lines.extend(hits)
                failure = ""
                break
            failure = f"{kind}: search failed ({result.stderr.strip()[:200]})"
            if not SEARCH_RATE_LIMIT_RE.search(result.stderr or ""):
                break
            if attempt < 2:
                sleep(SEARCH_RETRY_WAIT_SEC * (attempt + 1))
        if failure:
            lines.append(failure)
    return "\n".join(lines) or "(no matching PRs or issues)"


def search_failed(search_output: str) -> bool:
    return "search failed" in search_output
