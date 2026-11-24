# Free local gates that mirror Shipd's prechecks and Verify Tests/Solution,
# using the rules in the Olympus guide ("The Submission" / "The Process").
# They run before anything is pushed, so a known-broken submission never
# costs Shipd tokens.

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from review.docker_tests import docker_cli_available, docker_env, parse_dockerfile_workdir
from review.harness_checks import evaluate_test_harness
from review.prompt_checks import count_words, extract_requirements, style_findings
from review.rubric_defaults import MAX_PROMPT_REQUIREMENTS, MAX_PROMPT_WORDS
from review.schemas import Finding
from contribute.scout import ALLOWED_LANGUAGES
from contribute.state import Contribution, raise_if_stopped

# The page's prechecks accept FROM only as the first instruction, only with
# the :latest tag, and an optional stage name (2026-11-22, from its bundle).
BASE_IMAGE_RE = re.compile(
    r"^\s*FROM\s+public\.ecr\.aws/d3j8x8q7/olympus-base-(python|typescript|go|rust|jvm|cpp):latest"
    r"(\s+AS\s+\w+)?\s*$",
    re.I | re.M,
)
# The olympus-base-* images are published for amd64 only, which is also what
# Shipd runs; without this, docker on Apple Silicon finds no arm64 manifest.
PLATFORM = "linux/amd64"
DOCKERFILE_LABEL = "contrib.dockerfile"
DEFAULT_GATE_TIMEOUT = 30 * 60


def _build_slots() -> int:
    try:
        return max(1, int(os.environ.get("SHIPD_DOCKER_BUILDS", "1")))
    except ValueError:
        return 1


# Parallel batch workers building at once fight over the Docker VM's few GB of
# memory (one Rust workspace build can use all of it) and all slow down or get
# OOM-killed, so builds take turns. SHIPD_DOCKER_BUILDS raises the limit.
BUILD_SLOTS = threading.BoundedSemaphore(_build_slots())
def _gate_parallel() -> int:
    try:
        return max(1, int(os.environ.get("SHIPD_GATE_PARALLEL", "2")))
    except ValueError:
        return 2


# Shared by all contributions in this process, including agent commands and builds.
DOCKER_WORK_SLOTS = threading.BoundedSemaphore(_gate_parallel())
# Below this much Docker VM memory two test containers at once get OOM-killed
# (exit 137): a 3.8 GB VM could not hold two TypeScript suites side by side.
SERIAL_GATE_BELOW_GB = 6.0
_docker_memory: list[float | None] = []


def docker_memory_gb() -> float | None:
    """The Docker VM's memory (cached; None when Docker does not say)."""
    if not _docker_memory:
        try:
            out = subprocess.run(
                ["docker", "info", "--format", "{{.MemTotal}}"],
                capture_output=True, text=True, timeout=15, env=docker_env(),
            ).stdout.strip()
            _docker_memory.append(int(out) / 2**30 if out.isdigit() else None)
        except (OSError, subprocess.SubprocessError):
            _docker_memory.append(None)
    return _docker_memory[0]


def gate_parallel() -> int:
    """Containers the Docker gate runs at once: SHIPD_GATE_PARALLEL, else one
    on a small Docker VM, else two."""
    if os.environ.get("SHIPD_GATE_PARALLEL", "").strip():
        return _gate_parallel()
    memory = docker_memory_gb()
    return 1 if memory is not None and memory < SERIAL_GATE_BELOW_GB else _gate_parallel()


def memory_killed(code: int | None) -> bool:
    return code == 137


def docker_seconds(deadline: float | None, limit: int) -> int:
    return limit if deadline is None else min(limit, max(0, math.ceil(deadline - time.monotonic())))


# Colour and cursor codes from test runners: noise in findings, the board and
# every LLM prompt that quotes a log.
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def docker_infrastructure_error(code: int | None, output: str) -> bool:
    # 125: `docker run` itself failed, before the container's command ran.
    return code in {124, 125, 137} or (code == 127 and "[Errno 2]" in output and "'docker'" in output) or any(
        marker in output.lower() for marker in (
            "docker daemon", "docker api at", "error during connect", "no space left on device",
        )
    )


TEST_COMMAND_RE = re.compile(
    r"(?:^RUN\s+|&&\s*|\|\|\s*|[;|]\s*)"
    r"(?:(?:uv\s+run|poetry\s+run|python[\d.]*\s+-m|npx)\s+)?"
    r"(?:pytest|go\s+test|cargo\s+(?:test|nextest)|npm\s+(?:run\s+)?test|yarn\s+test|pnpm\s+test|"
    r"jest|vitest|mocha|mvn\s+(?:\S+\s+)*test|gradle\w*\s+(?:\S+\s+)*test|ctest|\./test\.sh|tox)\b",
    re.I,
)
# Compiling a test tool from source adds many minutes to every uncached build
# under amd64 emulation; the release binaries install in seconds.
SOURCE_TOOL_INSTALL_RE = re.compile(r"\bcargo\s+(?:\+\S+\s+)?install\b.*\bcargo-nextest\b")
# `COPY . .` and `COPY . /app` both send the whole context.
COPY_ALL_RE = re.compile(r"^COPY\s+\.\s+\S+\s*$", re.I)
SLOW_INSTALL_RE = re.compile(r"\b(apt-get|apk\s+add|dnf\s+install|yum\s+install)\b", re.I)
# Flags may sit between `cargo build` and `--workspace` (`cargo build --release --workspace`).
SLOW_COMPILE_RE = re.compile(
    r"\bgo\s+build\b.*\./\.\.\.|\bcargo\s+build\b.*--(?:workspace|all)\b",
    re.I,
)
_NO_LABEL = {"", "<no value>", "null"}
PATCH_IN_BUILD_RE = re.compile(r"(test|solution)\.patch|git\s+apply|\bpatch\s+-p", re.I)
FAIL_FAST_RE = re.compile(
    r"(?<![\w-])(-x|--exitfirst|--bail|-failfast|--fail-fast|--maxfail(?:=|\s+)1)(?![\w-])"
)
QUEST_WORD_RE = re.compile(r"\b(shipd|olympus)\b", re.I)
QUEST_PATH_RE = re.compile(r"(^|/)[^/]*(challenge|quest|olympus)[^/]*(/|$)", re.I)
LOCKFILE_RE = re.compile(
    r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|Pipfile\.lock|uv\.lock|"
    r"Cargo\.lock|go\.sum|composer\.lock)$"
    r"|(^|/)(node_modules|__pycache__)/",
    re.I,
)
# Build output only where the repo ignores it: src/build/index.ts and a
# tracked vendor/ are source.
BUILD_DIR_RE = re.compile(r"(^|/)(vendor|dist|build|target)/", re.I)


