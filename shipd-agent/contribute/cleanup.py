# Disk cleanup for finished contributions, and getting the clone back when a
# returned submission needs revising.
#
# After submit, everything Shipd or a revision needs lives in artifacts/,
# notes.json and state.json (a few KB). The clone, the gate and rollout
# downloads, the dev image (often several GB) and its build-cache volumes are
# all re-creatable, so they go.

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable

from contribute.gates import image_tag
from contribute.state import Contribution

# Directories under the contribution root that are safe to delete.
SCRATCH_DIRS = ("repo", "gate-runs", "runs")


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


# Below this, a few images plus their build cache can fill the disk.
MIN_FREE_GB = 15


def free_disk_warning(path: Path) -> str | None:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free_gb = shutil.disk_usage(probe).free / 1024**3
    if free_gb >= MIN_FREE_GB:
        return None
    return (
        f"Only {free_gb:.1f} GB free on the disk with {path}; a contribution's Docker image "
        f"and build cache need about {MIN_FREE_GB} GB. Free space first (for example "
        "`./run.sh --mode contributor clean`, `docker builder prune -f`)."
    )


def ensure_clone(c: Contribution, *, url: str = "", log: Callable[[str], None] = print) -> None:
    """Fetch the base commit again if release_disk removed the clone.

    Only that one commit is fetched, so later upstream history (a possible
    solution) never lands in .git, same as the original single-branch clone.
    """
    if (c.repo_dir / ".git").exists():
        return
    log(f"Fetching {c.repo} at {c.base_commit[:12]} again (the clone was cleaned up after submit)…")
    c.repo_dir.mkdir(parents=True, exist_ok=True)
    url = url or f"https://github.com/{c.repo}.git"
    for args in (
        ["init", "-q"],
        ["remote", "add", "origin", url],
        ["fetch", "-q", "--depth", "1", "origin", c.base_commit],
        ["checkout", "-q", "FETCH_HEAD"],
    ):
        subprocess.run(["git", *args], cwd=c.repo_dir, check=True, capture_output=True, text=True)
