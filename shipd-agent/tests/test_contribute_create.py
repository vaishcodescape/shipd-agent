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
from contribute.create import Creator, solution_loc
from contribute.state import Contribution, load_contribution
from contribute.workspace import Workspace, github_search, is_test_path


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
        self.assertEqual((task["category"], task["difficulty"]), ("Feature", "Hard"))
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
        self.assertEqual((task["category"], task["difficulty"]), ("Bug Fix", "Medium"))

    def test_no_fix_round_once_time_is_up(self) -> None:
        llm = FakeLLM(self.ws, [FAIL, FAIL, PASS])
        with patch.object(Creator, "time_left", return_value=0), \
                patch("contribute.create.github_search", return_value=""), \
                patch("contribute.create.fetch_opportunities", return_value=[]):
            result = self.make(llm).run()
        self.assertFalse(result.ok)
        self.assertNotIn("fix", llm.labels)
        self.assertEqual(llm.time_limits["solution"], 120)  # the per-phase floor

    def test_solution_loc_counts_added_code_lines(self) -> None:
        patch_text = "+++ b/a.go\n+line\n+\n+  \n-old\n+x\n"
        self.assertEqual(solution_loc(patch_text), 2)


if __name__ == "__main__":
    unittest.main()