def git_ignored(repo_dir: Path, path: str) -> bool:
    """Whether the repo's ignore rules cover ``path`` (True when it can't be asked)."""
    if not (repo_dir / ".git").exists():
        return True
    try:
        result = subprocess.run(["git", "check-ignore", "-q", "--no-index", "--", path], cwd=repo_dir,
                                capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return True
    return result.returncode != 1
DIFF_FILE_RE = re.compile(r"^diff --git a/(\S+) b/(\S+)$", re.M)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_PATCH_BYTES = 6 * 1024 * 1024
TEST_OUTPUT_MODES = ("junit_xml", "exit_code")


@dataclass
class GateResult:
    name: str
    findings: list[Finding] = field(default_factory=list)
    log: str = ""
    skipped: str = ""
    infrastructure_error: bool = False

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity in ("BLOCKER", "MAJOR")]

    @property
    def status(self) -> str:
        if self.skipped:
            return "SKIP"
        return "FAIL" if self.blocking else "PASS"

    def add(self, severity: str, finding: str, evidence: str, fix: str = "") -> None:
        self.findings.append(
            Finding(phase=self.name, severity=severity, finding=finding, evidence=evidence, suggested_fix=fix)
        )


def patch_files(patch_text: str) -> list[str]:
    return [m.group(2) for m in DIFF_FILE_RE.finditer(patch_text)]


def added_lines(patch_text: str) -> str:
    return "\n".join(
        line[1:]
        for line in patch_text.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )


TEST_SH_DIFF = re.compile(r"^diff --git a/test\.sh b/test\.sh\n.*?(?=^diff --git |\Z)", re.M | re.S)
NON_EXECUTABLE_MODE = re.compile(r"^(?:(?:new file|new) mode|index [^\n]+) 100644$", re.M)


def extract_test_sh(patch_text: str) -> str | None:
    """The changed lines of the root test.sh in the test patch, if any."""
    match = TEST_SH_DIFF.search(patch_text)
    return added_lines(match[0]) if match else None


def make_test_sh_executable(patch_text: str) -> str:
    """Repair the mode of an existing generated patch without changing its contents."""
    return TEST_SH_DIFF.sub(
        lambda match: re.sub(r"^new file mode 100644$", "new file mode 100755", match[0], count=1, flags=re.M),
        patch_text, count=1,
    )


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# --- precheck mirrors (static, instant) ---------------------------------------


def task_gate(c: Contribution) -> GateResult:
    gate = GateResult("task.json")
    try:
        task = json.loads(_read(c.artifact("task.json")) or "{}")
    except json.JSONDecodeError as exc:
        gate.add("BLOCKER", "task.json is not valid JSON", str(exc))
        return gate
    if not str(task.get("title", "")).strip():
        gate.add("MAJOR", "Title is empty", "task.json title", "Give the task a short, issue-style title.")
    if task.get("githubRepoUrl", "").rstrip("/").lower() != f"https://github.com/{c.repo}":
        gate.add("BLOCKER", "Repo URL does not match the contribution", str(task.get("githubRepoUrl")))
    commit = str(task.get("githubCommitHash", ""))
    if not SHA_RE.match(commit) or (c.base_commit and commit != c.base_commit):
        gate.add("BLOCKER", "Commit hash is not the pinned base commit", commit or "missing")
    if task.get("testOutputMode") not in TEST_OUTPUT_MODES:
        gate.add("MAJOR", "testOutputMode must be junit_xml or exit_code", str(task.get("testOutputMode")))
    language = task.get("language")
    if language and language not in ALLOWED_LANGUAGES:
        gate.add("MAJOR", f"Language {language} is not allowed", "task.json language")
    return gate


