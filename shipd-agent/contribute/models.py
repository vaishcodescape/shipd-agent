"""Run a focused authoring stage with the user's installed coding-agent CLI.

Each stage starts a fresh CLI session with a narrow tool set. The prompt
carries the Shipd rules for that stage (contribute.guidance), the repair
findings from the last verification and review (contribute.feedback), and,
when Docker is available, a stage-scoped sandbox MCP server so the agent can
build the image and run test.sh offline, as Shipd will.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable
from uuid import uuid4

from contribute import feedback, guidance, outputs
from contribute.authoring import PLACEHOLDER_TITLE, VERIFY_RECEIPT, WORKTREES, checkout_diff, git, require_base
from contribute.gates import docker_cli_available
from contribute.sandbox import candidate_matches, clear_candidate
from contribute.sandbox_server import TOOL_NAMES
from contribute.state import (
    Contribution,
    content_files,
    digest,
    directory,
    read_file,
    read_json,
    workspace_lock,
    write_file,
    write_json,
)

BINARIES = {"codex": ("codex",), "claude-code": ("claude",), "cursor": ("cursor-agent", "agent")}
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/,=+@\[\]-]{0,159}")
STAGES = ("ideate", "plan", "environment", "tests", "solution", "review")
WRITABLE = {"tests": "tests", "solution": "solution"}
SANDBOXED = frozenset(TOOL_NAMES)
IDEAS_FILE = "ideas.json"
PACKAGE_ROOT = Path(__file__).resolve().parents[1]
HEARTBEAT_SECONDS = 60

PURPOSE = {
    "ideate": "Propose candidate tasks for this repository. Do not edit files.",
    "plan": "Write the task description (description.md) and title. Do not edit files.",
    "environment": "Write the Dockerfile and environment.md that let the grader build and test this commit offline.",
    "tests": "Write the hidden tests and the root test.sh in the working directory.",
    "solution": "Write the reference implementation in the working directory.",
    "review": "Review the submission bundle as Shipd's checks and reviewers will. Do not edit files.",
}
RESULT = {
    "ideate": "Return JSON with ideas: {count} candidates, best first.",
    "plan": "Return JSON with title and description (the complete description.md text).",
    "environment": (
        "Build your Dockerfile with build_image until it builds, run the touched area's existing tests with "
        "run_in_environment, then return JSON with dockerfile (exactly the text you last built) and environment "
        "(the complete environment.md)."
    ),
    "tests": "Return JSON with summary (what each new test checks) and base_exclusions (empty if none).",
    "solution": "Return JSON with approach (the complete approach.md).",
    "review": (
        "Return JSON with problem, tests, solution and difficulty bands (integer score 1 to 3 plus evidence), "
        "upstream_overlap (clear, possible or confirmed) and upstream_evidence naming what was checked."
    ),
}


def binary(provider: str) -> str | None:
    return next((path for name in BINARIES[provider] if (path := shutil.which(name))), None)


# --- sandbox wiring --------------------------------------------------------


def sandbox_spec(c: Contribution, stage: str) -> dict:
    """How to start the stage's sandbox MCP server from a coding-agent CLI."""
    env = {"PYTHONPATH": str(PACKAGE_ROOT), "PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")}
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
                 "SHIPD_GATE_PARALLEL", "SHIPD_DOCKER_BUILDS", "TMPDIR"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return {
        "command": sys.executable,
        "args": ["-m", "contribute.sandbox_server", "--workspace-root", str(c.root.parent),
                 "--workspace-id", c.id, "--stage", stage],
        "env": env,
        "tools": [f"mcp__sandbox__{name}" for name in TOOL_NAMES[stage]],
    }


def _toml(value) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {_toml(v)}" for k, v in value.items()) + "}"
    return json.dumps(value)


