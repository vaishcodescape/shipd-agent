# Workspace sandbox/git behaviour and the content-creation orchestrator, with a
# scripted fake LLM driving the real tools against a real temporary git repo.

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contribute.agents import Critique, IdeaList, Issue, SubmissionDocs, TaskDescription, TaskIdea
from contribute.create import Creator, auto_pick, solution_loc
from contribute.state import Contribution, load_contribution
from contribute import workspace as workspace_module
from contribute.workspace import Workspace, github_search, is_test_path, search_failed, throttle_search


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def make_repo(repo: Path) -> str:
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "src").mkdir()
    (repo / "src" / "agg.go").write_text("package src\n\nfunc Sum() {}\n")
    (repo / "README.md").write_text("# db\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    return git(repo, "rev-parse", "HEAD").strip()


def fake_docker(argv, **kwargs):
    return 0, "ok"


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"CONTRIBUTIONS_DIR": self.tmp.name})
        self.env.start()
        self.c = Contribution(id="acme-db-1", repo="acme/db")
        self.c.base_commit = make_repo(self.c.repo_dir)
        self.c.artifacts_dir.mkdir(parents=True)
        self.c.artifact("task.json").write_text(json.dumps({
            "title": "", "githubRepoUrl": "https://github.com/acme/db",
            "githubCommitHash": self.c.base_commit, "language": "Go", "testOutputMode": "junit_xml",
        }))
        self.c.save()
        self.ws = Workspace(self.c, run_cmd=fake_docker)

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()