def description_gate(c: Contribution) -> GateResult:
    gate = GateResult("description")
    text = _read(c.artifact("description.md"))
    try:
        title = str(json.loads(_read(c.artifact("task.json")) or "{}").get("title", ""))
    except json.JSONDecodeError:
        title = ""
    words = count_words(text) + count_words(title)
    if words > MAX_PROMPT_WORDS:
        gate.add("BLOCKER", f"Task prompt is over {MAX_PROMPT_WORDS:,} words", f"{words} words incl. title")
    requirements = extract_requirements(text)
    if len(requirements) > MAX_PROMPT_REQUIREMENTS:
        gate.add(
            "MAJOR",
            "Too many distinct asks (description quality fails these)",
            f"~{len(requirements)} independent requirements",
            "Cut the task to one coherent change with a few load-bearing details.",
        )
    if re.search(r"^\s*#{1,6}\s", text, re.M):
        gate.add("MAJOR", "Headings in the task prompt", "a line starts with #",
                 "Write it as maintainer prose: no headings.")
    if re.search(r"^\s*(?:[-*+•]|\d+[.)])\s+\S", text, re.M):
        gate.add("MAJOR", "Bulleted requirement list in the task prompt", "a line starts with a list marker",
                 "Use full sentences instead of a spec-sheet list.")
    if re.search(r"^\s*(```|~~~)", text, re.M):
        gate.add("MAJOR", "Code snippet in the task prompt", "fenced code block",
                 "Describe the behaviour in prose, not code.")
    if re.search(r"https?://", text):
        gate.add("MAJOR", "URL left in the task prompt", "prechecks reject leftover URLs")
    if QUEST_WORD_RE.search(text) or QUEST_WORD_RE.search(title):
        gate.add("BLOCKER", "Quest leak in the task prompt", "mentions Shipd/Olympus")
    # What the review agent flags in a prompt beyond the checks above.
    for finding in style_findings(text, source="description.md"):
        if not any(skip in finding.finding for skip in _REVIEWER_STYLE_COVERED):
            gate.add(finding.severity, f"Reviewers flag this: {finding.finding}", finding.evidence,
                     finding.suggested_fix)
    return gate


# Typography reviewers flag as generated prose, mapped to plain ASCII.
_ASCII_PUNCTUATION = {
    "\u2014": ", ", "\u2013": "-", "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2026": "...", "\u2192": "->", "\u2190": "<-", "\u00a0": " ", "\u2022": "-", "\u00d7": "x",
    "\u2265": ">=", "\u2264": "<=", "\u2260": "!=",
}


def tidy_prose(text: str) -> str:
    """Fix what the review agent flags in a prompt that needs no rewording:
    dashes and curly quotes, hard-wrapped lines, runs of blank lines. Code
    spans and fenced blocks are left alone, so nothing a test pins changes."""
    out: list[str] = []
    in_fence = False
    for block in re.split(r"(\n\s*\n)", text.replace("\r\n", "\n")):
        if not block.strip():
            out.append("\n\n")
            continue
        if block.lstrip().startswith(("```", "~~~")) or in_fence:
            in_fence = block.count("```") % 2 == 1 if not in_fence else block.count("```") % 2 == 0
            out.append(block)
            continue
        pieces = re.split(r"(`[^`\n]*`)", block)
        for i in range(0, len(pieces), 2):
            # A dash between words is a clause break; between digits, a range.
            pieces[i] = re.sub(r"(?<=\d)[\u2013\u2014](?=\d)", "-", pieces[i])
            pieces[i] = re.sub(r"[ \t]*(?:[\u2013\u2014]|(?<=\s)--(?=\s))[ \t]*", ", ", pieces[i])
            for char, plain in _ASCII_PUNCTUATION.items():
                pieces[i] = pieces[i].replace(char, plain)
        joined = "".join(pieces)
        lines = joined.split("\n")
        # One paragraph per line, unless the lines are a list (left as written).
        if len(lines) > 1 and not any(re.match(r"\s*(?:[-*+]|\d+[.)])\s", line) for line in lines):
            joined = " ".join(line.strip() for line in lines)
        out.append(joined)
    return re.sub(r"\n{3,}", "\n\n", "".join(out))


# Review-agent checks (review/prompt_checks.py, review/harness_checks.py) that
# the gates above already make in Olympus terms. The reviewer's Dockerfile
# rules are not applied at all: they ask for pinned ubuntu/python bases and a
# model user, which contradicts Olympus's required olympus-base-*:latest.
_REVIEWER_STYLE_COVERED = ("contains a URL", "bulleted requirement list", "uses headings", "code snippet")
_REVIEWER_HARNESS_COVERED = ("has no base mode", "has no new mode", "is not executable", "fail-fast flag")


def reviewer_gate(c: Contribution) -> GateResult:
    """The review agent's test-harness checks on test.patch and test.sh: what a
    reviewer would send back that Shipd's own checks let through."""
    gate = GateResult("reviewer checks")
    test_patch = _read(c.artifact("test.patch"))
    solution_patch = _read(c.artifact("solution.patch"))
    test_sh = TEST_SH_DIFF.search(test_patch)
    findings = evaluate_test_harness(
        added_lines(test_sh[0]) if test_sh else "",
        executable=bool(test_sh) and not NON_EXECUTABLE_MODE.search(test_sh[0]),
        test_patch=test_patch,
        solution_patch=solution_patch,
    )
    for finding in findings:
        if not any(skip in finding.finding for skip in _REVIEWER_HARNESS_COVERED):
            gate.add(finding.severity, finding.finding, finding.evidence, finding.suggested_fix)
    return gate


