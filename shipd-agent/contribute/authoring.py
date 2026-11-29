"""Build, verify and export a local Shipd draft without contacting Shipd."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from dataclasses import asdict, replace
from pathlib import Path
from typing import Callable
from uuid import uuid4

from contribute.gates import docker_cli_available, run_local_gates
from contribute.scout import check_repo_eligibility, normalize_repo
from contribute.state import (
    ID_RE,
    SHA_RE,
    Contribution,
    content_files,
    digest,
    directory,
    read_json,
    workspace_lock,
    write_file,
    write_json,
)

TOOLS = ("git", "gh", "docker", "shipd")
VERIFY_RECEIPT = ".mcp-verification.json"
REVIEW_RECEIPT = ".mcp-review.json"
WORKTREES = ("tests", "solution")
PLACEHOLDER_TITLE = "Untitled task"


def git(folder: Path, *args: str, index: Path | None = None, timeout: int = 60) -> bytes:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=folder, env=env, capture_output=True, timeout=timeout,
    )
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()[-2000:]
        raise ValueError(f"git {args[0]} failed. {detail}")
    return result.stdout


def load(root: Path, workspace_id: str) -> Contribution:
    if not ID_RE.fullmatch(workspace_id):
        raise ValueError("Invalid workspace ID.")
    workspace = directory(root / workspace_id)
    state = read_json(workspace / "state.json")
    commit = state.get("base_commit", "")
    if not isinstance(commit, str) or not SHA_RE.fullmatch(commit):
        raise ValueError("The workspace has no pinned 40-character Git commit.")
    return Contribution(workspace_id, normalize_repo(state["repo"]), commit, workspace)


def require_base(folder: Path, commit: str) -> None:
    directory(folder)
    top = Path(os.fsdecode(git(folder, "rev-parse", "--show-toplevel")).strip()).resolve()
    if top != folder.resolve():
        raise ValueError(f"{folder.name} must be its own Git checkout.")
    if git(folder, "rev-parse", "HEAD").decode().strip() != commit:
        raise ValueError(f"{folder.name} must stay at {commit}. Keep changes uncommitted.")


def initialize(root: Path, repo: str, title: str, category: str, base_commit: str | None) -> dict:
    repo = normalize_repo(repo)
    # Without a title the workspace can ideate first; the plan stage sets one.
    title = title.strip() or PLACEHOLDER_TITLE
    eligibility = check_repo_eligibility(repo)
    if not eligibility.eligible:
        raise ValueError(eligibility.format())
    commit = base_commit or eligibility.base_commit
    if not commit or not SHA_RE.fullmatch(commit):
        raise ValueError("Provide a full lowercase 40-character base commit.")
    key = hashlib.sha256(f"{repo}\n{commit}\n{title}".encode()).hexdigest()[:16]
    workspace_id = f"{repo.replace('/', '-')[:100].replace('.', '-')}-{key}"
    final = root / workspace_id
    if final.exists():
        return status(load(root, workspace_id))

    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".new-", dir=root) as temporary:
        staging = Path(temporary) / workspace_id
        staging.mkdir()
        c = Contribution(workspace_id, repo, commit, staging)
        c.repo_dir.mkdir()
        git(c.repo_dir, "init", "--quiet")
        url = f"https://github.com/{repo}"
        git(c.repo_dir, "fetch", "--no-tags", "--depth=1", url, commit, timeout=300)
        git(c.repo_dir, "checkout", "--quiet", "--detach", commit)
        for name in WORKTREES:
            git(staging, "clone", "--quiet", "--local", "--no-checkout", "--", "repo", name, timeout=300)
            checkout = staging / name
            git(checkout, "remote", "remove", "origin")
            git(checkout, "checkout", "--quiet", "--detach", commit)
        c.artifacts_dir.mkdir()
        write_json(c.artifact("task.json"), {
            "title": title,
            "githubRepoUrl": url,
            "githubCommitHash": commit,
            "language": eligibility.language,
            "category": category,
            "testOutputMode": "junit_xml",
        })
        write_json(c.root / "state.json", {
            "id": workspace_id, "repo": repo, "base_commit": commit,
            "eligibility": asdict(eligibility),
        })
        try:
            staging.rename(final)
        except OSError:
            if not final.exists():
                raise
    return status(load(root, workspace_id))


def read_receipt(c: Contribution, filename: str, current_digest: str) -> dict | None:
    try:
        saved = read_json(c.root / filename)
    except FileNotFoundError:
        return None
    return saved if saved.get("digest") == current_digest else None


def status(c: Contribution) -> dict:
    files, missing = content_files(c)
    current = digest(files)
    paths = {
        "base": str(c.repo_dir),
        "artifacts": str(c.artifacts_dir),
        **{name: str(c.root / name) for name in WORKTREES if (c.root / name).is_dir()},
    }
    return {
        "workspace_id": c.id,
        "repo": c.repo,
        "base_commit": c.base_commit,
        "paths": paths,
        "missing_artifacts": missing,
        "digest": current,
        "verification": read_receipt(c, VERIFY_RECEIPT, current),
        "review": read_receipt(c, REVIEW_RECEIPT, current),
        "shipd_readiness": "unverified",
    }


def list_workspaces(root: Path) -> list[dict]:
    workspaces = []
    if root.is_dir():
        for path in sorted(root.iterdir()):
            if ID_RE.fullmatch(path.name) and not path.is_symlink() and (path / "state.json").is_file():
                try:
                    c = load(root, path.name)
                    workspaces.append({"workspace_id": c.id, "repo": c.repo, "base_commit": c.base_commit})
                except (OSError, KeyError, TypeError, ValueError) as exc:
                    workspaces.append({"workspace_id": path.name, "error": str(exc)})
    return workspaces


def checkout_diff(c: Contribution, name: str) -> bytes:
    """The checkout's uncommitted changes against the pinned base, as a Git patch.

    A private index keeps the checkout's own index untouched. The root test.sh
    is made executable first, so the patch records the mode the grader runs.
    """
    if name not in WORKTREES:
        raise ValueError(f"Unknown checkout {name}.")
    checkout = c.root / name
    require_base(checkout, c.base_commit)
    script = checkout / "test.sh"
    if name == "tests" and script.is_file() and not script.is_symlink():
        script.chmod(0o755)
    with tempfile.TemporaryDirectory(prefix=".git-index-", dir=c.root) as temporary:
        index = Path(temporary) / name
        git(checkout, "read-tree", c.base_commit, index=index)
        git(checkout, "add", "--all", index=index)
        return git(
            checkout, "diff", "--cached", "--binary", "--no-renames", "--no-ext-diff",
            "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", c.base_commit, index=index,
        )


def capture(c: Contribution) -> dict:
    directory(c.artifacts_dir)
    with workspace_lock(c):
        contributions = {}
        for name in WORKTREES:
            patch = checkout_diff(c, name)
            if not patch:
                raise ValueError(f"The {name} checkout has no changes.")
            contributions["test.patch" if name == "tests" else "solution.patch"] = patch
        names = patch_paths(c, contributions)
        for name, patch in contributions.items():
            write_file(c.artifact(name), patch)
    return {"workspace_id": c.id, "patch_paths": names}


def patch_paths(c: Contribution, patches: dict[str, bytes]) -> dict[str, list[str]]:
    """Check actual Git paths and apply each patch against the pinned tree."""
    require_base(c.repo_dir, c.base_commit)
    paths = {}
    with tempfile.TemporaryDirectory(prefix="shipd-apply-") as temporary:
        folder = Path(temporary)
        index = folder / "index"
        for name, patch in patches.items():
            file = folder / name
            file.write_bytes(patch)
            git(c.repo_dir, "read-tree", c.base_commit, index=index)
            git(c.repo_dir, "apply", "--cached", "--whitespace=nowarn", "--", str(file), index=index)
            output = git(
                c.repo_dir, "diff", "--cached", "--name-only", "--no-renames", "-z", c.base_commit, index=index,
            )
            paths[name] = os.fsdecode(output).rstrip("\0").split("\0") if output else []
            if not paths[name]:
                raise ValueError(f"{name} makes no changes.")
        overlap = set(paths["test.patch"]) & set(paths["solution.patch"])
        if overlap:
            raise ValueError("Both patches touch: " + ", ".join(sorted(overlap)))
    return paths


def verify(c: Contribution, *, log: Callable[[str], None]) -> dict:
    with workspace_lock(c):
        files, missing = content_files(c)
        if missing:
            raise ValueError("Complete the required artifacts: " + ", ".join(missing))
        # Clear a previous receipt before an explicit retry. An interruption cannot
        # leave earlier evidence marked as the outcome of this attempt.
        receipt_path = c.root / VERIFY_RECEIPT
        receipt_path.unlink(missing_ok=True)
        current = digest(files)
        receipt = {"digest": current, "passed": False, "gates": []}
        try:
            receipt["patch_paths"] = patch_paths(c, {
                name: files[name] for name in ("test.patch", "solution.patch")
            })
        except ValueError as exc:
            receipt["gates"].append({"name": "git apply", "status": "FAIL", "detail": str(exc)})
            write_json(receipt_path, receipt)
            return receipt

        evidence_dir = (c.root / "verification")
        evidence_dir.mkdir(exist_ok=True)
        directory(evidence_dir)
        attempt = evidence_dir / uuid4().hex
        attempt.mkdir()
        with tempfile.TemporaryDirectory(prefix=".verify-", dir=c.root) as temporary:
            snapshot = replace(c, content=Path(temporary))
            for name, data in files.items():
                write_file(snapshot.artifact(name), data)
            results = run_local_gates(
                snapshot, work_dir=attempt, changes=receipt["patch_paths"], log=log,
            )
            receipt["passed"] = all(result.status == "PASS" for result in results)
            for result in results:
                receipt["gates"].append({
                    "name": result.name, "status": result.status,
                    "infrastructure_error": result.infrastructure_error,
                    "findings": [finding.model_dump() for finding in result.findings],
                })
                if result.log:
                    write_file(attempt / "docker.log", result.log.encode())
        receipt["evidence_dir"] = str(attempt)
        write_json(receipt_path, receipt)
        return receipt


def record_review(c: Contribution, expected_digest: str, assessment: dict) -> dict:
    with workspace_lock(c):
        files, missing = content_files(c)
        current = digest(files)
        if missing or current != expected_digest:
            raise ValueError("The artifacts changed or are incomplete. Review the current digest.")
        receipt = {"digest": current, **assessment}
        write_json(c.root / REVIEW_RECEIPT, receipt)
        return receipt


def export(c: Contribution) -> dict:
    with workspace_lock(c):
        files, missing = content_files(c)
        if missing:
            raise ValueError("Complete the required artifacts: " + ", ".join(missing))
        current = digest(files)
        verification = read_receipt(c, VERIFY_RECEIPT, current)
        if not verification or not verification.get("passed"):
            raise ValueError("Run local verification on the current artifacts before exporting.")
        review = read_receipt(c, REVIEW_RECEIPT, current)
        if not review or review["verdict"] != "approve":
            raise ValueError("Record an approving rubric review for the current artifacts before exporting.")
        exports = c.root / "exports"
        exports.mkdir(exist_ok=True)
        directory(exports)
        destination = exports / current
        if not destination.exists():
            with tempfile.TemporaryDirectory(prefix=".export-", dir=exports) as temporary:
                staging = Path(temporary) / "bundle"
                staging.mkdir()
                for name, data in files.items():
                    write_file(staging / name, data)
                staging.rename(destination)
        exported, missing = content_files(replace(c, content=destination))
        if missing or digest(exported) != current:
            raise ValueError("The existing export was edited. Move it aside and export again.")
    return {
        "workspace_id": c.id, "digest": current, "content_dir": str(destination),
        "argv": ["shipd", "problems", "create", "--quest", "olympus", "--dir", str(destination)],
        "shipd_readiness": "unverified",
    }


def doctor() -> dict:
    return {
        "executables": {name: shutil.which(name) for name in TOOLS},
        "docker_available": docker_cli_available(),
        "mcp_clients": ["Codex", "Claude Code", "Cursor"],
    }
