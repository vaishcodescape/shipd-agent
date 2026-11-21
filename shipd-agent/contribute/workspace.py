# The contribution's working clone, the tools the builder agents use on it,
# and turning the agents' edits into test.patch / solution.patch.
#
# Agent commands never run on the host: run_in_container executes them in the
# contribution's dev image with --network none and the repo mounted read-only
# (copied over /app first, so dependencies installed by the Dockerfile stay).

from __future__ import annotations

import re
import shlex
import subprocess
import uuid
from pathlib import Path
from typing import Callable

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from review.docker_tests import _default_run_cmd
from review.token_budget import truncate_text
from contribute.gates import (
    PLATFORM,
    QUEST_PATH_RE,
    QUEST_WORD_RE,
    built_dockerfile,
    docker_build,
    dockerfile_digest,
    image_tag,
)
from contribute.state import Contribution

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
    def __init__(self, c: Contribution, *, run_cmd: Callable | None = None) -> None:
        self.c = c
        self.repo = c.repo_dir
        self.run_cmd = run_cmd or _default_run_cmd
        self.dev_tag = image_tag(c)
        # Write policy for the current phase: None = any path.
        self.write_policy: Callable[[str], str | None] | None = None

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
        if QUEST_WORD_RE.search(re.sub(r"olympus-base-\w+", "", content)):
            return "Refused: content mentions Shipd/Olympus."
        self.c.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.c.artifact(name).write_text(content, encoding="utf-8")
        return f"Wrote artifacts/{name}."

    # --- containers -------------------------------------------------------------

    def build_image(self) -> str:
        if not self.c.artifact("Dockerfile").is_file():
            return "Error: write the Dockerfile first (write_artifact)."
        # Source edits do not need a rebuild: run_in_container copies the tree
        # over /app. Rebuilding the same Dockerfile re-uploads the context and
        # can recompile every dependency under amd64 emulation.
        if built_dockerfile(self.run_cmd, self.dev_tag) == dockerfile_digest(self.c):
            return "docker build exit 0\n(reused the existing image for this Dockerfile)"
        # The /app/target volume survives a rebuild: cargo's fingerprints include
        # the compiler and RUSTFLAGS, so only what the change affects recompiles.
        code, out = docker_build(self.run_cmd, self.c, self.dev_tag, timeout=3600)
        tail = out[-OUTPUT_MAX_CHARS:]
        return f"docker build exit {code}\n{tail}"

    def ensure_image(self) -> str:
        """build_image, reusing an image built from this exact Dockerfile."""
        return self.build_image()

    @property
    def target_volume(self) -> str:
        return f"{self.dev_tag}-target"

    def run_in_container(self, command: str, timeout_sec: int = 600) -> str:
        # The image only downloads dependencies, and each call is a fresh container,
        # so /app/target (cargo, maven) lives in a named volume: the first compile
        # is paid once and a timed-out compile resumes on the next call. The command
        # is timed out inside the container so it exits on its own; a host timeout
        # alone would leave it compiling next to the agent's retry.
        # Copying the tree in and starting an emulated container alone takes
        # several seconds; shorter limits only waste a call.
        timeout_sec = max(timeout_sec, MIN_RUN_TIMEOUT)
        inner = timeout_sec - 20
        name = f"{self.dev_tag}-run-{uuid.uuid4().hex[:8]}"
        script = (
            "tar -C /src --exclude=.git -cf - . | tar -C /app -xf - && cd /app && "
            f"timeout -k 10 {inner} bash -c {shlex.quote(command)}; rc=$?; "
            f'[ "$rc" = 124 ] && echo "timed out after {inner}s; build output in /app/target '
            'is kept, so rerunning continues the compile"; exit "$rc"'
        )
        argv = [
            "docker", "run", "--rm", "--name", name, "--platform", PLATFORM, "--network", "none",
            "-v", f"{self.repo.resolve()}:/src:ro",
            "-v", f"{self.target_volume}:/app/target",
            # The agents rebuild the same crate many times: incremental builds
            # (off in most of our Dockerfiles, which suit one-shot gate runs) and
            # Go's build cache, kept in the persisted volume, make that fast.
            "-e", "CARGO_INCREMENTAL=1", "-e", "GOCACHE=/app/target/.gocache",
            self.dev_tag, "/bin/bash", "-c", script,
        ]
        code, out = self.run_cmd(argv, cwd=self.repo, timeout=timeout_sec)
        if code == 124:
            self.run_cmd(["docker", "rm", "-f", name], timeout=60)
        if "Unable to find image" in out or "No such image" in out:
            return "Error: no dev image yet; call build_image first."
        return f"exit {code}\n" + (out[-OUTPUT_MAX_CHARS:] if len(out) > OUTPUT_MAX_CHARS else out)

    def remove_image(self) -> None:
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
                "(the current repo files are copied in first). Allow at least 60 s; a first "
                "compile of a large Rust/C++/Java project can take 15–20 min, so give builds "
                "timeout_sec=1800. Build output in /app/target is kept between calls.",
                args_schema=RunInput,
            )
        ]
        if with_build:
            tools += [
                StructuredTool.from_function(self.write_artifact, name="write_artifact",
                                             description="Write the Dockerfile.", args_schema=WriteArtifactInput),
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


def github_search(repo: str, query: str, *, limit: int = 10, runner=subprocess.run) -> str:
    """PRs (any state) and issues matching ``query`` in ``repo``, one per line."""
    lines = []
    for kind in ("prs", "issues"):
        try:
            result = runner(
                ["gh", "search", kind, query, "--repo", repo, "--limit", str(limit),
                 "--json", "number,title,state,url"],
                capture_output=True, text=True, timeout=60,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            lines.append(f"{kind}: search failed ({exc})")
            continue
        if result.returncode != 0:
            lines.append(f"{kind}: search failed ({result.stderr.strip()[:200]})")
            continue
        import json

        for hit in json.loads(result.stdout or "[]"):
            lines.append(f"{kind[:-1]} #{hit['number']} [{hit['state']}] {hit['title']} — {hit['url']}")
    return "\n".join(lines) or "(no matching PRs or issues)"