def dockerfile_gate(c: Contribution, *, text: str | None = None) -> GateResult:
    gate = GateResult("Dockerfile")
    if text is None:
        text = _read(c.artifact("Dockerfile"))
    instructions = [
        line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")
    ]
    if not instructions or not BASE_IMAGE_RE.fullmatch(instructions[0]):
        gate.add("BLOCKER", "Not built FROM an Olympus base image",
                 instructions[0] if instructions else "empty Dockerfile",
                 "Start with FROM public.ecr.aws/d3j8x8q7/olympus-base-<language>:latest (the :latest tag, "
                 "as the first instruction: the prechecks reject anything else).")
    if parse_dockerfile_workdir(text, default="") != "/app":
        gate.add("BLOCKER", "WORKDIR must be /app", f"WORKDIR {parse_dockerfile_workdir(text, default='(none)')}")
    if not instructions or not re.fullmatch(r'CMD\s*\[\s*"/bin/bash"\s*\]', instructions[-1]):
        gate.add("BLOCKER", 'Must end with CMD ["/bin/bash"]', instructions[-1] if instructions else "")
    copied_all = False
    for line in instructions:
        if line.upper().startswith("RUN") and TEST_COMMAND_RE.search(line):
            gate.add("BLOCKER", "Tests run during the build", line, "Remove test commands from RUN steps.")
        if line.upper().startswith("RUN") and SOURCE_TOOL_INSTALL_RE.search(line):
            gate.add("MINOR", "cargo-nextest is compiled from source (slow build)", line,
                     "curl -LsSf https://get.nexte.st/latest/linux | tar zxf - -C ${CARGO_HOME:-/root/.cargo}/bin")
        if line.upper().startswith("RUN") and SLOW_COMPILE_RE.search(line):
            gate.add(
                "MAJOR",
                "The image compiles the whole repo",
                line,
                "Download dependencies, then compile only the package under test. "
                "A workspace-wide build under amd64 emulation takes far longer than the tests.",
            )
        if copied_all and line.upper().startswith("RUN") and SLOW_INSTALL_RE.search(line):
            gate.add(
                "MAJOR",
                "System packages are installed after COPY . .",
                line,
                "Install packages before COPY . . so a source change does not reinstall them.",
            )
        if PATCH_IN_BUILD_RE.search(line):
            gate.add("BLOCKER", "Build references the patches", line,
                     "The image must build without test.patch or solution.patch; Shipd applies them later.")
        if COPY_ALL_RE.match(line):
            copied_all = True
    # The required base image is itself named olympus-base-*; only the rest of
    # the Dockerfile can leak the quest.
    if QUEST_WORD_RE.search(BASE_IMAGE_RE.sub("", text)):
        gate.add("BLOCKER", "Quest leak in the Dockerfile", "mentions Shipd/Olympus")
    return gate


def patches_gate(c: Contribution) -> GateResult:
    gate = GateResult("patches")
    test_patch = _read(c.artifact("test.patch"))
    solution_patch = _read(c.artifact("solution.patch"))
    size = len(test_patch.encode()) + len(solution_patch.encode())
    if size > MAX_PATCH_BYTES:
        gate.add("BLOCKER", "Patches exceed 6 MB together", f"{size:,} bytes")

    test_files, solution_files = patch_files(test_patch), patch_files(solution_patch)
    if not test_files:
        gate.add("BLOCKER", "test.patch is not a git diff", "no 'diff --git' headers")
    if not solution_files:
        gate.add("BLOCKER", "solution.patch is not a git diff", "no 'diff --git' headers")
    overlap = sorted(set(test_files) & set(solution_files))
    if overlap:
        gate.add("BLOCKER", "Solution edits files the test patch owns", ", ".join(overlap),
                 "Keep tests and test.sh in test.patch only.")

    for name, files, patch in (("test.patch", test_files, test_patch), ("solution.patch", solution_files, solution_patch)):
        leaked = [f for f in files if QUEST_PATH_RE.search(f)]
        if leaked:
            gate.add("BLOCKER", f"Quest leak in {name} paths", ", ".join(leaked),
                     "No files or directories named challenge, quest or olympus.")
        if QUEST_WORD_RE.search(added_lines(patch)):
            gate.add("BLOCKER", f"Quest leak in {name} content", "mentions Shipd/Olympus")
        generated = [
            f for f in files
            if LOCKFILE_RE.search(f) or (BUILD_DIR_RE.search(f) and git_ignored(c.repo_dir, f))
        ]
        if generated:
            gate.add("MAJOR", f"Generated files or lockfiles in {name}", ", ".join(generated),
                     "Keep lockfiles, build output and vendored deps out of the patches.")

    test_sh = TEST_SH_DIFF.search(test_patch)
    if test_sh is None:
        gate.add("BLOCKER", "test.patch does not create test.sh at the repo root", "no diff for test.sh")
        return gate
    if NON_EXECUTABLE_MODE.search(test_sh[0]):
        gate.add("BLOCKER", "test.sh is not executable", "test.patch records mode 100644",
                 "Make test.sh executable and regenerate test.patch.")
    script = added_lines(test_sh[0])
    if "--output_path" not in script:
        gate.add("BLOCKER", "test.sh ignores --output_path", "test.sh")
    if not (re.search(r"\bbase\b", script) and re.search(r"\bnew\b", script)):
        gate.add("BLOCKER", "test.sh lacks base/new modes", "test.sh")
    fail_fast = FAIL_FAST_RE.search(script)
    if fail_fast:
        gate.add("MAJOR", "Fail-fast flag in test.sh", fail_fast.group(1),
                 "Every test result is needed; drop fail-fast flags.")
    if re.search(r"^\s*set\s+-\w*e", script, re.M):
        gate.add("MINOR", "test.sh uses set -e", "set -e",
                 "A failing suite can stop the script before every result is written.")
    if re.search(r"\bchallenge\b", script, re.I):
        gate.add("MAJOR", "test.sh mentions the challenge", "comment or name says 'challenge'",
                 "Write test.sh as it would appear in a normal PR.")
    return gate