def command(provider: str, executable: str, model: str | None, prompt: str, cwd: Path, result: Path,
            *, writable: bool, schema: dict | None = None, sandbox: dict | None = None,
            schema_file: Path | None = None, read_dirs: tuple[Path, ...] = ()) -> tuple[list[str], bytes | None]:
    if model and not MODEL_RE.fullmatch(model):
        raise ValueError("Use a valid model ID for the selected provider.")
    selection = ["--model", model] if model else []
    if provider == "codex":
        extra = []
        if schema is not None and schema_file is not None:
            write_file(schema_file, json.dumps(schema).encode())
            extra += ["--output-schema", str(schema_file)]
        if sandbox:
            base = "mcp_servers.sandbox"
            extra += [
                "-c", f"{base}.command={_toml(sandbox['command'])}",
                "-c", f"{base}.args={_toml(sandbox['args'])}",
                "-c", f"{base}.env={_toml(sandbox['env'])}",
                "-c", f"{base}.startup_timeout_sec=60",
                "-c", f"{base}.tool_timeout_sec=3600",
                # With --ask-for-approval never, codex rejects every MCP call
                # that is not pre-approved ("requires approval, but approval
                # policy is never"). Only this sandbox server is attached.
                "-c", f'{base}.default_tools_approval_mode="approve"',
            ]
        return [
            executable, "--ask-for-approval", "never", "exec", "--ignore-user-config", "--ignore-rules",
            "--sandbox", "workspace-write" if writable else "read-only",
            "-c", 'web_search="disabled"', "--skip-git-repo-check", "--ephemeral", "--json",
            "--output-last-message", str(result), *extra, *selection, "-",
        ], prompt.encode()
    if provider == "claude-code":
        tools = "Read,Glob,Grep,Edit,Write" if writable else "Read,Glob,Grep"
        servers = {}
        allowed = []
        if sandbox:
            servers["sandbox"] = {"type": "stdio", "command": sandbox["command"], "args": sandbox["args"],
                                  "env": sandbox["env"]}
            allowed = ["--allowedTools", ",".join(sandbox["tools"])]
        extra = ["--json-schema", json.dumps(schema)] if schema is not None else []
        # Claude's file tools stay inside the working directory unless a folder
        # is added; the session's tool list keeps an added folder read-only.
        for folder in read_dirs:
            extra += ["--add-dir", str(folder)]
        return [
            executable, "--print", "--output-format", "json", "--setting-sources", "",
            "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": servers}),
            "--tools", tools, *allowed, "--no-session-persistence",
            "--permission-mode", "acceptEdits" if writable else "dontAsk", *extra, *selection,
        ], prompt.encode()
    # Cursor has no schema or per-session MCP flag here: the prompt asks for
    # JSON, parse_json tolerates prose around it, and the stage runs without
    # the sandbox.
    mode = [] if writable else ["--mode", "ask"]
    return [
        executable, "--print", "--output-format", "json", "--sandbox", "enabled", "--trust",
        "--workspace", str(cwd), *mode, *selection, prompt,
    ], None


# --- process ---------------------------------------------------------------


def child_env(provider: str) -> dict[str, str]:
    """The provider's normal sign-in and model credentials, nothing else.

    Shipd/browser, GitHub and unrelated API credentials never reach a coding session.
    """
    allowed = {
        "HOME", "USER", "LOGNAME", "PATH", "SHELL", "LANG", "LC_ALL", "TERM",
        "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR", "XDG_CONFIG_HOME",
        *{
            "codex": ("CODEX_HOME", "OPENAI_API_KEY", "CODEX_API_KEY"),
            "claude-code": ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
            "cursor": ("CURSOR_API_KEY", "CURSOR_AUTH_TOKEN"),
        }[provider],
    }
    env = {name: value for name, value in os.environ.items() if name in allowed}
    if provider == "claude-code":
        # Docker builds and test runs outlast the default MCP tool timeout.
        env["MCP_TOOL_TIMEOUT"] = str(3_600_000)
        env["MCP_TIMEOUT"] = str(60_000)
    return env


