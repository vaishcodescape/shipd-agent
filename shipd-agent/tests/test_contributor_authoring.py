"""LLM authoring stages, the offline sandbox, feedback routing and the repair loop."""

from __future__ import annotations

import asyncio
import json
import tomllib
from pathlib import Path

import pytest

from contribute import authoring, feedback, gates, models, orchestrate, outputs, sandbox, sandbox_server
from contribute.server import pick_providers
from test_contributor_mcp import DOCKERFILE, REVIEW, initialize_fixture, mock_docker

APPROVE = {**REVIEW, "difficulty": {"score": 3, "evidence": "Crosses parsing and aggregation."}}


@pytest.fixture(autouse=True)
def offline_upstream_search(monkeypatch):
    """Never reach GitHub from the orchestrator under test."""
    monkeypatch.setattr(orchestrate, "search_overlap", lambda repo, term: [])


# --- structured output ------------------------------------------------------


def test_parse_json_takes_the_last_object_after_prose():
    text = 'I changed totals.py. Example: {"x": 1}.\nFinal:\n```json\n{"approach": "Adjust {each} entry."}\n```'
    assert outputs.parse_json(text) == {"approach": "Adjust {each} entry."}
    assert outputs.parse_json('{"a": {"b": 2}}') == {"a": {"b": 2}}
    with pytest.raises(ValueError):
        outputs.parse_json("no json here")


def test_strict_schemas_require_every_property_and_drop_unsupported_keywords():
    for model in outputs.OUTPUTS.values():
        schema = outputs.strict_schema(model)
        text = json.dumps(schema)
        assert '"minLength"' not in text and '"maxLength"' not in text and '"minItems"' not in text

        def check(node):
            if isinstance(node, dict):
                assert "title" not in node or not isinstance(node["title"], str)
                if "properties" in node:
                    assert set(node["required"]) == set(node["properties"])
                    assert node["additionalProperties"] is False
                for value in node.values():
                    check(value)
            elif isinstance(node, list):
                for value in node:
                    check(value)
        check(schema)
    assert "title" in outputs.strict_schema(outputs.PlanOutput)["properties"]
    assert "title" in outputs.strict_schema(outputs.IdeateOutput)["$defs"]["Idea"]["properties"]


def test_assessment_needs_difficulty_and_clear_overlap():
    assert outputs.Assessment.model_validate(APPROVE).receipt("codex")["verdict"] == "approve"
    easy = {**APPROVE, "difficulty": {"score": 1, "evidence": "One function."}}
    assert outputs.Assessment.model_validate(easy).receipt("codex")["verdict"] == "request_changes"
    unsure = outputs.Assessment.model_validate(REVIEW).receipt("codex")
    assert unsure["verdict"] == "approve" and unsure["warnings"]
    with pytest.raises(ValueError):
        outputs.Assessment.model_validate({k: v for k, v in APPROVE.items() if k != "difficulty"})


# --- CLI commands -----------------------------------------------------------


def test_claude_command_enforces_schema_and_attaches_only_the_sandbox(tmp_path):
    spec = {"command": "/py", "args": ["-m", "contribute.sandbox_server"], "env": {"PYTHONPATH": "/pkg"},
            "tools": ["mcp__sandbox__run_tests"]}
    argv, stdin = models.command("claude-code", "claude", None, "task", tmp_path, tmp_path / "m", writable=True,
                                 schema={"type": "object"}, sandbox=spec)
    assert stdin == b"task"
    config = json.loads(argv[argv.index("--mcp-config") + 1])
    assert list(config["mcpServers"]) == ["sandbox"]
    assert argv[argv.index("--allowedTools") + 1] == "mcp__sandbox__run_tests"
    assert json.loads(argv[argv.index("--json-schema") + 1]) == {"type": "object"}
    assert "--strict-mcp-config" in argv and "acceptEdits" in argv
    read_only, _ = models.command("claude-code", "claude", None, "task", tmp_path, tmp_path / "m", writable=False)
    assert read_only[read_only.index("--permission-mode") + 1] == "dontAsk"
    assert "Edit" not in read_only[read_only.index("--tools") + 1]