def repo_gate(c: Contribution) -> GateResult:
    """The working clone is the pinned commit with nothing later in .git."""
    gate = GateResult("repo")
    if not c.repo_dir.is_dir():
        gate.add("BLOCKER", "Repo clone missing", str(c.repo_dir))
        return gate

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=c.repo_dir, capture_output=True, text=True, timeout=60
        ).stdout.strip()

    head = git("rev-parse", "HEAD")
    if c.base_commit and head != c.base_commit:
        gate.add("MAJOR", "Clone is not at the base commit", f"HEAD {head[:12]} vs base {c.base_commit[:12]}")
    if git("status", "--porcelain", "--untracked-files=no"):
        gate.add("MAJOR", "Clone has uncommitted changes", "git status",
                 "Keep the clone clean; patches live in artifacts/.")
    return gate


STATIC_GATES = (task_gate, description_gate, dockerfile_gate, patches_gate, reviewer_gate, repo_gate)


def run_static_gates(c: Contribution) -> list[GateResult]:
    return [gate(c) for gate in STATIC_GATES]


# --- Verify Tests / Verify Solution / Verify Flakiness mirror (Docker) -------
#
# Shipd builds the image from the clean repo, then applies the patches inside
# the container. Mounting the repo over /app (as the reviewer's Phase 0 runner
# does) would hide anything the Dockerfile installed there, so this runner
# applies the patches in the container instead.

PATCH_MOUNT = "/patches"


def junit_outcomes(path: Path) -> dict[str, str] | None:
    """test id → passed | failed | skipped, or None when the XML is unusable."""
    import xml.etree.ElementTree as ET

    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None
    outcomes: dict[str, str] = {}
    for case in root.iter("testcase"):
        key = f"{case.get('classname', '')}::{case.get('name', '')}"
        if case.find("failure") is not None or case.find("error") is not None:
            outcomes[key] = "failed"
        elif case.find("skipped") is not None:
            outcomes[key] = "skipped"
        else:
            outcomes[key] = "passed"
    return outcomes


# XML 1.0 forbids these control characters, raw or as references like &#x1B;.
# ANSI colour codes in failure messages put them in a report.
_XML_CONTROL_RE = re.compile(
    r"&#(?:x0*(?:[0-8bcef]|1[0-9a-f])|0*(?:[0-8]|1[124-9]|2[0-9]|3[01]));|[\x00-\x08\x0b\x0c\x0e-\x1f]",
    re.I,
)


def junit_problem(path: Path) -> tuple[str, str]:
    """Why ``junit_outcomes`` rejected ``path``, and the fix to suggest."""
    import xml.etree.ElementTree as ET

    write_it = "Write JUnit XML to --output_path in every mode."
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "no file at --output_path", write_it
    if not text.strip():
        return "the file is empty", write_it
    if _XML_CONTROL_RE.search(text):
        return (
            "it contains control characters (ANSI colour codes such as &#x1B;), which XML forbids",
            "Export NO_COLOR=1 FORCE_COLOR=0 in test.sh and pass the runner's no-colour flag, "
            "or strip control characters from the report before exiting.",
        )
    try:
        ET.parse(path)
    except ET.ParseError as exc:
        return f"it is not well-formed XML ({exc})", write_it
    return "unreadable", write_it


def image_tag(c: Contribution) -> str:
    """One image per contribution, shared by the agents' workspace and the gates."""
    slug = re.sub(r"[^a-z0-9-]", "-", c.id.lower())
    if len(slug) > 48:
        digest = hashlib.sha256(c.id.encode()).hexdigest()[:12]
        slug = f"{slug[:35]}-{digest}"
    return f"contrib-dev-{slug}"


def dockerfile_digest(c: Contribution) -> str:
    return hashlib.sha256(c.artifact("Dockerfile").read_bytes()).hexdigest()[:16]


def _head_tree(repo: Path, *, deadline: float) -> tuple[Path | None, str]:
    """A temp checkout of HEAD, or (None, "") when ``repo`` is not a git clone.

    The build context has to be the clean commit. Building the working tree
    bakes the solution patch into `COPY . .`, and the next gate then skips
    the build because the Dockerfile label still matches. `.git` is not in
    the archive, so it cannot bust that cache or land in the image.
    """
    if not repo.is_dir() or not (repo / ".git").exists():
        return None, ""
    dest = Path(tempfile.mkdtemp(prefix="shipd-docker-"))
    success = False
    try:
        with tempfile.TemporaryFile() as errors:
            with subprocess.Popen(
                ["git", "archive", "--format=tar", "HEAD"], cwd=repo, stdout=subprocess.PIPE, stderr=errors,
            ) as archive:
                try:
                    with archive.stdout:
                        extracted = subprocess.run(
                            ["tar", "-x", "-C", str(dest)], stdin=archive.stdout, capture_output=True,
                            timeout=max(0, deadline - time.monotonic()),
                        )
                    archive.wait(timeout=max(0, deadline - time.monotonic()))
                finally:
                    if archive.poll() is None:
                        archive.kill()
            if extracted.returncode != 0 or archive.returncode != 0:
                errors.seek(0)
                detail = errors.read().decode(errors="replace").strip()
                return None, detail or extracted.stderr.decode(errors="replace").strip() or "Could not archive HEAD."
        ignore = dest / ".dockerignore"
        text = ignore.read_text(encoding="utf-8") if ignore.is_file() else ""
        if not re.search(r"(?m)^\s*\.git\s*$", text):
            if text and not text.endswith("\n"):
                text += "\n"
            ignore.write_text(text + ".git\n**/.git\n", encoding="utf-8")
        success = True
        return dest, ""
    finally:
        if not success:
            shutil.rmtree(dest, ignore_errors=True)


