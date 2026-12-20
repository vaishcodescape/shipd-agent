from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from playwright.async_api import Error as PlaywrightError, async_playwright

from contribute import authoring, models, platform
from contribute.browser_checks import BrowserChecks, draft_url, find_control, on_draft
from contribute.scout import RepoEligibility
from contribute.state import Contribution, read_json

DRAFT_ID = "a" * 32
DESCRIPTION = "Allow totals to include a per-entry adjustment while preserving existing totals.\n"
DOCKERFILE = 'FROM public.ecr.aws/d3j8x8q7/olympus-base-python:latest\nWORKDIR /app\nCOPY . .\nCMD ["/bin/bash"]\n'
REVIEW = {
    "problem": {"score": 3, "evidence": "description.md:1 specifies the adjustment and compatibility."},
    "tests": {"score": 3, "evidence": "test_totals.py exercises adjustment and the default."},
    "solution": {"score": 3, "evidence": "totals.py applies the adjustment at the public API boundary."},
    "upstream_overlap": "clear",
    "upstream_evidence": "Synthetic fixture with no upstream implementations.",
}


def initialize_fixture(tmp_path: Path, monkeypatch) -> Contribution:
    origin = tmp_path / "fixture"
    origin.mkdir()
    authoring.git(origin, "init", "--quiet")
    (origin / "totals.py").write_text("def total(entries, adjustment=0):\n    return sum(entries)\n")
    authoring.git(origin, "add", "totals.py")
    authoring.git(origin, "-c", "user.email=t@example.org", "-c", "user.name=Fixture", "commit", "-qm", "Base")
    commit = authoring.git(origin, "rev-parse", "HEAD").decode().strip()
    git = authoring.git

    def local_fetch(folder, *args, **kwargs):
        if args[0] == "fetch":
            args = (*args[:3], str(origin), *args[4:])
        return git(folder, *args, **kwargs)

    monkeypatch.setattr(authoring, "git", local_fetch)
    monkeypatch.setattr(authoring, "check_repo_eligibility", lambda *_: RepoEligibility(
        "acme/widgets", eligible=True, language="Python", base_commit=commit,
    ))
    root = tmp_path / "workspaces"
    result = authoring.initialize(root, "acme/widgets", "Entry adjustments", "Feature Request", None)
    c = authoring.load(root, result["workspace_id"])
    (c.root / "tests" / "test.sh").write_text(
        '#!/bin/bash\nset -uo pipefail\nif [[ "$1" != --output_path ]]; then exit 2; fi\n'
        'output="$2"\ncase "$3" in\n'
        '  base) python -c \'from totals import total; assert total([1, 2]) == 3\';;\n'
        "  new) python -c 'from totals import total; assert total([1, 2], 2) == 7';;\n"
        '  *) exit 2;;\nesac\ncode=$?\ncase "$code" in\n'
        '  0) status="" ;;\n  *) status="<failure/>" ;;\nesac\n'
        'printf \'<testsuite><testcase classname="totals" name="%s">%s</testcase></testsuite>\' '
        '"$3" "$status" > "$output"\nexit "$code"\n'
    )
    (c.root / "tests" / "test.sh").chmod(0o755)
    (c.root / "solution" / "totals.py").write_text(
        "def total(entries, adjustment=0):\n    return sum(entry + adjustment for entry in entries)\n"
    )
    c.artifact("description.md").write_text(DESCRIPTION)
    c.artifact("Dockerfile").write_text(DOCKERFILE)
    c.artifact("approach.md").write_text("Adjust each entry during aggregation.\n")
    c.artifact("environment.md").write_text("Python and Git are available in the base image.\n")
    return c


def mock_docker(monkeypatch) -> None:
    from contribute import gates
    monkeypatch.setattr(gates, "mechanical_gate", lambda *_a, **_kw: gates.GateResult("tests in Docker"))