def test_codex_command_writes_schema_and_valid_toml_overrides(tmp_path):
    spec = {"command": "/py", "args": ["-m", "x", "--stage", "tests"], "env": {"PATH": "/a:/b", "HOME": "/h"},
            "tools": []}
    argv, _ = models.command("codex", "codex", "gpt-x", "task", tmp_path, tmp_path / "m", writable=True,
                             schema={"type": "object"}, sandbox=spec, schema_file=tmp_path / "schema.json")
    assert json.loads((tmp_path / "schema.json").read_text()) == {"type": "object"}
    assert argv[argv.index("--output-schema") + 1] == str(tmp_path / "schema.json")
    overrides = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
    parsed = {}
    for override in overrides:
        parsed.update(tomllib.loads(override.replace("mcp_servers.sandbox.", "", 1)
                                    if override.startswith("mcp_servers") else override))
    assert parsed["args"] == spec["args"] and parsed["env"] == spec["env"] and parsed["command"] == "/py"
    assert parsed["default_tools_approval_mode"] == "approve"


def test_cursor_command_trusts_workspace_without_force(tmp_path):
    argv, stdin = models.command("cursor", "cursor-agent", None, "task", tmp_path, tmp_path / "m", writable=True)
    assert "--trust" in argv and "--force" not in argv and stdin is None


# --- process ----------------------------------------------------------------


def fake_cli(tmp_path, body: str) -> str:
    script = tmp_path / "fake-cli"
    script.write_text("#!/bin/bash\n" + body)
    script.chmod(0o755)
    return str(script)


def test_invoke_reads_structured_output_and_scrubs_credentials(tmp_path, monkeypatch):
    executable = fake_cli(tmp_path, 'cat > /dev/null\nenv > "$(dirname "$0")/env.txt"\n'
                          'echo \'{"is_error": false, "result": "done", "structured_output": {"approach": "x"}}\'\n')
    monkeypatch.setattr(models, "binary", lambda _provider: executable)
    monkeypatch.setenv("GH_TOKEN", "secret-gh")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")
    logs = tmp_path / "logs"
    logs.mkdir()
    result = models.invoke("claude-code", None, "prompt", tmp_path, logs, writable=False, timeout_seconds=30)
    assert result == {"approach": "x"}
    env = (tmp_path / "env.txt").read_text()
    assert "secret-gh" not in env and "model-key" in env and "MCP_TOOL_TIMEOUT=3600000" in env


def test_invoke_kills_the_cli_on_cancel_and_timeout(tmp_path, monkeypatch):
    import threading
    import time

    executable = fake_cli(tmp_path, 'cat > /dev/null\nsleep 30 &\necho $! > "$(dirname "$0")/child.pid"\nwait\n')
    monkeypatch.setattr(models, "binary", lambda _provider: executable)
    logs = tmp_path / "logs"
    logs.mkdir()
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(InterruptedError):
        models.invoke("claude-code", None, "p", tmp_path, logs, writable=False, timeout_seconds=60, cancel=cancel)
    assert time.monotonic() - started < 10
    pid = int((tmp_path / "child.pid").read_text())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        import os
        os.kill(pid, 0)
    with pytest.raises(Exception, match="timed out|TimeoutExpired|30"):
        models.invoke("claude-code", None, "p", tmp_path, logs, writable=False, timeout_seconds=3)


# --- stages -----------------------------------------------------------------


def fake_invoke(monkeypatch, result, *, edit=None):
    calls = []

    def invoke(provider, model, prompt, cwd, logs, *, writable, timeout_seconds, schema, sandbox, log, cancel,
               read_dirs=()):
        calls.append({"provider": provider, "prompt": prompt, "cwd": cwd, "schema": schema, "sandbox": sandbox,
                      "read_dirs": read_dirs})
        if edit:
            edit(cwd)
        return result(calls) if callable(result) else result

    monkeypatch.setattr(models, "invoke", invoke)
    return calls