def run_build_with_progress(argv, *, cwd: Path, timeout: int, log) -> tuple[int, str]:
    """Report BuildKit's latest output without holding the whole log in memory."""
    with tempfile.TemporaryFile() as output:
        try:
            with subprocess.Popen(
                argv, cwd=cwd, env=docker_env(), stdout=output, stderr=subprocess.STDOUT,
            ) as process:
                deadline = time.monotonic() + timeout
                try:
                    while (remaining := deadline - time.monotonic()) > 0:
                        try:
                            process.wait(timeout=min(30, remaining))
                            break
                        except subprocess.TimeoutExpired:
                            end = os.fstat(output.fileno()).st_size
                            offset = max(0, end - 4096)
                            lines = os.pread(output.fileno(), end - offset, offset).decode(errors="replace").splitlines()
                            detail = next((line.strip() for line in reversed(lines) if line.strip()), "")
                            log(f"Docker build still running. {detail[:240]}".rstrip())
                    if process.returncode is None:
                        process.kill()
                        process.wait()
                        code = 124
                    else:
                        code = process.returncode
                finally:
                    if process.returncode is None:
                        process.kill()
        except FileNotFoundError as exc:
            return 127, str(exc)
        end = os.fstat(output.fileno()).st_size
        offset = max(0, end - 8000)
        tail = os.pread(output.fileno(), end - offset, offset).decode(errors="replace").strip()
        if code == 124:
            tail = f"Docker build timed out after {timeout}s.\n{tail}"
        return code, tail


def docker_build(run_cmd, c: Contribution, tag: str, *, timeout: int, log=None) -> tuple[int, str]:
    argv = [
        "docker", "build", "--platform", PLATFORM,
        "--label", f"{DOCKERFILE_LABEL}={dockerfile_digest(c)}",
        "-t", tag, "-f", str(c.artifact("Dockerfile").resolve()),
    ]
    deadline = time.monotonic() + timeout
    if log is not None:
        log("Waiting for a Docker build slot…")
    with ExitStack() as slots:
        for slot in (BUILD_SLOTS, DOCKER_WORK_SLOTS):
            if not slot.acquire(timeout=max(0, deadline - time.monotonic())):
                return 124, "Timed out waiting for an available Docker build slot."
            slots.callback(slot.release)
        if log is not None:
            log("Preparing the clean Docker build context…")
        if time.monotonic() >= deadline:
            return 124, "Docker build budget expired before preparing the build context."
        try:
            tree, err = _head_tree(c.repo_dir, deadline=deadline)
        except subprocess.TimeoutExpired:
            return 124, "Docker build budget expired while preparing the build context."
        except OSError as exc:
            return 1, f"Could not prepare the Docker build context: {exc}"
        if err:
            return 1, f"docker build exit 1\n{err}"
        context = tree if tree is not None else c.repo_dir
        try:
            remaining = math.ceil(deadline - time.monotonic())
            if remaining <= 0:
                return 124, "Docker build budget expired while preparing the build context."
            if log is not None:
                log(f"Building the Docker image (up to {remaining}s)…")
            code, out = run_cmd(argv + [str(context)], cwd=context, timeout=remaining)
        finally:
            if tree is not None:
                shutil.rmtree(tree, ignore_errors=True)
        return code, out


def inspect_built_image(run_cmd, tag: str, *, timeout: int = 30) -> tuple[bool, str | None]:
    """(image exists, Dockerfile label).

    The label is the first line after ``_default_run_cmd``'s header. A later
    stderr warning must not be read as the digest, or every reuse check misses
    and the image is built again. ``<no value>`` means the image is there and
    simply has no label.
    """
    code, out = run_cmd(
        ["docker", "image", "inspect", "--format", f'{{{{ index .Config.Labels "{DOCKERFILE_LABEL}" }}}}', tag],
        timeout=timeout,
    )
    if code != 0:
        return False, None
    lines = [line.strip() for line in out.strip().splitlines() if line.strip()]
    if lines and "→ exit" in lines[0]:
        lines = lines[1:]
    label = lines[0] if lines else ""
    if label in _NO_LABEL:
        return True, None
    return True, label


def built_dockerfile(run_cmd, tag: str, *, timeout: int = 30) -> str | None:
    """Dockerfile digest the image was built from, or None when it cannot be reused."""
    _exists, label = inspect_built_image(run_cmd, tag, timeout=timeout)
    return label