def test_real_git_capture_repeat_and_invalidate_after_edit(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    assert authoring.initialize(c.root.parent, c.repo, "Entry adjustments", "Feature Request", None)["workspace_id"] == c.id
    original_index = authoring.git(c.root / "tests", "diff", "--cached")
    assert authoring.capture(c)["patch_paths"] == {"test.patch": ["test.sh"], "solution.patch": ["totals.py"]}
    assert authoring.git(c.root / "tests", "diff", "--cached") == original_index
    assert b"new file mode 100755" in c.artifact("test.patch").read_bytes()
    mock_docker(monkeypatch)
    verified = authoring.verify(c, log=lambda _: None)
    assert verified["passed"], verified
    with pytest.raises(ValueError, match="approving rubric review"):
        authoring.export(c)
    authoring.record_review(c, verified["digest"], {"verdict": "approve", **REVIEW})
    exported = authoring.export(c)
    assert set(p.name for p in Path(exported["content_dir"]).iterdir()) == {
        "task.json", "Dockerfile", "description.md", "test.patch", "solution.patch", "approach.md", "environment.md",
    }
    c.artifact("approach.md").write_text("Revised content.\n")
    assert authoring.status(c)["verification"] is None
    assert authoring.status(c)["review"] is None
    with pytest.raises(ValueError, match="current artifacts"):
        authoring.export(c)


def test_patch_scope_and_untrusted_artifact_paths(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    (c.root / "tests" / "totals.py").write_text("def total(entries): return 1\n")
    with pytest.raises(ValueError, match="Both patches touch"):
        authoring.capture(c)
    c.artifact("description.md").unlink()
    c.artifact("description.md").symlink_to(c.root / "state.json")
    with pytest.raises(OSError):
        authoring.status(c)
    with pytest.raises(ValueError, match="Invalid workspace ID"):
        authoring.load(c.root.parent, "../other")


@pytest.mark.parametrize("provider", ["codex", "claude-code", "cursor"])
def test_provider_call_uses_narrow_stage_and_encodes_context(tmp_path, monkeypatch, provider):
    c = initialize_fixture(tmp_path, monkeypatch)
    seen = {}

    def invoke(provider, model, prompt, cwd, logs, *, writable, timeout_seconds):
        seen.update(provider=provider, model=model, cwd=cwd, writable=writable, prompt=prompt)
        return json.dumps({"dockerfile": DOCKERFILE, "approach": "Apply an adjustment.", "environment": "Python."})

    monkeypatch.setattr(models, "invoke", invoke)
    result = models.run_stage(c, provider, "solution", "some-model", ("Use real code.",), brief="", timeout_seconds=30)
    assert result["provider"] == provider
    assert seen["writable"] and seen["cwd"] == c.root / "solution"
    assert DESCRIPTION.strip() in seen["prompt"]
    assert c.artifact("approach.md").read_text() == "Apply an adjustment.\n"
    command, stdin = models.command(provider, provider, "some-model", "task", tmp_path, tmp_path / "out",
                                    writable=False)
    assert "--model" in command
    assert (command[-1] == "task" and stdin is None) if provider == "cursor" else stdin == b"task"
    assert "--force" not in command and "--dangerously-skip-permissions" not in command


def test_draft_publish_is_bound_to_digest_and_handles_lost_response(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    bundle = {"digest": "current", "content_dir": str(c.artifacts_dir)}
    monkeypatch.setattr(authoring, "export", lambda _: bundle)
    monkeypatch.setattr(platform.shutil, "which", lambda _: "/bin/shipd")
    calls = []

    def run(argv, **_):
        calls.append(argv)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(argv, 90)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"problemId": DRAFT_ID, "versionId": "v1"}), "")

    monkeypatch.setattr(platform.subprocess, "run", run)
    with pytest.raises(ValueError, match="digest"):
        platform.publish(c, "older", None)
    with pytest.raises(ValueError, match="timed out"):
        platform.publish(c, "current", None)
    with pytest.raises(ValueError, match="may have reached"):
        platform.publish(c, "current", None)
    saved = platform.publish(c, "current", DRAFT_ID)
    assert saved["draft_id"] == DRAFT_ID
    assert calls[1][1:4] == ["problems", "push", DRAFT_ID]
    assert platform.publish(c, "current", None) == saved
    assert len(calls) == 2


