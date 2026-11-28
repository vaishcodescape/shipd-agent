"""Local contribution workspaces and the Shipd CLI content-file contract."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

ARTIFACT_FILES = (
    "task.json", "description.md", "Dockerfile", "test.patch", "solution.patch",
    "approach.md", "environment.md",
)
OPTIONAL_FILES = ("hint.md", "hint-justification.md")
CATEGORIES = ("Feature Request", "Bugfix", "Refactor")
SHA_RE = re.compile(r"[0-9a-f]{40}")
ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,199}")
MAX_FILE_BYTES = 6 * 1024 * 1024


@dataclass(frozen=True)
class Contribution:
    id: str
    repo: str
    base_commit: str = ""
    workspace: Path | None = None
    content: Path | None = None

    @property
    def root(self) -> Path:
        return self.workspace or Path(os.environ.get("CONTRIBUTIONS_DIR", "contributions")) / self.id

    @property
    def repo_dir(self) -> Path:
        return self.root / "repo"

    @property
    def artifacts_dir(self) -> Path:
        return self.content or self.root / "artifacts"

    def artifact(self, name: str) -> Path:
        return self.artifacts_dir / name


def read_file(path: Path, *, limit: int = MAX_FILE_BYTES) -> bytes:
    """Read bounded content without following an artifact symlink or opening a pipe."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(f"{path.name} must be a regular file.")
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f"{path.name} exceeds {limit:,} bytes.")
    return content


def read_json(path: Path) -> dict:
    value = json.loads(read_file(path))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object.")
    return value


def write_file(path: Path, content: bytes) -> None:
    handle = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, value: dict) -> None:
    write_file(path, (json.dumps(value, indent=2) + "\n").encode())


def directory(path: Path) -> Path:
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"Expected a local directory at {path}.")
    return path


def content_files(c: Contribution) -> tuple[dict[str, bytes], list[str]]:
    directory(c.artifacts_dir)
    files = {}
    missing = []
    for name in (*ARTIFACT_FILES, *OPTIONAL_FILES):
        try:
            content = read_file(c.artifact(name))
        except FileNotFoundError:
            content = b""
        if content.strip():
            files[name] = content
        elif name in ARTIFACT_FILES:
            missing.append(name)
    if any(name in files for name in OPTIONAL_FILES):
        missing.extend(name for name in OPTIONAL_FILES if name not in files)
    return files, missing


def digest(files: dict[str, bytes]) -> str:
    manifest = {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


@contextmanager
def workspace_lock(c: Contribution):
    fd = os.open(c.root / ".mcp.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"Workspace {c.id} is busy. Check its status and retry.") from exc
        yield
    finally:
        os.close(fd)
