"""Run an authoring agent's commands in the submission's offline Docker image.

Each command runs in a fresh linux/amd64 container built from the clean
pinned commit, with networking disabled and the stage's own checkout changes
applied by ``git apply`` inside the container. That is how Shipd grades the
submission, so what an agent sees here is what the grader will see.

The stage decides which changes are visible. The tests author never sees
the solution, and the solution author sees the hidden tests only on request.
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from contribute import authoring
from contribute.gates import (
    PLATFORM,
    PatchedImageRunner,
    dockerfile_gate,
    junit_outcomes,
    junit_problem,
    strip_ansi,
)
from contribute.state import Contribution, directory, read_file, write_file

SANDBOX_DIR = ".sandbox"
MAX_OUTPUT_CHARS = 12_000
MAX_COMMAND_CHARS = 20_000


@dataclass(frozen=True)
class Visibility:
    """Which checkout changes a stage may apply, and the default when asked."""

    tests: tuple[bool, ...]
    solution: tuple[bool, ...]
    default_tests: bool
    default_solution: bool
    build: bool = False


STAGES: dict[str, Visibility] = {
    "environment": Visibility((False,), (False,), False, False, build=True),
    "tests": Visibility((True,), (False,), True, False),
    "solution": Visibility((False, True), (True,), False, True),
    "review": Visibility((False, True), (False, True), True, True),
}


def tail(text: str, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    text = strip_ansi(text)
    # _default_run_cmd starts its output with "<argv> → exit N", which only
    # costs the agent context and shows host paths.
    first, _, rest = text.partition("\n")
    if first.startswith("docker ") and " → exit " in first:
        text = rest
    return (text, False) if len(text) <= limit else ("…" + text[-limit:], True)


class Sandbox:
    def __init__(self, c: Contribution, stage: str, *, run_cmd=None,
                 log: Callable[[str], None] | None = None) -> None:
        if stage not in STAGES:
            raise ValueError(f"Stage {stage} has no sandbox.")
        self.c = c
        self.stage = stage
        self.rules = STAGES[stage]
        self.run_cmd = run_cmd
        self.log = log
        self.home = c.root / SANDBOX_DIR
        self.home.mkdir(exist_ok=True)
        directory(self.home)

    # --- image -----------------------------------------------------------

    def _dockerfile_dir(self) -> Path:
        """The environment stage builds its candidate; the others build the artifact."""
        if self.rules.build:
            candidate = self.home / "candidate"
            if (candidate / "Dockerfile").is_file():
                return candidate
        if not self.c.artifact("Dockerfile").is_file():
            raise ValueError("Write the Dockerfile with the environment stage first.")
        return self.c.artifacts_dir

    def _runner(self, content: Path) -> PatchedImageRunner:
        return PatchedImageRunner(replace(self.c, content=content), run_cmd=self.run_cmd, log=self.log)

    def build_image(self, dockerfile: str) -> dict:
        """Check and build a candidate Dockerfile; later runs in this stage use it."""
        if not self.rules.build:
            raise ValueError("Only the environment stage builds a new image.")
        candidate = self.home / "candidate"
        candidate.mkdir(exist_ok=True)
        directory(candidate)
        text = dockerfile.strip() + "\n"
        write_file(candidate / "Dockerfile", text.encode())
        problems = [
            {"severity": f.severity, "finding": f.finding, "evidence": f.evidence, "fix": f.suggested_fix}
            for f in dockerfile_gate(self.c, text=text).findings
        ]
        if any(p["severity"] in ("BLOCKER", "MAJOR") for p in problems):
            return {"built": False, "problems": problems,
                    "detail": "Fix these Dockerfile rules first; Shipd's prechecks reject them."}
        started = time.monotonic()
        code, out = self._runner(candidate).build()
        output, truncated = tail(out)
        return {
            "built": code == 0, "exit_code": code, "seconds": round(time.monotonic() - started),
            "problems": problems, "output": output, "truncated": truncated,
        }

    # --- runs ------------------------------------------------------------

    def _patches(self, with_tests: bool | None, with_solution: bool | None) -> list[tuple[str, bytes]]:
        tests = self.rules.default_tests if with_tests is None else with_tests
        solution = self.rules.default_solution if with_solution is None else with_solution
        if tests not in self.rules.tests:
            raise ValueError(f"The {self.stage} stage cannot {'include' if tests else 'leave out'} the tests.")
        if solution not in self.rules.solution:
            raise ValueError(f"The {self.stage} stage cannot {'include' if solution else 'leave out'} the solution.")
        chosen = []
        for name, wanted in (("tests", tests), ("solution", solution)):
            if not wanted:
                continue
            if self.stage == "review":
                # The reviewer grades one captured digest, not the live checkouts.
                artifact = self.c.artifact("test.patch" if name == "tests" else "solution.patch")
                patch = read_file(artifact) if artifact.is_file() else b""
            else:
                patch = authoring.checkout_diff(self.c, name)
            if patch:
                chosen.append((name, patch))
        return chosen

    def run(self, command: str, *, with_tests: bool | None = None, with_solution: bool | None = None,
            timeout_seconds: int = 600, junit: bool = False) -> dict:
        command = command.strip()
        if not command or len(command) > MAX_COMMAND_CHARS:
            raise ValueError(f"Use a command of 1 to {MAX_COMMAND_CHARS:,} characters.")
        patches = self._patches(with_tests, with_solution)
        runner = self._runner(self._dockerfile_dir())
        code, out = runner.build()
        if code != 0:
            output, truncated = tail(out)
            return {"exit_code": code, "stage": "build", "output": output, "truncated": truncated,
                    "detail": "The image does not build. Fix the Dockerfile with the environment stage."}
        # On a Linux host the container writes its JUnit output as root.
        with tempfile.TemporaryDirectory(prefix="run-", dir=self.home, ignore_cleanup_errors=True) as temporary:
            mount = Path(temporary)
            (mount / "out").mkdir()
            names = []
            for name, patch in patches:
                write_file(mount / f"{name}.patch", patch)
                names.append(name)
            write_file(mount / "command.sh", (command + "\n").encode())
            apply = "".join(f'git apply /sandbox/{name}.patch || {{ echo "{name} changes do not apply"; exit 126; }}; '
                            for name in names)
            script = f"cd /app && {apply}exec bash /sandbox/command.sh"
            container = f"{runner.tag}-sbx-{uuid.uuid4().hex[:8]}"
            argv = [
                "docker", "run", "--rm", "--name", container, "--platform", PLATFORM, "--pull", "never",
                "--network", "none", "--security-opt", "no-new-privileges",
                "-e", "NO_COLOR=1", "-e", "FORCE_COLOR=0",
                "-v", f"{mount}:/sandbox", "--entrypoint", "/bin/bash", runner.tag, "-c", script,
            ]
            started = time.monotonic()
            code, out = runner.run_cmd(argv, cwd=self.c.repo_dir, timeout=timeout_seconds)
            if code == 124:
                # Killing the docker client leaves the container running.
                runner.run_cmd(["docker", "rm", "-f", container], timeout=15)
            output, truncated = tail(out)
            result = {
                "exit_code": code, "seconds": round(time.monotonic() - started), "applied": names,
                "output": output, "truncated": truncated,
            }
            if junit:
                result["junit"] = summarize_junit(mount / "out" / "result.xml")
        return result

    def run_tests(self, mode: str, *, with_solution: bool | None = None, timeout_seconds: int = 1200) -> dict:
        if mode not in ("base", "new"):
            raise ValueError("Mode is base or new.")
        command = f"./test.sh --output_path /sandbox/out/result.xml {mode}"
        return {"mode": mode, **self.run(command, with_tests=True, with_solution=with_solution,
                                         timeout_seconds=timeout_seconds, junit=True)}


def summarize_junit(path: Path) -> dict:
    outcomes = junit_outcomes(path)
    if outcomes is None:
        problem, fix = junit_problem(path)
        return {"valid": False, "problem": problem, "fix": fix}
    counts: dict[str, int] = {}
    for status in outcomes.values():
        counts[status] = counts.get(status, 0) + 1
    failing = sorted(name for name, status in outcomes.items() if status in ("failed", "error"))
    return {"valid": True, "counts": counts, "failing": failing[:40], "more_failing": max(0, len(failing) - 40)}


def candidate_matches(c: Contribution, dockerfile: str) -> bool:
    """Whether the environment stage built exactly this Dockerfile."""
    candidate = c.root / SANDBOX_DIR / "candidate" / "Dockerfile"
    try:
        built = read_file(candidate)
    except FileNotFoundError:
        return False
    return hashlib.sha256(built).digest() == hashlib.sha256((dockerfile.strip() + "\n").encode()).digest()


def clear_candidate(c: Contribution) -> None:
    shutil.rmtree(c.root / SANDBOX_DIR / "candidate", ignore_errors=True)