def test_stdio_mcp_discovers_tools_and_executes_authoring_workflow(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    repo_package = str(Path(__file__).resolve().parents[1])

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "contribute.server", "--workspace-root", str(c.root.parent), "--enable-browser-checks"],
            env={"PYTHONPATH": repo_package},
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                response = await session.initialize()
                assert response.serverInfo.name == "shipd-contributor"
                tools = await session.list_tools()
                names = {tool.name for tool in tools.tools}
                assert {"run_authoring_stage", "verify_submission", "run_shipd_browser_check",
                        "publish_shipd_draft"} <= names
                result = await session.call_tool("capture_submission_patches", {"workspace_id": c.id})
                assert not result.isError, result.content
                assert result.structuredContent["patch_paths"]["test.patch"] == ["test.sh"]
                review = await session.call_tool("submission_status", {"workspace_id": c.id})
                assert not review.isError
                result = await session.call_tool("record_submission_review", {
                    "workspace_id": c.id, "reviewer": "cursor", "assessment": REVIEW,
                    "digest": review.structuredContent["digest"],
                })
                assert result.structuredContent["verdict"] == "approve"
                refused = await session.call_tool("run_shipd_browser_check", {
                    "draft_id": DRAFT_ID, "check": "prechecks", "user_authorized": False,
                })
                assert refused.isError

    asyncio.run(exercise())


def test_browser_controls_advance_distinct_checks_and_leave_confirmation_open(tmp_path, monkeypatch):
    async def exercise():
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.launch()
            except PlaywrightError as exc:
                if os.environ.get("SHIPD_REQUIRE_BROWSER") == "1":
                    raise
                pytest.skip(f"Playwright Chromium unavailable: {exc}")
            async with browser:
                page = await browser.new_page()
                await page.route(draft_url(DRAFT_ID), lambda route: route.fulfill(
                    content_type="text/html",
                    body="""<main>
                        <section><h2>Checks not yet run</h2><button onclick="document.querySelector('aside').hidden=false">
                          Run Checks</button></section>
                        <section><h2>Scope Gate</h2><button>Run</button></section>
                        <section><h2>Quality Checks</h2><div><button>Run Checks</button></div>
                          <div><button disabled>Run Checks</button></div><div><button>Run Checks</button></div></section>
                        <section><button>Build Image</button></section><section><button>Run Rollouts</button></section>
                        <section><h2>Trial QA</h2><button>Start</button></section>
                        <aside role="dialog" hidden><button id="confirm" onclick="window.confirmed=true">Confirm</button></aside>
                    </main>""",
                ))
                await page.goto(draft_url(DRAFT_ID))
                check, _ = await find_control(page, "quality-2")
                assert check["status"] == "disabled"
                check, _ = await find_control(page, "trial-qa")
                assert check["label"] == "Start"
                actions = BrowserChecks(tmp_path / "profile")

                async def use_local_page(_):
                    return page

                monkeypatch.setattr(actions, "_page_for", use_local_page)
                result = await actions.start(DRAFT_ID, "prechecks", retry=False)
                assert result["status"] == "awaiting_browser_confirmation"
                assert await page.locator("#confirm").is_visible()
                assert not await page.evaluate("Boolean(window.confirmed)")
                assert (await actions.start(DRAFT_ID, "trial-qa", retry=False))["status"] == "dialog_open"

    assert not on_draft(f"https://shipd.ai.example.org/quests/olympus/challenges/{DRAFT_ID}", DRAFT_ID)
    asyncio.run(exercise())