class WorkspaceTests(Fixture):
    def test_is_test_path(self) -> None:
        for path in ("test.sh", "tests/test_x.py", "pkg/agg_test.go", "src/a.spec.ts",
                     "src/__tests__/a.ts", "pkg/testdata/in.json", "conftest.py", "FooTest.java"):
            self.assertTrue(is_test_path(path), path)
        for path in ("src/agg.go", "src/latest.py", "docs/testing.md", "contest/a.py", "test.sh.bak"):
            self.assertFalse(is_test_path(path), path)

    def test_sandbox_refusals(self) -> None:
        self.assertIn("escapes", self.ws.write_file("../outside.txt", "x"))
        self.assertIn(".git", self.ws.write_file(".git/config", "x"))
        self.assertIn("challenge", self.ws.write_file("challenge/a_test.go", "x"))
        self.assertIn("Shipd", self.ws.write_file("src/a.go", "// built for Olympus"))
        self.assertIn("Refused", self.ws.write_artifact("test.patch", "x"))
        self.ws.write_policy = lambda p: "Refused: test path" if is_test_path(p) else None
        self.assertIn("Refused", self.ws.write_file("src/agg_test.go", "package src"))
        self.assertIn("Wrote", self.ws.write_file("src/agg.go", "package src\n"))

    def test_edit_requires_unique_match(self) -> None:
        self.assertIn("occurs 0 times", self.ws.edit_file("src/agg.go", "nope", "x"))
        self.assertIn("Edited", self.ws.edit_file("src/agg.go", "func Sum() {}", "func Sum() int { return 0 }"))

    def test_artifact_tools_reject_invalid_dockerfile_and_keep_the_saved_file(self) -> None:
        valid = ('FROM public.ecr.aws/d3j8x8q7/olympus-base-python:latest\n'
                 'WORKDIR /app\nRUN pip install pytest\nCMD ["/bin/bash"]\n')
        tools = {tool.name: tool for tool in self.ws.container_tools(with_build=True)}
        self.assertIn("Wrote", tools["write_artifact"].invoke({"name": "Dockerfile", "content": valid}))
        result = tools["write_artifact"].invoke({"name": "Dockerfile", "content": "FROM python:3.12-bookworm\n"})
        self.assertIn("Not built FROM an Olympus base image", result)
        self.assertEqual(tools["read_artifact"].invoke({"name": "Dockerfile"}), valid)

    def test_diff_includes_new_files_and_leaves_index_alone(self) -> None:
        self.ws.write_file("src/agg.go", "package src\n\nfunc Sum() int { return 1 }\n")
        self.ws.write_file("src/distinct.go", "package src\n")
        self.assertEqual(self.ws.changed_files(), ["src/agg.go", "src/distinct.go"])
        diff = self.ws.diff(["src/distinct.go", "src/agg.go"])
        self.assertIn("b/src/distinct.go", diff)
        self.assertIn("new file mode", diff)
        self.assertEqual(git(self.c.repo_dir, "diff", "--cached"), "")
        self.ws.reset_clean()
        self.assertEqual(self.ws.changed_files(), [])
        self.ws.apply_patch(self._write_tmp(diff))
        self.assertEqual(self.ws.changed_files(), ["src/agg.go", "src/distinct.go"])

    def _write_tmp(self, text: str) -> Path:
        path = Path(self.tmp.name) / "p.patch"
        path.write_text(text)
        return path

    def test_container_runs_offline_with_read_only_repo(self) -> None:
        calls = []
        ws = Workspace(self.c, run_cmd=lambda argv, **kw: (calls.append(argv), (0, "done"))[1])
        out = ws.run_in_container("pytest tests/test_x.py")
        self.assertEqual(calls[0], ["docker", "rm", "-f", ws.container_name])  # stale one from a crash
        start = calls[1]
        self.assertEqual(start[:3], ["docker", "run", "-d"])
        self.assertEqual(start[start.index("--network") + 1], "none")
        self.assertTrue(any(a.endswith(":/src:ro") for a in start))
        self.assertFalse(any(a.endswith(":/app/target") for a in start))  # would hide a repo's target/
        self.assertEqual(calls[2][:3], ["docker", "exec", ws.container_name])
        self.assertIn("pytest tests/test_x.py", calls[2][-1])
        self.assertTrue(out.startswith("exit 0"))
        ws.run_in_container("pytest")
        self.assertEqual([a[:2] for a in calls[3:]], [["docker", "exec"]])  # no second container start

    def test_only_changed_files_are_synced(self) -> None:
        calls = []
        ws = Workspace(self.c, run_cmd=lambda argv, **kw: (calls.append(argv), (0, ""))[1])
        ws.run_in_container("true")
        self.assertNotIn("tar", calls[-1][-1])  # clean tree: the image already has it
        ws.write_file("src/distinct.go", "package src\n")
        ws.edit_file("src/agg.go", "func Sum() {}", "func Sum() int { return 0 }")
        ws.run_in_container("true")
        script = calls[-1][-1]
        self.assertIn("tar -C /src -cf - -- src/agg.go src/distinct.go | tar -C /app -xf -", script)
        # A file deleted on the host is deleted in /app; a reverted one is synced back.
        ws.reset_clean()
        ws.run_in_container("true")
        script = calls[-1][-1]
        self.assertIn("tar -C /src -cf - -- src/agg.go |", script)
        self.assertIn("rm -f -- /app/src/distinct.go", script)

    def test_container_timeout_removes_the_container(self) -> None:
        calls = []

        def runner(argv, **kw):
            calls.append(argv)
            return (124, "timed out") if argv[1] == "exec" else (0, "")

        ws = Workspace(self.c, run_cmd=runner)
        ws.run_in_container("pytest", timeout_sec=10)  # raised to the 60 s floor
        self.assertIn("timeout -k 10 40 bash -c pytest", calls[2][-1])
        self.assertEqual(calls[3], ["docker", "rm", "-f", ws.container_name])
        ws.run_in_container("pytest")
        self.assertEqual(calls[5][:3], ["docker", "run", "-d"])  # a fresh container next time

    def test_a_dead_container_is_restarted_once(self) -> None:
        calls = []
        # rm, run, exec (dead), rm, then a fresh start: rm, run, exec.
        replies = iter([(0, ""), (0, "id"), (1, "Error: container x is not running"),
                        (0, ""), (0, ""), (0, "id"), (0, "ok")])

        def runner(argv, **kw):
            calls.append(argv)
            return next(replies)

        ws = Workspace(self.c, run_cmd=runner)
        self.assertEqual(ws.run_in_container("pytest"), "exit 0\nok")
        self.assertEqual([a[1] for a in calls].count("run"), 2)

    def test_missing_image_is_rebuilt_once(self) -> None:
        # Later steps have no build_image tool, so a pruned image is rebuilt for them.
        self.c.artifact("Dockerfile").parent.mkdir(parents=True, exist_ok=True)
        self.c.artifact("Dockerfile").write_text("FROM scratch\n")
        image = {"built": False}

        def runner(argv, **kw):
            if argv[:2] == ["docker", "build"]:
                image["built"] = True
                return 0, "built"
            if argv[:2] == ["docker", "run"]:
                return (0, "id") if image["built"] else (125, "Unable to find image 'x' locally")
            if argv[:2] == ["docker", "exec"]:
                return 0, "ok"
            return 1, ""

        ws = Workspace(self.c, run_cmd=runner)
        self.assertEqual(ws.run_in_container("cargo check"), "exit 0\nok")
        broken = Workspace(self.c, run_cmd=lambda argv, **kw: (125, "Unable to find image 'x' locally")
                           if argv[:2] == ["docker", "run"] else (1, "build failed"))
        self.assertIn("rebuilding it failed", broken.run_in_container("cargo check"))

    def test_github_search_waits_out_the_rate_limit_and_caches(self) -> None:
        workspace_module._search_cache.clear()
        calls, slept = [], []

        def runner(argv, **kw):
            calls.append(argv[2])
            if len(calls) == 1:
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 403: API rate limit exceeded for user ID 1.")
            return subprocess.CompletedProcess(argv, 0, "[]", "")

        out = github_search("acme/db", "rate-limited query", runner=runner, sleep=slept.append)
        self.assertEqual(out, "(no matching PRs or issues)")
        self.assertFalse(search_failed(out))
        self.assertEqual(calls, ["prs", "prs", "issues"])
        self.assertIn(30, slept)
        github_search("acme/db", "rate-limited query", runner=runner, sleep=slept.append)
        self.assertEqual(len(calls), 3)  # answered from the cache

    def test_a_search_that_keeps_failing_is_not_a_clean_duplicate_check(self) -> None:
        workspace_module._search_cache.clear()

        def runner(argv, **kw):
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 403: API rate limit exceeded")

        out = github_search("acme/db", "always limited", runner=runner, sleep=lambda s: None)
        self.assertTrue(search_failed(out))
        unchecked = {"effective_difficulty": 5, "duplicate_check_failed": True}
        checked = {"effective_difficulty": 4, "duplicate_check_failed": False}
        self.assertEqual(auto_pick([unchecked, checked]), 1)
        self.assertIsNone(auto_pick([unchecked]))

    def test_search_throttle_holds_the_per_minute_limit(self) -> None:
        workspace_module._search_times.clear()
        clock, slept = [1000.0], []

        def sleep(seconds):
            slept.append(seconds)
            clock[0] += seconds

        for _ in range(workspace_module.SEARCH_PER_MINUTE + 1):
            throttle_search(now=lambda: clock[0], sleep=sleep)
        self.assertEqual(len(slept), 1)
        self.assertGreaterEqual(clock[0] - 1000.0, 60)
        workspace_module._search_times.clear()

    def test_github_search_formats_hits(self) -> None:
        def runner(argv, **kw):
            kind = argv[2]
            hits = [{"number": 7, "state": "closed", "title": f"{kind} hit", "url": "u"}] if kind == "prs" else []
            return subprocess.CompletedProcess(argv, 0, json.dumps(hits), "")

        out = github_search("acme/db", "distinct", runner=runner)
        self.assertEqual(out, "pr #7 [closed] prs hit — u")


