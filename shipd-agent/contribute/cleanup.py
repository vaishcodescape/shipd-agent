# Disk cleanup for finished contributions, and getting the clone back when a
# returned submission needs revising.
#
# After submit, everything Shipd or a revision needs lives in artifacts/,
# notes.json and state.json (a few KB). The clone, the gate and rollout
# downloads, the dev image (often several GB) and its build-cache volumes are
# all re-creatable, so they go.

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from contribute.gates import image_tag
from contribute.state import Contribution

# Directories under the contribution root that are safe to delete.
SCRATCH_DIRS = ("repo", "gate-runs", "runs")
# Every container, image and volume contributor mode makes starts with this.
DOCKER_PREFIX = "contrib-dev-"


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def release_disk(
    c: Contribution, *, run_cmd: Callable | None = None, log: Callable[[str], None] = print,
    prune_build_cache: bool = True,
) -> None:
    """Delete the clone, downloads, dev image and cache volumes; keep the artifacts."""
    from review.docker_tests import _default_run_cmd

    run_cmd = run_cmd or _default_run_cmd
    freed = 0
    for name in SCRATCH_DIRS:
        path = c.root / name
        if path.exists():
            freed += _size(path)
            shutil.rmtree(path, ignore_errors=True)
    tag = image_tag(c)
    run_cmd(["docker", "rm", "-f", f"{tag}-dev"], timeout=60)
    run_cmd(["docker", "rmi", "-f", tag], timeout=120)
    # The workspace's build cache plus any gate caches a crashed round left behind.
    _code, listed = run_cmd(["docker", "volume", "ls", "-q", "--filter", f"name=^{tag}-"], timeout=60)
    volumes = [v for v in listed.splitlines() if v.startswith(f"{tag}-")]
    run_cmd(["docker", "volume", "rm", "-f", *dict.fromkeys([f"{tag}-target", *volumes])], timeout=120)
    if prune_build_cache:
        run_cmd(["docker", "builder", "prune", "-f"], timeout=300)
    log(f"Cleaned up {c.id}: removed the clone, downloads ({_human(freed)}), "
        "Docker image and build caches; kept artifacts/.")