@pytest.mark.skipif(os.environ.get("SHIPD_TEST_CONTRIBUTOR_DOCKER") != "1", reason="Live Docker smoke is opt-in")
def test_local_olympus_docker_contract(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    authoring.capture(c)
    result = authoring.verify(c, log=print)
    assert result["passed"], result
    evidence = Path(result["evidence_dir"])
    assert len(list(evidence.glob("*/result.xml"))) == 12
    assert "new without solution #1: exit 1" in (evidence / "docker.log").read_text()
    assert read_json(c.root / authoring.VERIFY_RECEIPT)["digest"] == result["digest"]


def test_stage_json_is_the_last_object_in_a_reply():
    docs = {"dockerfile": DOCKERFILE, "approach": "Apply it.", "environment": "Python."}
    assert models.output_json(json.dumps(docs)) == docs
    assert models.output_json(f"Done.\n```json\n{json.dumps(docs, indent=2)}\n```") == docs
    assert models.output_json('The helper takes {name}. {"draft": 1}\nFinal answer:\n' + json.dumps(docs)) == docs
    for reply in ("All changes are in place.", "[1, 2]", '{"dockerfile": '):
        with pytest.raises(ValueError, match="one JSON object"):
            models.output_json(reply)


def test_plan_stage_writes_a_description_the_local_gate_accepts(tmp_path, monkeypatch):
    from contribute import gates

    c = initialize_fixture(tmp_path, monkeypatch)
    reply = "The total’s “adjustment” is ignored… Apply it to every entry. Keep the default."
    monkeypatch.setattr(models, "invoke", lambda *_a, **_kw: reply)
    models.run_stage(c, "codex", "plan", None, ("Write prose.",), brief="Adjust totals.", timeout_seconds=30)
    assert c.artifact("description.md").read_text() == (
        "The total's \"adjustment\" is ignored... Apply it to every entry. Keep the default.\n"
    )
    assert gates.description_gate(c).status == "PASS"


def test_stage_failures_name_the_cause(tmp_path, monkeypatch):
    c = initialize_fixture(tmp_path, monkeypatch)
    (c.root / "tests" / "test.sh").unlink()
    invoke = models.invoke
    monkeypatch.setattr(models, "invoke", lambda *_a, **_kw: "Wrote the tests.")
    with pytest.raises(ValueError, match="did not write test.sh"):
        models.run_stage(c, "codex", "tests", None, (), brief="", timeout_seconds=30)
    with pytest.raises(ValueError, match="without the JSON object"):
        models.run_stage(c, "codex", "solution", None, (), brief="", timeout_seconds=30)

    # A real child process: Codex reports its failure on stdout and ends stderr with a notice.
    fake = tmp_path / "codex"
    fake.write_text(
        "#!/bin/sh\ncat >/dev/null\n"
        "echo '{\"type\":\"turn.started\"}'\n"
        "echo '{\"type\":\"turn.failed\",\"error\":{\"message\":\"You have hit your usage limit.\"}}'\n"
        "echo 'WARNING: approvals are rejected.' >&2\necho '- pass --config to change this.' >&2\nexit 1\n"
    )
    fake.chmod(0o755)
    monkeypatch.setattr(models, "binary", lambda _provider: str(fake))
    logs = tmp_path / "logs"
    logs.mkdir()
    with pytest.raises(ValueError, match=r"codex exited 1: You have hit your usage limit\. Logs: "):
        invoke("codex", None, "task", tmp_path, logs, writable=False, timeout_seconds=30)


def test_upstream_search_reports_the_github_cli_error(monkeypatch):
    from contribute import scout

    monkeypatch.setattr(scout.subprocess, "run", lambda *_a, **_kw: subprocess.CompletedProcess(
        [], 1, stdout="", stderr="HTTP 401: Bad credentials\n",
    ))
    with pytest.raises(RuntimeError, match="gh search failed: HTTP 401: Bad credentials"):
        scout.search_overlap("acme/widgets", "adjust totals")