IDEA = TaskIdea(
    title="Distinct aggregations",
    ask="Add count(distinct x) to grouped queries.",
    behaviours=["count(distinct x) counts different non-null values per group"],
    subsystems=["src/"],
    why_hard="Crosses planner and executor.",
    search_terms=["distinct aggregation"],
    risks="none",
)


class FakeLLM:
    """Scripted agents: each label performs real tool calls on the workspace."""

    def __init__(self, ws: Workspace, critiques: list[Critique]) -> None:
        self.ws = ws
        self.critiques = list(critiques)
        self.labels: list[str] = []
        self.refusals: list[str] = []
        self.time_limits: dict[str, float | None] = {}

    def agent(self, label, tools, system, user, *, max_steps, max_seconds=None):
        self.labels.append(label)
        self.time_limits[label] = max_seconds
        if label == "ideas":
            return "notes"
        if label == "environment":
            self.ws.write_artifact("Dockerfile", "FROM public.ecr.aws/d3j8x8q7/olympus-base-go:latest\n"
                                                 "WORKDIR /app\nCOPY . .\nCMD [\"/bin/bash\"]\n")
            return "go test ./... with go-junit-report"
        if label == "solution":
            self.refusals.append(self.ws.write_file("src/agg_test.go", "package src"))
            self.ws.write_file("src/distinct.go", "package src\n\nfunc CountDistinct() int {\n\treturn 0\n}\n")
            return "CountDistinct added"
        if label == "tests":
            self.refusals.append(self.ws.write_file("src/distinct.go", "hijack"))
            self.ws.write_file("test.sh", "#!/bin/bash\ncd /app\n# --output_path base new\n")
            self.ws.write_file("src/distinct_test.go", "package src\n")
            return "tests written"
        if label == "fix":
            self.ws.write_file("src/distinct_test.go", "package src\n\n// stronger\n")
            return "fixed"
        raise AssertionError(label)

    def structured(self, schema, system, user):
        if schema is IdeaList:
            return IdeaList(ideas=[IDEA])
        if schema is TaskDescription:
            return TaskDescription(title="Distinct aggregations", description="Add count(distinct x) to grouped queries.")
        if schema is Critique:
            return self.critiques.pop(0)
        if schema is SubmissionDocs:
            return SubmissionDocs(approach="Adds CountDistinct.", environment="Go base image; go test.")
        raise AssertionError(schema)


PASS = Critique(requirement_coverage=["count distinct → TestDistinct"], issues=[], summary="clean")
FAIL = Critique(
    requirement_coverage=["count distinct → UNTESTED"],
    issues=[Issue(area="tests", problem="null values untested", fix="add a null test", blocking=True)],
    summary="gap",
)