class PatchedImageRunner:
    """Build the clean image once; run test.sh with patches applied inside it.

    It shares the workspace's image tag: building from the clean repo is then a
    cache hit, and an image the workspace already had is left in place for the
    next fix round instead of being removed and exported again.
    """

    def __init__(
        self, c: Contribution, *, run_cmd=None, build_timeout: int = 3600, run_timeout: int = 1800,
        deadline: float | None = None, log=None,
    ) -> None:
        from review.docker_tests import _default_run_cmd

        self.c = c
        self.run_cmd = run_cmd or _default_run_cmd
        self.run_build = self.run_cmd
        if run_cmd is None and log is not None:
            self.run_build = lambda argv, **kwargs: run_build_with_progress(argv, log=log, **kwargs)
        self.build_timeout = build_timeout
        self.run_timeout = run_timeout
        self.deadline = deadline
        self.log = log
        self.tag = image_tag(c)
        self.had_image = False

    def build(self) -> tuple[int, str]:
        timeout = docker_seconds(self.deadline, 30)
        if not timeout:
            return 124, "The creation budget expired before the Docker image check."
        exists, label = inspect_built_image(self.run_cmd, self.tag, timeout=timeout)
        self.had_image = exists
        # The workspace already built this exact Dockerfile from the clean
        # commit. Building again re-uploads the context and can recompile.
        if label == dockerfile_digest(self.c):
            return 0, "reused the existing image for this Dockerfile"
        code, out = docker_build(
            self.run_build, self.c, self.tag,
            timeout=docker_seconds(self.deadline, self.build_timeout), log=self.log,
        )
        # A successful build is the workspace's image too. Removing it here
        # makes the next fix round compile the repo again.
        if code == 0:
            self.had_image = True
        return code, out

    def run(self, mode: str, *, with_solution: bool, output: Path) -> tuple[int, str]:
        # Each run is a fresh container from the clean image, as on Shipd, so
        # runs are independent and the gate starts them in parallel.
        output.parent.mkdir(parents=True, exist_ok=True)
        apply = 'git apply "$1" 2>/dev/null || patch -p1 --forward < "$1"'
        steps = [f'apply_patch() {{ {apply}; }}', f"apply_patch {PATCH_MOUNT}/test.patch"]
        if with_solution:
            steps.append(f"apply_patch {PATCH_MOUNT}/solution.patch")
        steps.append(f"./test.sh --output_path {shlex.quote(str(output))} {mode}")
        script = "cd /app && " + " && ".join(steps)
        name = f"{self.tag}-gate-{uuid.uuid4().hex[:8]}"
        argv = [
            "docker", "run", "--rm", "--name", name, "--platform", PLATFORM, "--pull", "never", "--network", "none",
            "-v", f"{self.c.artifacts_dir.resolve()}:{PATCH_MOUNT}:ro",
            "-v", f"{output.parent}:{output.parent}",
            self.tag, "/bin/bash", "-c", script,
        ]
        if not DOCKER_WORK_SLOTS.acquire(timeout=docker_seconds(self.deadline, self.run_timeout)):
            return 124, "Timed out waiting for a Docker test slot."
        try:
            timeout = docker_seconds(self.deadline, self.run_timeout)
            if not timeout:
                return 124, "The creation budget expired before this Docker test could start."
            code, out = self.run_cmd(argv, cwd=self.c.repo_dir, timeout=timeout)
            if code == 124:
                # Killing the docker client leaves the container running.
                self.run_cmd(["docker", "rm", "-f", name], timeout=10)
        finally:
            DOCKER_WORK_SLOTS.release()
        return code, out

    def cleanup(self) -> None:
        if not self.had_image:
            self.run_cmd(["docker", "rmi", "-f", self.tag], timeout=120)