def test_review_reads_the_bundle_inline_and_gets_read_access(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    mock_docker(monkeypatch)
    authoring.capture(c)
    authoring.verify(c, log=lambda _: None)
    calls = fake_invoke(monkeypatch, APPROVE)
    result = models.run_stage(c, "claude-code", "review", None, brief="Upstream: none found.", timeout_seconds=30,
                              use_sandbox=False)
    prompt = calls[0]["prompt"]
    assert "test.patch (artifact)" in prompt and "assert total([1, 2], 2) == 7" in prompt
    assert "sum(entry + adjustment for entry in entries)" in prompt
    assert "passed=True" in prompt and "Upstream: none found." in prompt
    assert c.artifacts_dir in calls[0]["read_dirs"]
    assert result["digest"] == authoring.status(c)["digest"]
    argv, _ = models.command("claude-code", "claude", None, "p", c.repo_dir, tmp_path / "m", writable=False,
                             read_dirs=(c.artifacts_dir,))
    assert argv[argv.index("--add-dir") + 1] == str(c.artifacts_dir)


def test_ideate_and_plan_write_their_artifacts(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    idea = {
        "title": "Per-entry adjustments", "summary": "Adjust each entry.", "behaviours": ["adjust entries"],
        "subsystems": ["totals"], "difficulty": 3, "difficulty_rationale": "Crosses layers.",
        "test_strategy": "Behaviour tests.", "search_terms": ["adjustment"], "risks": "",
    }
    fake_invoke(monkeypatch, {"ideas": [idea]})
    ideas = models.run_stage(c, "codex", "ideate", None, brief="", timeout_seconds=30)
    assert ideas["ideas"][0]["title"] == "Per-entry adjustments"
    assert json.loads((c.root / models.IDEAS_FILE).read_text())["ideas"][0]["difficulty"] == 3

    calls = fake_invoke(monkeypatch, {"title": "Support entry adjustments", "description": "Totals ignore it."})
    planned = models.run_stage(c, "claude-code", "plan", None, brief="Use the adjustment idea.", timeout_seconds=30)
    assert planned["title"] == "Support entry adjustments"
    assert c.artifact("description.md").read_text() == "Totals ignore it.\n"
    assert json.loads(c.artifact("task.json").read_text())["title"] == "Support entry adjustments"
    prompt = calls[0]["prompt"]
    assert "Use the adjustment idea." in prompt and "too prescriptive" in prompt
    assert "Current description.md (revise it)" in prompt
    assert calls[0]["schema"]["required"] == ["title", "description"]


def test_environment_stage_writes_dockerfile_and_reports_sandbox_build(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(models, "docker_cli_available", lambda: True)

    def build_in_sandbox(cwd):
        candidate = c.root / sandbox.SANDBOX_DIR / "candidate"
        candidate.mkdir(parents=True)
        (candidate / "Dockerfile").write_text(DOCKERFILE)

    calls = fake_invoke(monkeypatch, {"dockerfile": DOCKERFILE, "environment": "pytest via test.sh"},
                        edit=build_in_sandbox)
    result = models.run_stage(c, "codex", "environment", None, brief="", timeout_seconds=30)
    assert result["sandbox"] == "attached" and result["built_in_sandbox"] is True
    assert calls[0]["sandbox"]["args"][-2:] == ["--stage", "environment"]
    assert "mcp__sandbox__build_image" in calls[0]["sandbox"]["tools"]
    assert c.artifact("environment.md").read_text() == "pytest via test.sh\n"


def test_tests_stage_requires_test_sh_and_records_base_exclusions(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    (c.root / "tests" / "test.sh").unlink()
    fake_invoke(monkeypatch, {"summary": "Checks adjustments.", "base_exclusions": ""})
    with pytest.raises(ValueError, match="no root test.sh"):
        models.run_stage(c, "codex", "tests", None, brief="", timeout_seconds=30, use_sandbox=False)

    def write_script(cwd):
        (cwd / "test.sh").write_text("#!/bin/bash\n")

    fake_invoke(monkeypatch, {"summary": "Checks adjustments.", "base_exclusions": "test_slow: needs network"},
                edit=write_script)
    models.run_stage(c, "codex", "tests", None, brief="", timeout_seconds=30, use_sandbox=False)
    assert (c.root / "tests" / "test.sh").stat().st_mode & 0o111
    notes = c.artifact("environment.md").read_text()
    assert notes.startswith("Python and Git") and "test_slow: needs network" in notes
    models.run_stage(c, "codex", "tests", None, brief="", timeout_seconds=30, use_sandbox=False)
    assert c.artifact("environment.md").read_text().count("Base tests excluded") == 1


def test_stage_refuses_and_undoes_edits_outside_its_checkout(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    solution_before = authoring.checkout_diff(c, "solution")
    tests_before = authoring.checkout_diff(c, "tests")

    def touch_solution(cwd):
        (c.root / "solution" / "totals.py").write_text("def total(entries, adjustment=0):\n    return 0\n")
        (c.repo_dir / "stray.txt").write_text("x\n")
        (cwd / "test_more_a1b2c3.py").write_text("def test_x():\n    pass\n")

    fake_invoke(monkeypatch, {"summary": "x", "base_exclusions": ""}, edit=touch_solution)
    with pytest.raises(ValueError, match="outside its checkout.*(repo|solution).*restored"):
        models.run_stage(c, "codex", "tests", None, brief="", timeout_seconds=30, use_sandbox=False)
    assert authoring.checkout_diff(c, "solution") == solution_before
    assert authoring.checkout_diff(c, "tests") == tests_before
    assert not (c.repo_dir / "stray.txt").exists()
    assert (c.root / "tests" / "test.sh").stat().st_mode & 0o111


def test_failed_attempt_leaves_no_half_written_files_for_the_retry(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    (c.root / "tests" / "test.sh").unlink()

    def misplace(cwd):
        (cwd / "test_weights_7c2e41.py").write_text("def test_x():\n    pass\n")
        authoring.git(cwd, "add", "--all")
        authoring.git(cwd, "-c", "user.email=a@b", "-c", "user.name=A", "commit", "-qm", "agent commit")

    fake_invoke(monkeypatch, {"summary": "x", "base_exclusions": ""}, edit=misplace)
    with pytest.raises(ValueError):
        models.run_stage(c, "codex", "tests", None, brief="", timeout_seconds=30, use_sandbox=False)
    tests_checkout = c.root / "tests"
    assert not (tests_checkout / "test_weights_7c2e41.py").exists()
    authoring.require_base(tests_checkout, c.base_commit)


def test_tests_prompt_names_the_repository_root_and_test_sh_path(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    calls = fake_invoke(monkeypatch, {"summary": "x", "base_exclusions": ""})
    models.run_stage(c, "codex", "tests", None, brief="", timeout_seconds=30, use_sandbox=False)
    prompt = calls[0]["prompt"]
    assert f"Write the test script at exactly {c.root / 'tests' / 'test.sh'}" in prompt
    assert "is the root of a full checkout of acme/widgets" in prompt


def test_coding_stages_wait_for_description_and_dockerfile(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    fake_invoke(monkeypatch, {"approach": "x"})
    c.artifact("Dockerfile").unlink()
    with pytest.raises(ValueError, match="environment stage"):
        models.run_stage(c, "codex", "solution", None, brief="", timeout_seconds=30, use_sandbox=False)
    c.artifact("description.md").unlink()
    with pytest.raises(ValueError, match="plan stage"):
        models.run_stage(c, "codex", "tests", None, brief="", timeout_seconds=30, use_sandbox=False)
    with pytest.raises(ValueError, match="brief"):
        models.run_stage(c, "codex", "plan", None, brief="", timeout_seconds=30)


# --- feedback ---------------------------------------------------------------


@pytest.mark.parametrize(("gate", "finding", "stage"), [
    ("description", "Bulleted requirement list in the task prompt", "plan"),
    ("Dockerfile", "WORKDIR must be /app", "environment"),
    ("patches", "Solution edits files the test patch owns", "solution"),
    ("patches", "test.sh lacks base/new modes", "tests"),
    ("patches", "Generated files or lockfiles in solution.patch", "solution"),
    ("patches", "New test files have predictable names", "tests"),
    ("tests in Docker", "Docker image does not build from the clean repo", "environment"),
    ("tests in Docker", "test.sh base without solution exited 1", "tests"),
    ("tests in Docker", "test.sh new without solution exited 0", "tests"),
    ("tests in Docker", "test.sh base with solution exited 1", "solution"),
    ("tests in Docker", "test.sh new with solution exited 1", "solution"),
    ("tests in Docker", "Flaky: new with solution changed between identical runs", "tests"),
    ("tests in Docker", "test.sh new with solution wrote no valid JUnit XML", "tests"),
    ("repo", "Clone has uncommitted changes", None),
])
def test_findings_route_to_the_stage_that_owns_them(gate, finding, stage):
    assert feedback.route(gate, finding) == stage


def test_stage_feedback_carries_only_that_stages_findings(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    (c.root / authoring.VERIFY_RECEIPT).write_text(json.dumps({"digest": "old", "passed": False, "gates": [
        {"name": "tests in Docker", "status": "FAIL", "findings": [
            {"severity": "BLOCKER", "finding": "test.sh new with solution exited 1", "evidence": "AssertionError 7",
             "suggested_fix": "new must pass with the solution."},
            {"severity": "BLOCKER", "finding": "test.sh new without solution exited 0", "evidence": "",
             "suggested_fix": ""},
        ]},
    ]}))
    (c.root / authoring.REVIEW_RECEIPT).write_text(json.dumps({
        **REVIEW, "verdict": "request_changes", "problem": {"score": 2, "evidence": "Names a private helper."},
    }))
    solution = feedback.stage_feedback(c, "solution")
    assert "new with solution exited 1" in solution and "AssertionError 7" in solution
    assert "without solution" not in solution
    assert "private helper" in feedback.stage_feedback(c, "plan")
    assert feedback.stage_feedback(c, "environment") == ""
    fake_invoke(monkeypatch, {"approach": "x"})
    calls = fake_invoke(monkeypatch, {"approach": "x"})
    models.run_stage(c, "codex", "solution", None, brief="", timeout_seconds=30, use_sandbox=False)
    assert "AssertionError 7" in calls[0]["prompt"]
    assert feedback.open_findings(c)["verification"]["tests"]


# --- sandbox ----------------------------------------------------------------


class FakeDocker:
    def __init__(self, *, build_code=0):
        self.calls = []
        self.build_code = build_code
        self.label = None

    def __call__(self, argv, *, cwd=None, timeout):
        self.calls.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, self.label) if self.label else (1, "")
        if argv[:2] == ["docker", "build"]:
            if self.build_code == 0:
                self.label = next(a.split("=", 1)[1] for a in argv if a.startswith(gates.DOCKERFILE_LABEL))
            return self.build_code, "built"
        if argv[:2] == ["docker", "run"]:
            mount = Path(argv[argv.index("-v") + 1].split(":")[0])
            self.mounted = sorted(p.name for p in mount.iterdir())
            (mount / "out" / "result.xml").write_text(
                '<testsuite><testcase classname="t" name="a"/><testcase classname="t" name="b">'
                '<failure/></testcase></testsuite>')
            return 1, "1 failed, 1 passed"
        return 0, ""


def test_sandbox_runs_offline_with_only_the_stage_changes(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    docker = FakeDocker()
    box = sandbox.Sandbox(c, "tests", run_cmd=docker)
    result = box.run_tests("new")
    run = next(argv for argv in docker.calls if argv[:2] == ["docker", "run"])
    assert run[run.index("--network") + 1] == "none" and "--pull" in run
    assert "git apply /sandbox/tests.patch" in run[-1] and "solution" not in run[-1]
    assert docker.mounted == ["command.sh", "out", "tests.patch"]
    assert result["applied"] == ["tests"] and result["junit"]["counts"] == {"passed": 1, "failed": 1}
    assert result["junit"]["failing"] == ["t::b"]
    with pytest.raises(ValueError, match="cannot include the solution"):
        box.run("true", with_solution=True)
    with pytest.raises(ValueError, match="Only the environment stage"):
        box.build_image(DOCKERFILE)
    solution = sandbox.Sandbox(c, "solution", run_cmd=docker).run("pytest", with_tests=True)
    assert solution["applied"] == ["tests", "solution"]


def test_sandbox_output_drops_the_docker_command_header():
    output, truncated = sandbox.tail("docker run --rm -v /Users/me/x:/sandbox img → exit 0\n11")
    assert output == "11" and not truncated
    assert sandbox.tail("plain output")[0] == "plain output"


def test_sandbox_environment_checks_rules_before_building(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    docker = FakeDocker()
    box = sandbox.Sandbox(c, "environment", run_cmd=docker)
    refused = box.build_image("FROM python:3.12\nWORKDIR /app\nCMD [\"/bin/bash\"]\n")
    assert not refused["built"] and refused["problems"]
    assert not any(argv[:2] == ["docker", "build"] for argv in docker.calls)
    built = box.build_image(DOCKERFILE)
    assert built["built"] and sandbox.candidate_matches(c, DOCKERFILE)
    assert box.run("pytest -q")["applied"] == []


def test_review_sandbox_uses_the_captured_patches(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    authoring.capture(c)
    (c.root / "solution" / "extra.py").write_text("x = 1\n")
    docker = FakeDocker()
    sandbox.Sandbox(c, "review", run_cmd=docker).run("true")
    assert docker.mounted == ["command.sh", "out", "solution.patch", "tests.patch"]
    mount_patch = c.artifact("solution.patch").read_bytes()
    assert b"extra.py" not in mount_patch


def test_sandbox_server_exposes_only_the_stage_tools(tmp_path):
    def names(stage):
        server = sandbox_server.create_server(tmp_path, "w", stage)
        return sorted(tool.name for tool in asyncio.run(server.list_tools()))

    assert names("environment") == ["build_image", "run_in_environment"]
    assert names("tests") == ["run_in_environment", "run_tests"]
    tests_tool = next(t for t in asyncio.run(sandbox_server.create_server(tmp_path, "w", "tests").list_tools())
                      if t.name == "run_in_environment")
    assert "with_solution" not in json.dumps(tests_tool.inputSchema)
    for stage, tools in sandbox_server.TOOL_NAMES.items():
        assert names(stage) == sorted(tools)


# --- gates ------------------------------------------------------------------


def test_gates_flag_predictable_test_names_quest_words_and_placeholder_title(tmp_path, monkeypatch):
    patch = (
        "diff --git a/tests/test_nested_configs.py b/tests/test_nested_configs.py\nnew file mode 100644\n"
        "diff --git a/tests/test_totals_f62394.py b/tests/test_totals_f62394.py\nnew file mode 100644\n"
        "diff --git a/pkg/a1b2c3/FeatureTest.java b/pkg/a1b2c3/FeatureTest.java\nnew file mode 100644\n"
        "diff --git a/tests/conftest.py b/tests/conftest.py\nnew file mode 100644\n"
        "diff --git a/tests/test_old.py b/tests/test_old.py\nindex 1..2 100644\n"
    )
    assert gates.predictable_test_files(patch) == ["tests/test_nested_configs.py"]
    assert gates.QUEST_WORD_RE.search("built for DataCurve")
    c = initialize_fixture(tmp_path, monkeypatch)
    authoring.capture(c)
    assert gates.task_gate(c).status == "PASS"
    task = json.loads(c.artifact("task.json").read_text())
    c.artifact("task.json").write_text(json.dumps({**task, "title": authoring.PLACEHOLDER_TITLE}))
    assert "placeholder" in gates.task_gate(c).blocking[0].finding


# --- orchestration ----------------------------------------------------------


def test_pick_providers_never_lends_a_model_to_another_provider():
    chosen = pick_providers("claude-code", "opus", "codex", None, {"tests": "cursor"}, {"solution": "sonnet"})
    assert chosen["plan"] == ("claude-code", "opus")
    assert chosen["solution"] == ("claude-code", "sonnet")
    assert chosen["tests"] == ("cursor", None)
    assert chosen["review"] == ("codex", None)
    assert pick_providers("codex", "m", None, None, None, None)["review"] == ("codex", "m")


def test_author_runs_missing_stages_repairs_and_approves(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    c.artifact("approach.md").unlink()
    monkeypatch.setattr(orchestrate, "RETRY_DELAY_SECONDS", 0)
    verdicts = iter([
        {"passed": False, "gates": [{"name": "tests in Docker", "status": "FAIL", "findings": [
            {"severity": "BLOCKER", "finding": "test.sh new with solution exited 1"}]}]},
        {"passed": True, "gates": []},
    ])

    def verify(c, *, log):
        receipt = {"digest": authoring.status(c)["digest"], **next(verdicts)}
        (c.root / authoring.VERIFY_RECEIPT).write_text(json.dumps(receipt))
        return receipt

    monkeypatch.setattr(authoring, "verify", verify)
    ran = []

    def run_stage(c, provider, stage, model, **kwargs):
        ran.append((stage, provider, model))
        if stage == "solution":
            c.artifact("approach.md").write_text("Adjust entries.\n")
            return {"logs": "l", "sandbox": "attached"}
        assert stage == "review"
        return {"logs": "l", "digest": authoring.status(c)["digest"], "assessment": APPROVE}

    monkeypatch.setattr(models, "run_stage", run_stage)
    providers = pick_providers("claude-code", "opus", "codex", "gpt-x", None, None)
    result = orchestrate.author(c.root.parent, c.id, providers=providers, brief="the idea")
    assert result["status"] == "approved", result
    assert [step for step, _, _ in ran] == ["solution", "solution", "review"]
    assert ran[-1][1:] == ("codex", "gpt-x")
    assert result["submission"]["review"]["verdict"] == "approve"
    history = json.loads((c.root / orchestrate.HISTORY_FILE).read_text())["steps"]
    assert history[-1]["status"] == "approved"
    assert (c.root / orchestrate.BRIEF_FILE).read_text() == "the idea\n"


def test_reviewer_gets_upstream_search_for_the_chosen_idea(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    (c.root / models.IDEAS_FILE).write_text(json.dumps({"ideas": [
        {"title": "Per-entry adjustments", "search_terms": ["entry adjustment", "offset totals"]},
        {"title": "Other idea", "search_terms": ["unrelated"]},
    ]}))
    seen = []

    def search(repo, term):
        seen.append((repo, term))
        if term == "offset totals":
            raise RuntimeError("HTTP 403 rate limit")
        return [{"number": 12, "state": "closed", "title": "Adjust entries", "url": "https://github.com/x/12"}]

    text = orchestrate.upstream_evidence(c, "Build the Per-entry adjustments idea.", search=search)
    assert [term for _, term in seen] == ["entry adjustment", "offset totals", "Entry adjustments"]
    assert "#12 [closed] Adjust entries" in text and "search failed (HTTP 403" in text
    assert "Discussions and forks were not searched" in text


def test_author_stops_for_a_too_easy_idea_and_for_infrastructure(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    mock_docker(monkeypatch)
    easy = {**APPROVE, "difficulty": {"score": 1, "evidence": "One function."}}
    monkeypatch.setattr(models, "run_stage", lambda c, provider, stage, model, **kw: {
        "logs": "l", "digest": authoring.status(c)["digest"], "assessment": easy})
    providers = pick_providers("codex", None, None, None, None, None)
    result = orchestrate.author(c.root.parent, c.id, providers=providers)
    assert result["status"] == "rethink" and "One function" in result["detail"]

    def broken(c, *, log):
        receipt = {"digest": "d", "passed": False, "gates": [
            {"name": "tests in Docker", "status": "FAIL", "infrastructure_error": True,
             "findings": [{"severity": "BLOCKER", "finding": "Local Docker test run is incomplete"}]}]}
        (c.root / authoring.VERIFY_RECEIPT).write_text(json.dumps(receipt))
        return receipt

    monkeypatch.setattr(authoring, "verify", broken)
    assert orchestrate.author(c.root.parent, c.id, providers=providers)["status"] == "blocked"


def test_author_gives_up_at_the_round_limit(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)

    def failing(c, *, log):
        receipt = {"digest": "d", "passed": False, "gates": [{"name": "description", "status": "FAIL", "findings": [
            {"severity": "MAJOR", "finding": "Headings in the task prompt"}]}]}
        (c.root / authoring.VERIFY_RECEIPT).write_text(json.dumps(receipt))
        return receipt

    monkeypatch.setattr(authoring, "verify", failing)
    ran = []
    monkeypatch.setattr(models, "run_stage", lambda c, provider, stage, model, **kw: ran.append(stage) or {"logs": "l"})
    result = orchestrate.author(c.root.parent, c.id, providers=pick_providers("codex", None, None, None, None, None),
                                max_rounds=2)
    assert result["status"] == "needs_changes" and ran == ["plan", "plan"]