class CreatorTests(Fixture):
    def make(self, llm, **kwargs) -> Creator:
        return Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: 0,
                       gates=lambda c, **kwargs: [], log=lambda m: None, **kwargs)

    def test_full_creation_splits_patches(self) -> None:
        llm = FakeLLM(self.ws, [PASS])
        with patch("contribute.create.github_search", return_value="(no matching PRs or issues)"), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = self.make(llm).run()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(llm.labels, ["ideas", "environment", "solution", "tests"])
        test_patch = self.c.artifact("test.patch").read_text()
        solution_patch = self.c.artifact("solution.patch").read_text()
        self.assertIn("b/test.sh", test_patch)
        self.assertIn("diff --git a/test.sh b/test.sh\nnew file mode 100755", test_patch)
        self.assertIn("b/src/distinct_test.go", test_patch)
        self.assertNotIn("distinct_test.go", solution_patch)
        self.assertIn("b/src/distinct.go", solution_patch)
        self.assertNotIn("hijack", solution_patch + test_patch)
        self.assertTrue(all(r.startswith("Refused") for r in llm.refusals))
        task = json.loads(self.c.artifact("task.json").read_text())
        self.assertEqual(task["title"], "Distinct aggregations")
        self.assertEqual(task["estimatedLOC"], 4)
        # Every editor field is filled, so one `problems create -d` completes the draft.
        self.assertEqual(task["category"], "Feature Request")  # the editor's label
        self.assertNotIn("difficulty", task)  # the Olympus editor has no such field
        self.assertEqual(self.c.artifact("approach.md").read_text(), "Adds CountDistinct.\n")
        self.assertIn("go test", self.c.artifact("environment.md").read_text())
        self.assertEqual(self.c.missing_artifacts(), [])
        # 30-minute budget: the solution agent gets the largest share (9 min).
        self.assertEqual(llm.time_limits["solution"], 540)
        self.assertEqual(self.ws.changed_files(), [])  # clone reset; work lives in patches
        self.assertEqual(load_contribution(self.c.id).stage, "self_reviewed")

    def test_critic_findings_trigger_a_fix_round(self) -> None:
        llm = FakeLLM(self.ws, [FAIL, PASS])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = self.make(llm).run()
        self.assertTrue(result.ok, result.message)
        self.assertIn("fix", llm.labels)
        self.assertIn("// stronger", self.c.artifact("test.patch").read_text())

    def test_gives_up_after_rounds(self) -> None:
        llm = FakeLLM(self.ws, [FAIL, FAIL])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = self.make(llm, critic_rounds=1).run()
        self.assertFalse(result.ok)
        self.assertIn("null values untested", result.message)

    def test_resume_skips_finished_phases(self) -> None:
        llm = FakeLLM(self.ws, [FAIL, FAIL])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            self.make(llm, critic_rounds=0).run()
        path = self.c.artifact("test.patch")
        path.write_text(path.read_text().replace("b/test.sh\nnew file mode 100755", "b/test.sh\nnew file mode 100644"))
        again = FakeLLM(self.ws, [PASS])
        result = self.make(again).run()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(again.labels, [])  # nothing re-generated
        self.assertIn("b/test.sh\nnew file mode 100755", path.read_text())

    def test_auto_mode_scouts_again_after_rejecting_every_idea(self) -> None:
        llm = FakeLLM(self.ws, [])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: None, rescout_on_reject=True,
                             gates=lambda c, **kwargs: [], log=lambda m: None).run()
        self.assertFalse(result.ok)
        notes = json.loads((self.c.root / "notes.json").read_text())
        self.assertNotIn("ideas", notes)
        self.assertEqual(notes["rejected_ideas"][0]["title"], "Distinct aggregations")

    def test_no_pick_stops_and_keeps_ideas(self) -> None:
        llm = FakeLLM(self.ws, [])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            creator = Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: None,
                              gates=lambda c, **kwargs: [], log=lambda m: None)
            result = creator.run()
        self.assertFalse(result.ok)
        self.assertEqual(json.loads((self.c.root / "notes.json").read_text())["ideas"][0]["title"],
                         "Distinct aggregations")

    def test_ideation_seeds_prompt_and_records_issue_url(self) -> None:
        from contribute.discover import Opportunity

        seed = Opportunity(number=42, title="Add distinct aggregations", url="https://github.com/acme/db/issues/42",
                           labels=["enhancement"], comments=3, reactions=5, body="Please add it.", score=9, accepted=True)
        llm = FakeLLM(self.ws, [PASS])
        prompts = []
        original_agent = llm.agent

        def agent(label, tools, system, user, *, max_steps, max_seconds=None):
            prompts.append(user)
            return original_agent(label, tools, system, user, max_steps=max_steps, max_seconds=max_seconds)

        llm.agent = agent
        good = IDEA.model_copy(update={"issue_url": "https://github.com/acme/db/issues/42"})
        bogus = IDEA.model_copy(update={"title": "Other", "issue_url": "https://evil.example/issues/1"})
        llm.structured = lambda schema, system, user: (
            IdeaList(ideas=[good, bogus]) if schema is IdeaList else FakeLLM.structured(llm, schema, system, user)
        )
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[seed]):
            result = self.make(llm).run()
        self.assertTrue(result.ok, result.message)
        self.assertIn("#42 Add distinct aggregations", prompts[0])
        notes = json.loads((self.c.root / "notes.json").read_text())
        self.assertEqual(notes["ideas"][1]["issue_url"], "")  # off-repo URL dropped
        task = json.loads(self.c.artifact("task.json").read_text())
        self.assertEqual(task["githubIssueUrl"], "https://github.com/acme/db/issues/42")

    def test_revise_applies_reviewer_feedback_then_self_checks(self) -> None:
        llm = FakeLLM(self.ws, [PASS])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            self.assertTrue(self.make(llm).run().ok)
        plan = Critique(
            requirement_coverage=[],
            issues=[
                Issue(area="prompt", problem="empty groups unstated", fix="state that empty groups count 0", blocking=False),
                Issue(area="tests", problem="no empty-group test", fix="add one", blocking=False),
            ],
            summary="state and test empty groups",
        )
        again = FakeLLM(self.ws, [plan, PASS])
        described = []
        original = again.structured

        def structured(schema, system, user):
            if schema is TaskDescription:
                described.append(user)
            return original(schema, system, user)

        again.structured = structured
        result = self.make(again).revise("Reviewer: empty groups are unspecified.")
        self.assertTrue(result.ok, result.message)
        self.assertIn("fix", again.labels)  # non-blocking reviewer items are still applied
        self.assertIn("empty groups count 0", described[0])
        notes = json.loads((self.c.root / "notes.json").read_text())
        self.assertEqual(notes["revisions"][0]["feedback"], "Reviewer: empty groups are unspecified.")

    def test_category_override_from_env(self) -> None:
        llm = FakeLLM(self.ws, [PASS])
        with patch.dict(os.environ, {"CONTRIB_CATEGORY": "Bug Fix", "CONTRIB_DIFFICULTY": "Medium"}), \
                patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            self.assertTrue(self.make(llm).run().ok)
        task = json.loads(self.c.artifact("task.json").read_text())
        self.assertEqual((task["category"], task["difficulty"]), ("Bugfix", "Medium"))

    def scripted(self, llm: FakeLLM, idea: TaskIdea, descriptions: list[TaskDescription]) -> dict[str, str]:
        """Serve ``idea`` and ``descriptions`` in order; returns each agent's last user message."""
        users: dict[str, str] = {}
        agent, structured = llm.agent, llm.structured

        def scripted_structured(schema, system, user):
            if schema is IdeaList:
                return IdeaList(ideas=[idea])
            if schema is TaskDescription:
                return descriptions.pop(0)
            return structured(schema, system, user)

        def recording_agent(label, tools, system, user, **kwargs):
            users[label] = user
            return agent(label, tools, system, user, **kwargs)

        llm.structured, llm.agent = scripted_structured, recording_agent
        return users

    def test_prompt_over_the_ask_limit_is_narrowed_before_building(self) -> None:
        wide = IDEA.model_copy(update={"behaviours": [
            "count(distinct x) counts different non-null values per group",
            "count(distinct x) over an empty group is 0",
            "a group of only nulls counts 0",
        ]})
        sprawl = " ".join(f"It must handle case {i}." for i in range(12))
        replies = [
            TaskDescription(title="Distinct", description=sprawl),
            TaskDescription(title="Distinct", description=sprawl),
            TaskDescription(title="Distinct", description="Add count(distinct x) to grouped queries.",
                            behaviours=wide.behaviours[:1]),
        ]
        llm = FakeLLM(self.ws, [PASS])
        users = self.scripted(llm, wide, replies)
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = self.make(llm).run()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(replies, [])  # the second repair got it under the limit
        notes = json.loads((self.c.root / "notes.json").read_text())
        self.assertEqual(notes["idea"]["behaviours"], wide.behaviours[:1])
        self.assertNotIn("empty group", users["tests"])

    def test_narrowing_the_prompt_in_self_check_tells_the_fix_to_follow(self) -> None:
        wide = IDEA.model_copy(update={"behaviours": [
            "count(distinct x) counts different non-null values per group",
            "count(distinct x) over an empty group is 0",
        ]})
        too_many = Critique(
            requirement_coverage=[],
            issues=[Issue(area="prompt", problem="too many asks", fix="cut the empty-group case", blocking=True)],
            summary="scope",
        )
        replies = [
            TaskDescription(title="Distinct", description="Add count(distinct x) to grouped queries."),
            TaskDescription(title="Distinct", description="Add count(distinct x) to grouped queries.",
                            behaviours=wide.behaviours[:1]),
        ]
        llm = FakeLLM(self.ws, [too_many, PASS])
        users = self.scripted(llm, wide, replies)
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = self.make(llm).run()
        self.assertTrue(result.ok, result.message)
        self.assertIn("now states only these behaviours", users["fix"])

    def test_fix_rounds_use_the_time_a_resume_left(self) -> None:
        creator = self.make(FakeLLM(self.ws, []))
        with patch.object(Creator, "time_left", return_value=25 * 60):
            self.assertEqual(creator.fix_seconds(2), 600)  # capped, not 3.6 min
            self.assertEqual(creator.fix_seconds(1), 600)
        # Overtime counts: a budget spent on the build still leaves each of
        # two rounds 8 minutes, not the 3.6 that cut repairs off mid-edit.
        with patch.object(Creator, "time_left", return_value=0):
            self.assertAlmostEqual(creator.fix_seconds(2), 480)
        with patch.object(Creator, "time_left", return_value=0), \
                patch.dict(os.environ, {"CONTRIB_OVERTIME_MINUTES": "0"}):
            self.assertAlmostEqual(creator.fix_seconds(2), 216)  # the fix share is the floor

    def test_no_fix_round_once_time_is_up(self) -> None:
        llm = FakeLLM(self.ws, [FAIL, FAIL, PASS])
        with patch.object(Creator, "time_left", return_value=0), \
                patch.dict(os.environ, {"CONTRIB_OVERTIME_MINUTES": "0"}), \
                patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = self.make(llm).run()
        self.assertFalse(result.ok)
        self.assertNotIn("fix", llm.labels)
        # A phase keeps its full share: a cut-short agent leaves half a solution.
        self.assertEqual(llm.time_limits["solution"], 540)

    def test_fix_rounds_run_into_overtime_instead_of_dropping_finished_work(self) -> None:
        llm = FakeLLM(self.ws, [FAIL, PASS])
        with patch.object(Creator, "time_left", return_value=0), \
                patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = self.make(llm).run()
        self.assertTrue(result.ok, result.message)
        self.assertIn("fix", llm.labels)

    def test_solution_loc_counts_added_code_lines(self) -> None:
        patch_text = "+++ b/a.go\n+line\n+\n+  \n-old\n+x\n"
        self.assertEqual(solution_loc(patch_text), 2)

    # --- finishing instead of stopping ------------------------------------------

    def run_creator(self, llm, **kwargs):
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            return self.make(llm, **kwargs).run()

    def test_a_repo_with_no_idea_is_an_early_drop(self) -> None:
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=FakeLLM(self.ws, []), workspace=self.ws, pick=lambda ideas: None,
                             rescout_on_reject=True, gates=lambda c, **kwargs: [], log=lambda m: None).run()
        self.assertTrue(result.early)
        self.assertTrue(result.retry_repo)

    def test_a_failure_after_building_is_not_an_early_drop(self) -> None:
        class NoSolution(FakeLLM):
            def agent(self, label, tools, system, user, **kwargs):
                if label == "solution":
                    self.labels.append(label)
                    return "explored only"
                return super().agent(label, tools, system, user, **kwargs)

        llm = NoSolution(self.ws, [])
        result = self.run_creator(llm)
        self.assertFalse(result.ok)
        self.assertFalse(result.early)
        self.assertEqual(llm.labels.count("solution"), 2)  # asked once more before giving up

    def test_a_solution_agent_that_wrote_nothing_is_run_once_more(self) -> None:
        prompts = []

        class SecondTry(FakeLLM):
            def agent(self, label, tools, system, user, **kwargs):
                if label == "solution":
                    prompts.append(user)
                    if len(prompts) == 1:
                        self.labels.append(label)
                        return "ran out of calls while reading"
                return super().agent(label, tools, system, user, **kwargs)

        result = self.run_creator(SecondTry(self.ws, [PASS]))
        self.assertTrue(result.ok, result.message)
        self.assertNotIn("previous attempt", prompts[0])
        self.assertIn("previous attempt ended without changing any file", prompts[1])

    def test_a_tests_agent_that_left_no_test_sh_is_run_once_more(self) -> None:
        prompts = []

        class ForgotRunner(FakeLLM):
            def agent(self, label, tools, system, user, **kwargs):
                if label == "tests":
                    prompts.append(user)
                    if len(prompts) == 1:
                        self.labels.append(label)
                        self.ws.write_file("src/distinct_test.go", "package src\n")
                        return "tests written, no runner yet"
                return super().agent(label, tools, system, user, **kwargs)

        result = self.run_creator(ForgotRunner(self.ws, [PASS]))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(len(prompts), 2)
        self.assertIn("without test.sh", prompts[1])
        self.assertIn("b/test.sh", self.c.artifact("test.patch").read_text())

    def test_no_test_sh_after_both_tries_drops_the_repo(self) -> None:
        class NeverWritesRunner(FakeLLM):
            def agent(self, label, tools, system, user, **kwargs):
                if label == "tests":
                    self.labels.append(label)
                    return "nothing"
                return super().agent(label, tools, system, user, **kwargs)

        llm = NeverWritesRunner(self.ws, [])
        result = self.run_creator(llm)
        self.assertFalse(result.ok)
        self.assertIn("test.sh", result.message)
        self.assertEqual(llm.labels.count("tests"), 2)

    def test_the_prompt_is_written_while_the_environment_is_built(self) -> None:
        import threading

        prompt_written = threading.Event()
        seen = []

        class Overlapping(FakeLLM):
            def agent(self, label, tools, system, user, **kwargs):
                if label == "environment":
                    # Serial code would deadlock here: the prompt came after the image.
                    seen.append(prompt_written.wait(10))
                return super().agent(label, tools, system, user, **kwargs)

            def structured(self, schema, system, user):
                result = super().structured(schema, system, user)
                if schema is TaskDescription:
                    prompt_written.set()
                return result

        result = self.run_creator(Overlapping(self.ws, [PASS]))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(seen, [True])
        notes = json.loads((self.c.root / "notes.json").read_text())
        self.assertIn("environment", notes)  # neither thread's notes were lost
        self.assertIn("idea", notes)

    def test_a_prompt_writer_error_is_raised_not_swallowed(self) -> None:
        class BrokenWriter(FakeLLM):
            def structured(self, schema, system, user):
                if schema is TaskDescription:
                    raise RuntimeError("anthropic.InternalServerError: overloaded")
                return super().structured(schema, system, user)

        with self.assertRaisesRegex(RuntimeError, "overloaded"):
            self.run_creator(BrokenWriter(self.ws, []))

    def test_a_build_that_fails_twice_stops_before_the_prompt_is_judged(self) -> None:
        ws = Workspace(self.c, run_cmd=lambda argv, **kw: (1, "E: Unable to locate package libfoo")
                       if "build" in argv else (0, "ok"))
        llm = FakeLLM(ws, [])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=llm, workspace=ws, pick=lambda ideas: 0,
                             gates=lambda c, **kwargs: [], log=lambda m: None).run()
        self.assertFalse(result.ok)
        self.assertIn("does not build", result.message)
        self.assertTrue(result.retry_repo)
        self.assertFalse(result.transient)
        self.assertEqual(llm.labels.count("environment"), 2)  # one repair with the build log
        self.assertNotIn("solution", llm.labels)

    def test_docker_keeps_working_after_the_time_budget_is_spent(self) -> None:
        import time

        creator = self.make(FakeLLM(self.ws, []))
        creator.deadline = time.monotonic() - 60  # the budget ended a minute ago
        self.ws.deadline = creator.deadline
        seconds = creator.phase_seconds("solution")
        self.assertEqual(seconds, 540)
        self.assertGreaterEqual(self.ws.deadline - time.monotonic(), 530)
        self.ws.write_artifact("Dockerfile", "FROM public.ecr.aws/d3j8x8q7/olympus-base-go:latest\n"
                                             "WORKDIR /app\nCOPY . .\nCMD [\"/bin/bash\"]\n")
        self.assertIn("exit 0", creator._environment_build() + " exit 0")
        self.assertGreaterEqual(self.ws.deadline - time.monotonic(), 890)  # a build always gets its window

    def test_the_gate_deadline_is_floored_too(self) -> None:
        import time

        deadlines = []
        llm = FakeLLM(self.ws, [PASS])
        with patch.object(Creator, "time_left", return_value=0), \
                patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            creator = Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: 0,
                              gates=lambda c, deadline=None, **kw: deadlines.append(deadline) or [],
                              log=lambda m: None)
            self.assertTrue(creator.run().ok)
        self.assertGreaterEqual(deadlines[0] - time.monotonic(), 890)

    def test_docker_trouble_in_the_gates_is_transient_whatever_the_critic_says(self) -> None:
        from contribute.gates import GateResult

        class CriticAlsoFails(FakeLLM):
            def structured(self, schema, system, user):
                if schema is Critique:
                    raise RuntimeError("overloaded")
                return super().structured(schema, system, user)

        broken = GateResult("tests in Docker", infrastructure_error=True)
        broken.add("BLOCKER", "Docker did not run", "Cannot connect to the Docker daemon")
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=CriticAlsoFails(self.ws, []), workspace=self.ws, pick=lambda ideas: 0,
                             gates=lambda c, **kwargs: [broken], log=lambda m: None).run()
        self.assertFalse(result.ok)
        self.assertTrue(result.transient)

    def test_duplicate_searches_run_side_by_side_and_once_per_term(self) -> None:
        import threading

        both = threading.Barrier(2, timeout=10)
        terms = []

        def search(repo, term):
            terms.append(term)
            both.wait()  # serial searches would time out here
            return "(no matching PRs or issues)"

        class TwoIdeas(FakeLLM):
            def structured(self, schema, system, user):
                if schema is IdeaList:
                    other = IDEA.model_copy(update={"title": "Window frames",
                                                    "search_terms": ["distinct aggregation", "window frame"]})
                    return IdeaList(ideas=[IDEA, other])
                return super().structured(schema, system, user)

        with patch("contribute.create.github_search", side_effect=search), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            ideas = self.make(TwoIdeas(self.ws, [])).ideate()
        self.assertEqual(sorted(terms), ["distinct aggregation", "window frame"])
        self.assertEqual(len(ideas), 2)

    def test_resume_fixes_the_labels_an_older_run_saved(self) -> None:
        task = json.loads(self.c.artifact("task.json").read_text())
        task.update(category="Feature", difficulty="Hard")
        self.c.artifact("task.json").write_text(json.dumps(task))
        self.assertTrue(self.run_creator(FakeLLM(self.ws, [PASS])).ok)
        task = json.loads(self.c.artifact("task.json").read_text())
        self.assertEqual(task["category"], "Feature Request")
        self.assertNotIn("difficulty", task)


    # --- fix rounds that make things worse, and scouts that find nothing --------

    def failing_gate(self, evidence: str = "NameError: name 'helper' is not defined"):
        from contribute.gates import GateResult

        gate = GateResult("tests in Docker")
        gate.add("BLOCKER", "test.sh new with solution exited 1", evidence, "new must pass with the solution.")
        return gate

    def test_a_fix_round_that_breaks_passing_checks_is_undone(self) -> None:
        # Round 1: the gates pass, the critic wants more. The fix leaves the
        # suite failing (round 2). The run must end on the content that passed.
        gate_runs = iter([[], [self.failing_gate()]])
        llm = FakeLLM(self.ws, [FAIL, FAIL])
        logs: list[str] = []
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: 0, critic_rounds=1,
                             gates=lambda c, **kwargs: next(gate_runs), log=logs.append).run()
        self.assertFalse(result.ok)
        self.assertNotIn("// stronger", self.c.artifact("test.patch").read_text())  # the broken rewrite is gone
        self.assertIn("b/test.sh", self.c.artifact("test.patch").read_text())
        # What is left to do is what the critic asked of the passing content.
        self.assertIn("null values untested", result.message)
        self.assertNotIn("NameError", result.message)
        self.assertEqual(self.ws.changed_files(), [])
        self.assertTrue(any("going back to the content that passed" in line for line in logs))

    def test_a_prompt_only_round_reuses_the_passing_docker_run(self) -> None:
        from contribute.gates import GateResult

        PROMPT = Critique(
            requirement_coverage=["count distinct → TestDistinct"],
            issues=[Issue(area="prompt", problem="ask is vague", fix="state the ask", blocking=True)],
            summary="vague",
        )
        calls: list[int] = []

        def gates(c, **kwargs):
            calls.append(1)
            return [GateResult("tests in Docker")]

        llm = FakeLLM(self.ws, [PROMPT, PASS])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.run_static_gates", return_value=[]), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: 0,
                             gates=gates, log=lambda m: None).run()
        self.assertTrue(result.ok, result.message)
        self.assertNotIn("fix", llm.labels)  # only the prompt changed
        self.assertEqual(len(calls), 1)  # round 2 reused round 1's Docker run

    def test_changed_code_reruns_the_docker_gate(self) -> None:
        from contribute.gates import GateResult

        calls: list[int] = []

        def gates(c, **kwargs):
            calls.append(1)
            return [GateResult("tests in Docker")]

        llm = FakeLLM(self.ws, [FAIL, PASS])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: 0,
                             gates=gates, log=lambda m: None).run()
        self.assertTrue(result.ok, result.message)
        self.assertIn("fix", llm.labels)
        self.assertEqual(len(calls), 2)

    def test_the_next_fix_starts_from_the_passing_content_and_is_told_why(self) -> None:
        gate_runs = iter([[], [self.failing_gate()], []])
        llm = FakeLLM(self.ws, [FAIL, FAIL, PASS])
        users: list[str] = []
        trees: list[str] = []
        original = llm.agent

        def agent(label, tools, system, user, **kwargs):
            if label == "fix":
                users.append(user)
                trees.append((self.c.repo_dir / "src" / "distinct_test.go").read_text())
            return original(label, tools, system, user, **kwargs)

        llm.agent = agent
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: 0,
                             gates=lambda c, **kwargs: next(gate_runs), log=lambda m: None).run()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(len(users), 2)
        self.assertNotIn("stronger", trees[1])  # second repair began from the tests that passed
        self.assertNotIn("was discarded", users[0])
        self.assertIn("was discarded because it left the checks failing", users[1])
        self.assertIn("NameError", users[1])
        self.assertIn("null values untested", users[1])

    def test_checks_that_never_passed_are_not_rolled_back(self) -> None:
        # Nothing to go back to: the failure is reported as it is.
        llm = FakeLLM(self.ws, [PASS, PASS])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: 0, critic_rounds=1,
                             gates=lambda c, **kwargs: [self.failing_gate()], log=lambda m: None).run()
        self.assertFalse(result.ok)
        self.assertIn("NameError", result.message)
        self.assertIn("// stronger", self.c.artifact("test.patch").read_text())  # the fix round ran and stays

    def fix_round_that_deletes(self, victim: str) -> None:
        class Wrecker(FakeLLM):
            def agent(self, label, tools, system, user, **kwargs):
                if label == "fix":
                    self.labels.append(label)
                    (self.ws.repo / victim).unlink()
                    return "stopped mid-edit"
                return super().agent(label, tools, system, user, **kwargs)

        result = self.run_creator(Wrecker(self.ws, [FAIL, PASS]))
        self.assertTrue(result.ok, result.message)
        self.assertIn("b/test.sh", self.c.artifact("test.patch").read_text())
        self.assertIn("b/src/distinct.go", self.c.artifact("solution.patch").read_text())
        notes = json.loads((self.c.root / "notes.json").read_text())
        self.assertIn("test.sh", notes["test_files"])
        self.assertEqual(notes["solution_files"], ["src/distinct.go"])

    def test_a_fix_round_that_deletes_the_runner_is_undone(self) -> None:
        self.fix_round_that_deletes("test.sh")

    def test_a_fix_round_that_deletes_the_solution_is_undone(self) -> None:
        self.fix_round_that_deletes("src/distinct.go")

    def test_a_fix_agent_that_raises_leaves_the_patches_as_they_were(self) -> None:
        class Dies(FakeLLM):
            def agent(self, label, tools, system, user, **kwargs):
                if label == "fix":
                    self.ws.write_file("src/distinct_test.go", "half a rewrite")
                    raise RuntimeError("provider down")
                return super().agent(label, tools, system, user, **kwargs)

        llm = Dies(self.ws, [FAIL])
        with self.assertRaises(RuntimeError):
            self.run_creator(llm)
        before = self.c.artifact("test.patch").read_text()
        self.assertNotIn("half a rewrite", before)
        # The resume applies the saved patches over the leftovers and passes.
        result = self.run_creator(FakeLLM(self.ws, [PASS]))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.c.artifact("test.patch").read_text(), before)

    def test_the_critic_is_shown_what_it_asked_for_last_round(self) -> None:
        llm = FakeLLM(self.ws, [FAIL, PASS])
        seen: list[str] = []
        original = llm.structured

        def structured(schema, system, user):
            if schema is Critique:
                seen.append(user)
            return original(schema, system, user)

        llm.structured = structured
        self.assertTrue(self.run_creator(llm).ok)
        self.assertNotIn("You raised these last round", seen[0])
        self.assertIn("You raised these last round", seen[1])
        self.assertIn("[tests] null values untested", seen[1])
        self.assertIn("further hardening", seen[1])

    def test_fix_findings_put_a_failing_suite_first(self) -> None:
        gate_runs = iter([[self.failing_gate()], []])
        llm = FakeLLM(self.ws, [FAIL, PASS])
        users: list[str] = []
        original = llm.agent

        def agent(label, tools, system, user, **kwargs):
            if label == "fix":
                users.append(user)
            return original(label, tools, system, user, **kwargs)

        llm.agent = agent
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: 0,
                             gates=lambda c, **kwargs: next(gate_runs), log=lambda m: None).run()
        self.assertTrue(result.ok, result.message)
        self.assertLess(users[0].index("[tests in Docker]"), users[0].index("null values untested"))
        self.assertIn("A failing ./test.sh comes first", users[0])

    def test_a_scout_with_no_ideas_is_run_once_more(self) -> None:
        class SlowStart(FakeLLM):
            lists = [IdeaList(ideas=[]), IdeaList(ideas=[IDEA])]

            def structured(self, schema, system, user):
                if schema is IdeaList:
                    return self.lists.pop(0)
                return super().structured(schema, system, user)

        llm = SlowStart(self.ws, [PASS])
        result = self.run_creator(llm)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(llm.labels.count("ideas"), 2)

    def test_no_ideas_twice_is_an_early_drop_that_says_so(self) -> None:
        class Empty(FakeLLM):
            def structured(self, schema, system, user):
                if schema is IdeaList:
                    return IdeaList(ideas=[])
                return super().structured(schema, system, user)

        llm = Empty(self.ws, [])
        with patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = Creator(self.c, llm=llm, workspace=self.ws, pick=lambda ideas: None, rescout_on_reject=True,
                             gates=lambda c, **kwargs: [], log=lambda m: None).run()
        self.assertFalse(result.ok)
        self.assertTrue(result.early and result.retry_repo)
        self.assertIn("found no idea", result.message)
        self.assertNotIn("reached the bar", result.message)
        self.assertEqual(llm.labels.count("ideas"), 2)
        # Nothing empty is saved, so a resume scouts instead of picking from [].
        notes_path = self.c.root / "notes.json"
        notes = json.loads(notes_path.read_text()) if notes_path.is_file() else {}
        self.assertNotIn("ideas", notes)
        self.assertNotIn("rejected_ideas", notes)

    def test_agents_have_no_model_call_cap_unless_asked(self) -> None:
        from contribute.agents import UNCAPPED_STEPS, step_budget

        with patch.dict(os.environ, {"CONTRIB_CAP_MODEL_CALLS": "", "CONTRIB_FIX_MAX_STEPS": ""}):
            self.assertEqual(step_budget("fix"), UNCAPPED_STEPS)  # the time budget ends it
        with patch.dict(os.environ, {"CONTRIB_CAP_MODEL_CALLS": "1"}):
            self.assertEqual(step_budget("fix"), 30)
            self.assertEqual(step_budget("solution"), 45)
        with patch.dict(os.environ, {"CONTRIB_FIX_MAX_STEPS": "12"}):
            self.assertEqual(step_budget("fix"), 12)


if __name__ == "__main__":
    unittest.main()