def mechanical_gate(
    c: Contribution,
    *,
    runner: PatchedImageRunner | None = None,
    repeats: int = 3,
    work_dir: Path | None = None,
    parallel: int | None = None,
    deadline: float | None = None,
    log=None,
) -> GateResult:
    """Verify Tests + Verify Solution + Verify Flakiness, locally.

    Without the solution base passes and new fails; with it both pass. Each of
    those runs is repeated ``repeats`` times and every test must keep its result.
    The runs are independent containers, with a shared Docker limit
    (SHIPD_GATE_PARALLEL, default 2); running side by side also shakes out
    timing-dependent tests.
    """
    gate = GateResult("tests in Docker")
    if runner is None:
        from review.docker_tests import _default_run_cmd

        timeout = docker_seconds(deadline, 30)
        if not timeout:
            gate.infrastructure_error = True
            gate.add("BLOCKER", "No time remains for local Docker tests", "", "Resume the contribution to retry.")
            return gate
        if not docker_cli_available(run_cmd=lambda argv, **kw: _default_run_cmd(argv, timeout=timeout)):
            gate.skipped = "Docker is not running"
            gate.infrastructure_error = True
            return gate
        runner = PatchedImageRunner(c, deadline=deadline, log=log)
    try:
        junit = json.loads(_read(c.artifact("task.json")) or "{}").get("testOutputMode") == "junit_xml"
    except json.JSONDecodeError:
        junit = True

    work = work_dir or (c.root / "gate-runs")
    expectations = (
        ("base", False, True, "base must pass without the solution"),
        ("new", False, False, "new must fail without the solution"),
        ("base", True, True, "base must pass with the solution"),
        ("new", True, True, "new must pass with the solution"),
    )
    try:
        code, out = runner.build()
        gate.log = out
        if code != 0:
            gate.infrastructure_error = docker_infrastructure_error(code, out)
            gate.add("BLOCKER", "Docker image does not build from the clean repo", out[-2000:],
                     "Install every dependency at build time; the build must not need the patches.")
            return gate
        def xml_path(mode: str, with_solution: bool, attempt: int) -> Path:
            return work / f"{mode}-{'sol' if with_solution else 'nosol'}-{attempt}.xml"

        def run_job(job):
            raise_if_stopped()
            mode, with_solution, attempt = job
            xml = xml_path(*job)
            xml.unlink(missing_ok=True)
            return runner.run(mode, with_solution=with_solution, output=xml)

        def collect(pool, jobs):
            futures = {pool.submit(run_job, job): job for job in jobs}
            finished = {}
            for future in as_completed(futures):
                mode, with_solution, attempt = job = futures[future]
                code, out = future.result()
                out = strip_ansi(out)
                label = f"{mode} {'with' if with_solution else 'without'} solution"
                gate.log += f"\n--- {label} #{attempt + 1}: exit {code}\n{out[-3000:]}"
                if log is not None:
                    log(f"Docker {label}, run {attempt + 1}/{max(1, repeats)} finished (exit {code}).")
                outcomes = junit_outcomes(xml_path(*job)) if junit else {}
                finished[job] = (code, outcomes, out)
            return finished

        workers = parallel or gate_parallel()

        def settle(pool, jobs):
            """Run ``jobs``; a container killed for memory (137) while others
            ran beside it runs again alone before anything is judged. Killed
            again, its tests need less memory: that is for the content to fix,
            and resuming would only repeat it."""
            finished = collect(pool, jobs)
            killed = [job for job, (code, _, _) in finished.items() if memory_killed(code)]
            if killed and workers > 1:
                if log is not None:
                    log(f"{len(killed)} test container(s) ran out of memory side by side; running them one at a time…")
                with ThreadPoolExecutor(max_workers=1) as solo:
                    finished.update(collect(solo, killed))
            for code, _, out in finished.values():
                gate.infrastructure_error |= not memory_killed(code) and docker_infrastructure_error(code, out)
            return finished

        def memory_finding(label: str, out: str) -> None:
            memory = docker_memory_gb()
            fix = (
                "Limit the test runner's workers (e.g. --maxWorkers=2, -n 2, --test-concurrency=2) and run only "
                "the suites base and new need, so the tests fit in a small container."
            )
            if memory:
                fix = f"Docker has {memory:.1f} GB here. {fix}"
            gate.add("BLOCKER", f"test.sh {label} was killed for memory (exit 137) running alone", out[-1200:], fix)

        if log is not None:
            log("Running the four base/new checks in fresh Docker containers…")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            first = settle(pool, [(mode, sol, 0) for mode, sol, _, _ in expectations])
            for mode, sol, should_pass, rule in expectations:
                code, outcomes, out = first[(mode, sol, 0)]
                label = f"{mode} {'with' if sol else 'without'} solution"
                xml = str(xml_path(mode, sol, 0))
                if memory_killed(code):
                    memory_finding(label, out)
                elif code in {124, 125, 126, 127, 143}:
                    gate.add("BLOCKER", f"test.sh {label} did not complete (exit {code})", out[-1500:])
                elif (code == 0) != should_pass:
                    gate.add("BLOCKER", f"test.sh {label} exited {code}", out[-1500:], rule + ".")
                elif junit and outcomes is None:
                    problem, fix = junit_problem(xml_path(mode, sol, 0))
                    gate.add("BLOCKER", f"test.sh {label} wrote no valid JUnit XML", f"{xml}: {problem}", fix)
                elif junit and not outcomes:
                    gate.add("BLOCKER", f"test.sh {label} reported no tests", xml)
                elif outcomes:
                    if should_pass and ("failed" in outcomes.values() or "passed" not in outcomes.values()):
                        gate.add("BLOCKER", f"test.sh {label} exited 0 without a passing test suite", xml)
                    if not should_pass and "failed" not in outcomes.values():
                        gate.add("MAJOR", "new fails without the solution but no test is marked failed",
                                 xml, "Fail on missing behaviour, not a broken harness.")
                    skipped = [key for key, status in outcomes.items() if status == "skipped"]
                    if skipped and mode == "new":
                        gate.add("MAJOR", "New tests are skipped", ", ".join(skipped[:5]))
            # A broken first pass is already actionable. Do not spend another
            # eight container runs repeating it while the contributor waits.
            for attempt in range(1, repeats):
                if gate.blocking:
                    break
                if log is not None:
                    log(f"Running Docker flake check {attempt + 1}/{repeats}…")
                reruns = settle(pool, [(mode, sol, attempt) for mode, sol, _, _ in expectations])
                for mode, sol, _, _ in expectations:
                    code, outcomes, out = reruns[(mode, sol, attempt)]
                    first_code, expected, _ = first[(mode, sol, 0)]
                    label = f"{mode} {'with' if sol else 'without'} solution"
                    if memory_killed(code):
                        memory_finding(label, out)
                    elif code in {124, 125, 126, 127, 143}:
                        gate.add("BLOCKER", f"test.sh {label} did not complete (exit {code})", out[-1500:])
                    elif (code, outcomes) != (first_code, expected):
                        flipped = sorted(
                            k for k in set(expected or {}) | set(outcomes or {})
                            if (expected or {}).get(k) != (outcomes or {}).get(k)
                        )
                        gate.add("BLOCKER", f"Flaky: {label} changed between identical runs",
                                 ", ".join(flipped[:10]) or f"exit {first_code} then {code}",
                                 "Remove timing, randomness, ordering and machine dependence.")
    finally:
        runner.cleanup()
    return gate


def run_local_gates(
    c: Contribution, *, require_docker: bool = True, repeats: int = 3, deadline: float | None = None, log=None,
) -> list[GateResult]:
    """Static prechecks first; the Docker run only once those are clean."""
    results = run_static_gates(c)
    if any(r.blocking for r in results):
        return results
    if deadline is None:
        deadline = time.monotonic() + DEFAULT_GATE_TIMEOUT
    docker = mechanical_gate(c, repeats=repeats, deadline=deadline, log=log)
    if docker.skipped and require_docker:
        docker.add(
            "BLOCKER",
            "Local test run is required before spending tokens",
            docker.skipped,
            "Start Docker, or pass --skip-docker-gate to rely on Shipd's Verify checks.",
        )
        docker.skipped = ""
    results.append(docker)
    return results


def gates_passed(results: list[GateResult]) -> bool:
    return not any(r.blocking for r in results)


def format_gates(results: list[GateResult]) -> str:
    lines = []
    for result in results:
        mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "·"}[result.status]
        lines.append(f"{mark} {result.name}" + (f" (skipped: {result.skipped})" if result.skipped else ""))
        for f in result.findings:
            lines.append(f"    [{f.severity}] {f.finding} — {f.evidence}")
            if f.suggested_fix:
                lines.append(f"        fix: {f.suggested_fix}")
    return "\n".join(lines)