def holds_unpackaged_work(c: Contribution) -> bool:
    """The solution is written but not yet split into patches: the clone has the only copy."""
    notes = c.root / "notes.json"
    if not notes.is_file():
        return False
    try:
        data = json.loads(notes.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return "solution_files" in data and "packaged" not in data


def release_after_interrupt(
    contributions: list[Contribution], *, run_cmd: Callable | None = None, log: Callable[[str], None] = print,
) -> None:
    """Clear what a killed batch leaves behind, for every contribution.

    A forced stop kills the agents mid-step: dev and gate containers keep
    running, and images, volumes, BuildKit cache, clones and gate reports
    stay on disk. Everything goes except artifacts/, notes.json and
    state.json, plus a clone that still holds an unpackaged solution
    (resume would otherwise package an empty one).
    """
    from review.docker_tests import _default_run_cmd

    run_cmd = run_cmd or _default_run_cmd

    def names(argv: list[str]) -> list[str]:
        code, out = run_cmd(argv, timeout=60)
        if code != 0:
            return []
        return [line.strip() for line in out.splitlines() if line.strip().startswith(DOCKER_PREFIX)]

    containers = names(["docker", "ps", "-a", "--filter", f"name=^{DOCKER_PREFIX}", "--format", "{{.Names}}"])
    if containers:
        run_cmd(["docker", "rm", "-f", *containers], timeout=120)
    images = names(["docker", "images", "--filter", f"reference={DOCKER_PREFIX}*",
                    "--format", "{{.Repository}}:{{.Tag}}"])
    if images:
        run_cmd(["docker", "rmi", "-f", *images], timeout=300)
    volumes = names(["docker", "volume", "ls", "-q", "--filter", f"name=^{DOCKER_PREFIX}"])
    if volumes:
        run_cmd(["docker", "volume", "rm", "-f", *volumes], timeout=120)
    run_cmd(["docker", "builder", "prune", "-f"], timeout=300)

    freed, kept = 0, []
    for c in contributions:
        for name in SCRATCH_DIRS:
            path = c.root / name
            if not path.exists():
                continue
            if name == "repo" and holds_unpackaged_work(c):
                kept.append(c.id)
                continue
            freed += _size(path)
            shutil.rmtree(path, ignore_errors=True)
    # git-archive copies of the clone made for image builds (gates._head_tree).
    for path in Path(tempfile.gettempdir()).glob("shipd-docker-*"):
        freed += _size(path)
        shutil.rmtree(path, ignore_errors=True)
    log(f"Cleared after the forced stop: {len(containers)} container(s), {len(images)} image(s), "
        f"{len(volumes)} volume(s), the build cache, and {_human(freed)} of clones and reports.")
    if kept:
        log("Kept the clone of " + ", ".join(kept) + ": its solution is not packaged yet.")


def reclaim_disk(
    contributions: list[Contribution], *, finished: set[str], run_cmd: Callable | None = None,
    log: Callable[[str], None] = print,
) -> None:
    """Free what no unfinished work needs: finished contributions' storage and the build cache."""
    from review.docker_tests import _default_run_cmd

    run_cmd = run_cmd or _default_run_cmd
    for c in contributions:
        if c.stage in finished and any((c.root / name).exists() for name in SCRATCH_DIRS):
            release_disk(c, run_cmd=run_cmd, log=log, prune_build_cache=False)
    # Unused BuildKit cache only; an in-progress build keeps what it uses.
    run_cmd(["docker", "builder", "prune", "-f"], timeout=300)


# Below this, a few images plus their build cache can fill the disk.
MIN_FREE_GB = 15
# Below this an image build is likely to hit ENOSPC, which turns the Docker
# VM read-only until Docker Desktop restarts.
HARD_MIN_FREE_GB = 5


def free_gb(path: Path) -> float:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / 1024**3


def free_disk_warning(path: Path) -> str | None:
    free = free_gb(path)
    if free >= MIN_FREE_GB:
        return None
    return (
        f"Only {free:.1f} GB free on the disk with {path}; a contribution's Docker image "
        f"and build cache need about {MIN_FREE_GB} GB. Free space first (for example "
        "`./run.sh --mode contributor clean`, `docker builder prune -f`)."
    )


CLONE_TIMEOUT_SEC = 300


def ensure_clone(c: Contribution, *, url: str = "", log: Callable[[str], None] = print) -> None:
    """Fetch the base commit again if release_disk removed the clone.

    Only that one commit is fetched, so later upstream history (a possible
    solution) never lands in .git, same as the original single-branch clone.
    """
    if (c.repo_dir / ".git").exists():
        head = subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=c.repo_dir,
                              capture_output=True, text=True, timeout=60)
        if head.returncode == 0:
            return
        # A fetch that failed or was interrupted left a repo with no commit;
        # taken for a clone, every later git and Docker step fails on it.
        shutil.rmtree(c.repo_dir, ignore_errors=True)
    log(f"Fetching {c.repo} at {c.base_commit[:12]} again (the clone was cleaned up)…")
    c.repo_dir.mkdir(parents=True, exist_ok=True)
    url = url or f"https://github.com/{c.repo}.git"
    try:
        for args in (
            ["init", "-q"],
            ["remote", "add", "origin", url],
            ["fetch", "-q", "--depth", "1", "origin", c.base_commit],
            ["checkout", "-q", "FETCH_HEAD"],
        ):
            subprocess.run(["git", *args], cwd=c.repo_dir, check=True, capture_output=True, text=True,
                           timeout=CLONE_TIMEOUT_SEC)
    except (subprocess.SubprocessError, OSError):
        shutil.rmtree(c.repo_dir, ignore_errors=True)
        raise