def invoke(provider: str, model: str | None, prompt: str, cwd: Path, logs: Path, *,
           writable: bool, timeout_seconds: int, schema: dict | None = None, sandbox: dict | None = None,
           log: Callable[[str], None] | None = None, cancel: threading.Event | None = None,
           read_dirs: tuple[Path, ...] = ()) -> dict:
    """Run one CLI session and return its validated JSON result."""
    executable = binary(provider)
    if executable is None:
        raise ValueError(f"Install and sign in to the {provider} CLI before using this provider.")
    final_message = logs / "message.txt"
    argv, input_data = command(provider, executable, model, prompt, cwd, final_message, writable=writable,
                               schema=schema, sandbox=sandbox, schema_file=logs / "schema.json",
                               read_dirs=read_dirs)
    stdout = logs / "stdout.log"
    stderr = logs / "stderr.log"
    write_file(logs / "prompt.txt", prompt.encode())
    deadline = time.monotonic() + timeout_seconds
    started = time.monotonic()
    with stdout.open("wb") as out, stderr.open("wb") as err:
        child = subprocess.Popen(
            argv, cwd=cwd, env=child_env(provider), stdin=subprocess.PIPE, stdout=out, stderr=err,
            start_new_session=True,
        )
        try:
            if input_data is not None:
                child.stdin.write(input_data)
            child.stdin.close()
            beat = started
            while True:
                try:
                    child.wait(timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    now = time.monotonic()
                    if cancel is not None and cancel.is_set():
                        raise InterruptedError(f"{provider} was cancelled.")
                    if now >= deadline:
                        raise subprocess.TimeoutExpired(argv, timeout_seconds)
                    if log is not None and now - beat >= HEARTBEAT_SECONDS:
                        beat = now
                        log(f"{provider} still working ({round((now - started) / 60)} min).")
        except BaseException:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            raise
    if child.returncode:
        detail = read_file(stderr, limit=1_000_000).decode(errors="replace").strip()[-600:]
        raise ValueError(f"{provider} exited {child.returncode}: {detail or 'no error output'}. "
                         f"Check {stderr} and the CLI sign-in.")
    if provider == "codex":
        try:
            message = read_file(final_message, limit=256_000).decode()
        except FileNotFoundError:
            message = ""
        if not message.strip():
            raise ValueError(f"codex returned an empty response. See {logs}.")
        return outputs.parse_json(message)
    payload = outputs.parse_json(read_file(stdout, limit=4_000_000).decode())
    if payload.get("is_error"):
        raise ValueError(f"{provider} reported an error: {str(payload.get('result'))[:600]}. See {stdout}.")
    structured = payload.get("structured_output")
    if isinstance(structured, dict):
        return structured
    message = payload.get("result")
    if not isinstance(message, str) or not message.strip():
        raise ValueError(f"{provider} did not return a final response. See {stdout}.")
    return outputs.parse_json(message)


# --- prompt ----------------------------------------------------------------


def _artifact_text(c: Contribution, name: str, limit: int = 32_000, *, cut: bool = False) -> str:
    """An artifact's text; with ``cut``, a longer file is truncated instead of refused."""
    try:
        data = read_file(c.artifact(name), limit=limit if not cut else 6 * 1024 * 1024)
    except FileNotFoundError:
        return ""
    text = data.decode(errors="replace").strip()
    if cut and len(text) > limit:
        text = text[:limit] + f"\n[… cut at {limit:,} of {len(text):,} characters]"
    return text


# What a reviewer reads inline. Read access to the folders is not given to
# every provider, so the bundle travels in the prompt.
REVIEW_FILES = (
    ("task.json", 4_000), ("description.md", 12_000), ("Dockerfile", 8_000), ("environment.md", 8_000),
    ("approach.md", 8_000), ("test.patch", 60_000), ("solution.patch", 60_000),
)


def verification_summary(c: Contribution) -> str:
    try:
        receipt = read_json(c.root / VERIFY_RECEIPT)
    except (FileNotFoundError, ValueError):
        return "No local verification has run."
    lines = [f"passed={receipt.get('passed')} for digest {receipt.get('digest')}"]
    for gate in receipt.get("gates", []):
        lines.append(f"- {gate.get('name')}: {gate.get('status')}")
        for finding in gate.get("findings", [])[:6]:
            lines.append(f"  {finding.get('severity')}: {finding.get('finding')}")
    if receipt.get("evidence_dir"):
        lines.append(f"Docker log and JUnit files: {receipt['evidence_dir']}")
    return "\n".join(lines)


def _section(title: str, body: str) -> str:
    return f"{title}:\n{body.strip()}\n" if body.strip() else ""


def build_prompt(c: Contribution, stage: str, *, brief: str, task: dict, cwd: Path, writable: bool,
                 sandboxed: bool, schema_enforced: bool, include_feedback: bool, count: int) -> str:
    lines = [
        f"You are authoring one stage of a coding task for {c.repo} at commit {c.base_commit}.",
        f"Task title: {task.get('title') or PLACEHOLDER_TITLE}. Primary language: {task.get('language') or 'unknown'}.",
        f"Stage: {stage}. {PURPOSE[stage]}",
        # The checkout folders are named tests/ and solution/, which agents
        # mistake for the repository's own tests/ folder.
        f"The working directory {cwd} is the root of a full checkout of {c.repo}, the same tree as /app in the "
        f"sandbox. {'Edit files under it only.' if writable else 'It is read-only.'}",
        *([f"Write the test script at exactly {cwd / 'test.sh'} (the repository root)."] if stage == "tests" else []),
        "",
        "Rules:",
        *(f"- {step}" for step in guidance.steps(stage)),
        "",
    ]
    if sandboxed:
        tools = ", ".join(TOOL_NAMES[stage])
        lines += [
            f"Sandbox tools ({tools}) run commands offline in fresh linux/amd64 containers of the graded image. "
            "Use them to check your work before you finish; each call starts clean, so pass the full command.",
            "",
        ]
    elif stage in SANDBOXED:
        lines += ["No sandbox is available in this session: reason carefully, the local verification runs next.", ""]
    result = RESULT[stage].format(count=count)
    if not schema_enforced:
        result += " Your final message must be only that JSON object, matching this schema: " + outputs.describe(stage)
    lines += ["Result: " + result, ""]

    context = []
    description = _artifact_text(c, "description.md")
    if stage in ("ideate", "plan"):
        context.append(_section("Author brief", brief))
        if stage == "plan" and description:
            context.append(_section("Current description.md (revise it)", description))
    else:
        context.append(_section("Problem description (description.md)", description))
        if stage in ("tests", "solution"):
            context.append(_section("Environment notes (environment.md)", _artifact_text(c, "environment.md")))
        if stage == "environment":
            context.append(_section("Current Dockerfile (revise it)", _artifact_text(c, "Dockerfile")))
            context.append(_section("Current environment.md", _artifact_text(c, "environment.md")))
        if stage == "review":
            context.append(
                f"Artifacts: {c.artifacts_dir}. Clean checkout: {c.repo_dir}. Local verification evidence: "
                f"{c.root / 'verification'}. The bundle under review follows; a file cut at its limit is "
                "complete in the artifacts folder.\n"
            )
            for name, limit in REVIEW_FILES:
                context.append(_section(f"{name} (artifact)", _artifact_text(c, name, limit=limit, cut=True)))
            context.append(_section("Local verification result", verification_summary(c)))
        context.append(_section("Author notes", brief))
    if include_feedback and stage not in ("ideate", "review"):
        context.append(feedback.stage_feedback(c, stage))
    lines += [part for part in context if part]
    return "\n".join(lines)


# --- stage -----------------------------------------------------------------


def _snapshot(c: Contribution) -> dict[str, bytes]:
    """Every checkout's changes, to catch and undo an agent editing outside its own."""
    shots = {name: checkout_diff(c, name) for name in WORKTREES if (c.root / name).is_dir()}
    shots["repo"] = git(c.repo_dir, "status", "--porcelain", "--untracked-files=all")
    return shots


def _restore(c: Contribution, name: str, patch: bytes) -> None:
    """Put a checkout back to the base commit plus ``patch`` (the clean repo: no patch)."""
    folder = c.repo_dir if name == "repo" else c.root / name
    git(folder, "reset", "--quiet", "--hard", c.base_commit)
    git(folder, "clean", "-fdq")
    if name != "repo" and patch:
        patch_file = c.root / f".restore-{name}.patch"
        write_file(patch_file, patch)
        try:
            git(folder, "apply", "--whitespace=nowarn", str(patch_file))
        finally:
            patch_file.unlink(missing_ok=True)
    if name == "tests" and (folder / "test.sh").is_file():
        (folder / "test.sh").chmod(0o755)


def _rollback(c: Contribution, before: dict[str, bytes], names) -> list[str]:
    restored = []
    for name in names:
        try:
            _restore(c, name, b"" if name == "repo" else before[name])
            restored.append(name)
        except (OSError, ValueError):
            pass
    return restored


def run_stage(c: Contribution, provider: str, stage: str, model: str | None, *, brief: str,
              timeout_seconds: int, include_feedback: bool = True, use_sandbox: bool = True, count: int = 4,
              log: Callable[[str], None] | None = None, cancel: threading.Event | None = None) -> dict:
    if stage not in STAGES:
        raise ValueError(f"Unknown stage {stage}.")
    with workspace_lock(c):
        directory(c.artifacts_dir)
        task = read_json(c.artifact("task.json"))
        writable = stage in WRITABLE
        cwd = c.root / WRITABLE[stage] if writable else c.repo_dir
        require_base(cwd, c.base_commit)
        if stage == "plan" and not brief.strip() and not _artifact_text(c, "description.md"):
            raise ValueError("Give the chosen idea's behaviour and any public upstream evidence in brief.")
        if stage in ("environment", "tests", "solution") and not _artifact_text(c, "description.md"):
            raise ValueError(f"Write description.md with the plan stage before the {stage} stage.")
        if stage in ("tests", "solution") and not c.artifact("Dockerfile").is_file():
            raise ValueError(f"Write the Dockerfile with the environment stage before the {stage} stage.")
        original_digest = ""
        if stage == "review":
            files, missing = content_files(c)
            if missing:
                raise ValueError("Complete the artifact bundle before reviewing it: " + ", ".join(missing))
            original_digest = digest(files)

        sandbox = None
        sandbox_note = "not used"
        if use_sandbox and stage in SANDBOXED and provider != "cursor":
            if docker_cli_available():
                sandbox = sandbox_spec(c, stage)
                sandbox_note = "attached"
            else:
                sandbox_note = "unavailable: Docker is not running"
        elif use_sandbox and stage in SANDBOXED:
            sandbox_note = "unavailable for cursor"
        if stage == "environment":
            clear_candidate(c)
        schema = outputs.strict_schema(outputs.OUTPUTS[stage])
        enforced = provider in ("codex", "claude-code")
        prompt = build_prompt(c, stage, brief=brief, task=task, cwd=cwd, writable=writable,
                              sandboxed=sandbox is not None, schema_enforced=enforced,
                              include_feedback=include_feedback, count=count)
        runs = c.root / "authoring-logs"
        runs.mkdir(exist_ok=True)
        logs = directory(runs) / f"{stage}-{provider}-{uuid4().hex[:12]}"
        logs.mkdir(mode=0o700)
        before = _snapshot(c)
        try:
            return _finish(c, stage, provider, model, prompt, cwd, logs, task, before, original_digest,
                           writable=writable, timeout_seconds=timeout_seconds, schema=schema if enforced else None,
                           sandbox=sandbox, sandbox_note=sandbox_note, log=log, cancel=cancel)
        except BaseException:
            # A failed attempt must not leave half-written files for the retry to
            # inherit, or edits in a checkout the stage does not own.
            try:
                after = _snapshot(c)
                changed = [name for name in before if before[name] != after.get(name)]
            except (OSError, ValueError):  # e.g. the agent committed: restore everything
                changed = list(before)
            _rollback(c, before, changed)
            raise


def _finish(c: Contribution, stage: str, provider: str, model: str | None, prompt: str, cwd: Path, logs: Path,
            task: dict, before: dict[str, bytes], original_digest: str, *, writable: bool, timeout_seconds: int,
            schema: dict | None, sandbox: dict | None, sandbox_note: str,
            log: Callable[[str], None] | None, cancel: threading.Event | None) -> dict:
    """Run the session and apply its result. Raises on anything to roll back."""
    read_dirs = ()
    if stage == "review":
        read_dirs = tuple(path for path in (c.artifacts_dir, c.root / "verification") if path.is_dir())
    try:
        raw = invoke(provider, model, prompt, cwd, logs, writable=writable, timeout_seconds=timeout_seconds,
                     schema=schema, sandbox=sandbox, log=log, cancel=cancel, read_dirs=read_dirs)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{provider} timed out after {timeout_seconds}s. Inspect {logs} and retry.") from exc
    write_json(logs / "result.json", raw)
    require_base(cwd, c.base_commit)
    after = _snapshot(c)
    own = WRITABLE.get(stage)
    strays = [name for name in before if before[name] != after.get(name) and name != own]
    if strays:
        raise ValueError(f"The {stage} agent changed files outside its checkout ({', '.join(strays)}); they "
                         f"were restored. Inspect {logs} and retry.")
    try:
        parsed = outputs.OUTPUTS[stage].model_validate(raw)
    except ValueError as exc:
        raise ValueError(f"{provider} returned an invalid {stage} result: {exc}. See {logs}.") from exc

    result = {"provider": provider, "model": model, "stage": stage, "logs": str(logs), "sandbox": sandbox_note}
    if stage == "ideate":
        ideas = [idea.model_dump() for idea in parsed.ideas]
        write_json(c.root / IDEAS_FILE, {"base_commit": c.base_commit, "ideas": ideas})
        result["ideas"] = ideas
    elif stage == "plan":
        write_file(c.artifact("description.md"), (parsed.description + "\n").encode())
        write_json(c.artifact("task.json"), {**task, "title": parsed.title})
        result["title"] = parsed.title
    elif stage == "environment":
        write_file(c.artifact("Dockerfile"), (parsed.dockerfile + "\n").encode())
        write_file(c.artifact("environment.md"), (parsed.environment + "\n").encode())
        result["built_in_sandbox"] = candidate_matches(c, parsed.dockerfile)
    elif stage == "tests":
        script = cwd / "test.sh"
        if not script.is_file() or script.is_symlink():
            raise ValueError(f"The tests agent left no root test.sh. See {logs}.")
        read_file(script, limit=128_000)
        script.chmod(0o755)
        if parsed.base_exclusions:
            notes = _artifact_text(c, "environment.md")
            marker = "Base tests excluded by test.sh:"
            notes = notes.split(marker)[0].rstrip()
            write_file(c.artifact("environment.md"),
                       f"{notes}\n\n{marker} {parsed.base_exclusions}\n".lstrip().encode())
        result["summary"] = parsed.summary
    elif stage == "solution":
        if not checkout_diff(c, "solution"):
            raise ValueError(f"The solution agent changed nothing. See {logs}.")
        write_file(c.artifact("approach.md"), (parsed.approach + "\n").encode())
    else:
        result.update(digest=original_digest, assessment=parsed.model_dump())
    return result
