# Local gate tests: Olympus guide rules (static) and the Docker test contract
# (fake runner writing real JUnit XML; no Docker needed).

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contribute.gates import (
    BUILD_SLOTS,
    PatchedImageRunner,
    docker_build,
    dockerfile_digest,
    image_tag,
    inspect_built_image,
    description_gate,
    dockerfile_gate,
    gates_passed,
    junit_outcomes,
    junit_problem,
    strip_ansi,
    mechanical_gate,
    patches_gate,
    repo_gate,
    run_static_gates,
    task_gate,
    extract_test_sh,
)
from contribute.state import Contribution
from contribute.workspace import Workspace

SHA = "9e5cfe0171adff531d30a9df3e111686996f4a9f"

GOOD_DOCKERFILE = """FROM public.ecr.aws/d3j8x8q7/olympus-base-go:latest

WORKDIR /app
COPY go.mod go.sum* ./
RUN go mod download
COPY . .

CMD ["/bin/bash"]
"""

GOOD_TEST_SH = """#!/usr/bin/env bash
set -uo pipefail
cd /app
OUTPUT_PATH=""
if [ "${1:-}" = "--output_path" ]; then OUTPUT_PATH="$2"; shift 2; fi
MODE="${1:-new}"
case "$MODE" in
  base) go test -count=1 -v ./query/... ;;
  new) go test -count=1 -v -run '^TestDistinct' ./query/... ;;
esac
"""


def make_patch(files: dict[str, str]) -> str:
    chunks = []
    for path, body in files.items():
        lines = body.splitlines()
        mode = "100755" if path == "test.sh" else "100644"
        chunks.append(
            f"diff --git a/{path} b/{path}\nnew file mode {mode}\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + line for line in lines) + "\n"
        )
    return "".join(chunks)


GOOD_TEST_PATCH = make_patch(
    {"test.sh": GOOD_TEST_SH, "query/distinct_test.go": "package query\n\nfunc TestDistinct(t *testing.T) {}"}
)
GOOD_SOLUTION_PATCH = make_patch({"query/distinct.go": "package query\n\nfunc distinct() {}"})
GOOD_DESCRIPTION = (
    "Add support for distinct aggregations in grouped queries. count(distinct x) counts "
    "the different non-null values a group holds, and a value that appears in several "
    "partitions counts only once.\n"
)


class GateFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"CONTRIBUTIONS_DIR": self.tmp.name})
        self.env.start()
        self.c = Contribution(id="acme-db-1", repo="acme/db", base_commit=SHA)
        self.c.artifacts_dir.mkdir(parents=True)
        self.write(
            {
                "task.json": json.dumps(
                    {
                        "title": "Distinct aggregations",
                        "githubRepoUrl": "https://github.com/acme/db",
                        "githubCommitHash": SHA,
                        "testOutputMode": "junit_xml",
                        "language": "Python",
                    }
                ),
                "description.md": GOOD_DESCRIPTION,
                "Dockerfile": GOOD_DOCKERFILE,
                "test.patch": GOOD_TEST_PATCH,
                "solution.patch": GOOD_SOLUTION_PATCH,
            }
        )

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            self.c.artifact(name).write_text(text, encoding="utf-8")

    def findings(self, result) -> str:
        return " | ".join(f"{f.severity} {f.finding}" for f in result.findings)


class StaticGateTests(GateFixture):
    def test_good_submission_passes_content_gates(self) -> None:
        for gate in (task_gate, description_gate, dockerfile_gate, patches_gate):
            result = gate(self.c)
            self.assertEqual(result.status, "PASS", f"{result.name}: {self.findings(result)}")

    def test_dockerfile_rules(self) -> None:
        self.write(
            {
                "Dockerfile": "FROM python:3.12\nWORKDIR /src\nCOPY . .\n"
                "RUN pip install -e . && pytest -q\nRUN git apply test.patch\n"
            }
        )
        text = self.findings(dockerfile_gate(self.c))
        for needle in ("Olympus base image", "WORKDIR must be /app", 'CMD ["/bin/bash"]',
                       "Tests run during the build", "references the patches"):
            self.assertIn(needle, text)

    def test_slow_build_patterns_block(self) -> None:
        self.write({
            "Dockerfile": "FROM public.ecr.aws/d3j8x8q7/olympus-base-go:latest\n"
            "WORKDIR /app\nCOPY . /app\nRUN apt-get update && apt-get install -y curl\n"
            "RUN go build -o /tmp/out ./...\nRUN cargo build --release --workspace\n"
            "CMD [\"/bin/bash\"]\n",
        })
        result = dockerfile_gate(self.c)
        text = self.findings(result)
        self.assertIn("System packages are installed after COPY", text)
        self.assertIn("compiles the whole repo", text)
        self.assertEqual(result.status, "FAIL")

    def test_nextest_from_source_is_flagged_but_not_blocking(self) -> None:
        self.write({"Dockerfile": GOOD_DOCKERFILE.replace(
            "RUN go mod download", "RUN cargo +nightly install --locked cargo-nextest")})
        result = dockerfile_gate(self.c)
        self.assertIn("MINOR cargo-nextest is compiled from source", self.findings(result))
        self.assertEqual(result.status, "PASS")

    def test_description_rules(self) -> None:
        self.write(
            {"description.md": "# Distinct\n\n- add count distinct\n\n```go\nx := 1\n```\n"
             "See https://example.com. Built for Olympus.\n"}
        )
        text = self.findings(description_gate(self.c))
        for needle in ("Headings", "Bulleted", "Code snippet", "URL", "Quest leak"):
            self.assertIn(needle, text)

    def test_word_limit_counts_title(self) -> None:
        self.write({"description.md": "word " * 999})
        self.assertIn("over 1,000 words", self.findings(description_gate(self.c)))

    def test_patch_rules(self) -> None:
        self.write(
            {
                "test.patch": make_patch(
                    {"challenge/olympus_test.go": "package challenge", "package-lock.json": "{}"}
                ),
                "solution.patch": make_patch({"challenge/olympus_test.go": "// Shipd"}),
            }
        )
        text = self.findings(patches_gate(self.c))
        for needle in ("Quest leak in test.patch paths", "Quest leak in solution.patch content",
                       "owns", "lockfiles", "does not create test.sh"):
            self.assertIn(needle, text)

    def test_test_sh_rules(self) -> None:
        script = "#!/bin/bash\nset -e\n# runs the challenge tests\npytest -x tests/\n"
        self.write({"test.patch": make_patch({"test.sh": script})})
        text = self.findings(patches_gate(self.c))
        for needle in ("--output_path", "base/new", "Fail-fast", "set -e", "mentions the challenge"):
            self.assertIn(needle, text)

    def test_task_json_rules(self) -> None:
        self.write({"task.json": json.dumps({"githubRepoUrl": "https://github.com/other/repo",
                                             "githubCommitHash": "abc", "testOutputMode": "tap",
                                             "language": "Ruby"})})
        text = self.findings(task_gate(self.c))
        for needle in ("Title is empty", "Repo URL", "Commit hash", "testOutputMode", "Ruby"):
            self.assertIn(needle, text)

    def test_test_sh_extracted_from_patch(self) -> None:
        self.assertIn("--output_path", extract_test_sh(GOOD_TEST_PATCH) or "")
        self.assertIsNone(extract_test_sh(GOOD_SOLUTION_PATCH))

    def test_repo_gate_checks_clean_base_commit(self) -> None:
        repo = self.c.repo_dir
        repo.mkdir(parents=True)
        run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)  # noqa: E731
        run("init", "-q")
        (repo / "a.txt").write_text("1\n")
        run("add", ".")
        run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
        self.c.base_commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(repo_gate(self.c).status, "PASS")
        (repo / "a.txt").write_text("2\n")
        self.assertIn("uncommitted", self.findings(repo_gate(self.c)))

    def test_run_static_gates_reports_every_gate(self) -> None:
        names = [r.name for r in run_static_gates(self.c)]
        self.assertEqual(names, ["task.json", "description", "Dockerfile", "patches", "reviewer checks", "repo"])


def junit(path: Path, cases: dict[str, str]) -> None:
    body = []
    for name, outcome in cases.items():
        inner = {"failed": "<failure message='x'/>", "skipped": "<skipped/>"}.get(outcome, "")
        body.append(f"<testcase classname='q' name='{name}'>{inner}</testcase>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"<testsuite>{''.join(body)}</testsuite>", encoding="utf-8")


class FakeRunner:
    """Scripted (mode, with_solution) → list of per-attempt (exit, cases)."""

    def __init__(self, script, build_exit: int = 0) -> None:
        self.script = {k: list(v) for k, v in script.items()}
        self.build_exit = build_exit
        self.cleaned = False

    def build(self):
        return self.build_exit, "build log"

    def run(self, mode, *, with_solution, output):
        # Runs are parallel, so the attempt comes from the output name (…-<n>.xml).
        attempts = self.script[(mode, with_solution)]
        attempt = int(output.stem.rsplit("-", 1)[1])
        code, cases = attempts[min(attempt, len(attempts) - 1)]
        junit(output, cases)
        return code, f"{mode} output"

    def cleanup(self):
        self.cleaned = True


GOOD_RUNS = {
    ("base", False): [(0, {"old": "passed"})],
    ("new", False): [(1, {"distinct": "failed"})],
    ("base", True): [(0, {"old": "passed"})],
    ("new", True): [(0, {"distinct": "passed"})],
}


class MechanicalGateTests(GateFixture):
    def run_gate(self, script, **kwargs):
        runner = FakeRunner(script, **kwargs)
        result = mechanical_gate(self.c, runner=runner, repeats=3)
        self.assertTrue(runner.cleaned)
        return result

    def test_contract_met(self) -> None:
        result = self.run_gate(GOOD_RUNS)
        self.assertEqual(result.status, "PASS", self.findings(result))

    def test_new_passing_without_solution_blocks(self) -> None:
        runner = FakeRunner({**GOOD_RUNS, ("new", False): [(0, {"distinct": "passed"})]})
        with patch.object(runner, "run", wraps=runner.run) as run:
            result = mechanical_gate(self.c, runner=runner, repeats=3)
        self.assertIn("new without solution exited 0", self.findings(result))
        self.assertEqual(run.call_count, 4)

    def test_pass_exit_with_failed_junit_report_blocks(self) -> None:
        result = self.run_gate({**GOOD_RUNS, ("new", True): [(0, {"distinct": "failed"})]})
        self.assertIn("exited 0 without a passing test suite", self.findings(result))

    def test_test_timeout_is_resumable_and_skips_repeats(self) -> None:
        result = self.run_gate({**GOOD_RUNS, ("new", False): [(124, {"distinct": "failed"})]})
        self.assertTrue(result.infrastructure_error)
        self.assertIn("did not complete (exit 124)", self.findings(result))
        self.assertNotIn("#2:", result.log)

    def test_flaky_test_blocks(self) -> None:
        flaky = [(0, {"distinct": "passed"}), (1, {"distinct": "failed"})]
        result = self.run_gate({**GOOD_RUNS, ("new", True): flaky})
        self.assertIn("Flaky: new with solution", self.findings(result))
        self.assertIn("q::distinct", self.findings(result) + result.findings[0].evidence)

    def test_build_failure_blocks(self) -> None:
        result = self.run_gate(GOOD_RUNS, build_exit=1)
        self.assertIn("does not build", self.findings(result))

    def test_harness_failure_without_failed_test_is_flagged(self) -> None:
        result = self.run_gate({**GOOD_RUNS, ("new", False): [(2, {"distinct": "passed"})]})
        self.assertIn("no test is marked failed", self.findings(result))

    def test_docker_missing_is_skip(self) -> None:
        with patch("contribute.gates.docker_cli_available", return_value=False):
            result = mechanical_gate(self.c)
        self.assertEqual(result.status, "SKIP")

    def test_missing_xml_cannot_reuse_a_previous_runs_report(self) -> None:
        self.assertEqual(self.run_gate(GOOD_RUNS).status, "PASS")

        class MissingReport(FakeRunner):
            def run(self, mode, *, with_solution, output):
                if mode == "new" and not with_solution:
                    return 1, "runner failed before writing junit"
                return super().run(mode, with_solution=with_solution, output=output)

        result = mechanical_gate(self.c, runner=MissingReport(GOOD_RUNS))
        self.assertIn("wrote no valid JUnit XML", self.findings(result))


class RunnerCommandTests(GateFixture):
    def test_patches_applied_inside_container_offline(self) -> None:
        calls = []
        runner = PatchedImageRunner(self.c, run_cmd=lambda argv, **kw: (calls.append(argv), (0, ""))[1])
        runner.run("new", with_solution=True, output=Path(self.tmp.name) / "out" / "new.xml")
        argv = calls[0]
        self.assertEqual(argv[argv.index("--network") + 1], "none")
        script = argv[-1]
        self.assertIn("/patches/test.patch", script)
        self.assertIn("/patches/solution.patch", script)
        self.assertTrue(script.endswith("new"))
        self.assertNotIn(f"{self.c.repo_dir}:/app", " ".join(argv))  # repo never mounted over /app

    def test_every_run_is_a_fresh_container_without_cache_volumes(self) -> None:
        calls = []
        runner = PatchedImageRunner(self.c, run_cmd=lambda argv, **kw: (calls.append(argv), (0, ""))[1])
        out = Path(self.tmp.name) / "out"
        runner.run("base", with_solution=False, output=out / "1.xml")
        runner.run("base", with_solution=False, output=out / "2.xml")
        self.assertTrue(all("--rm" in argv for argv in calls))
        names = {argv[argv.index("--name") + 1] for argv in calls}
        self.assertEqual(len(names), 2)  # safe to run side by side
        # A volume over /app/target would hide a TypeScript/Python repo's own target/.
        self.assertFalse(any(a.endswith(":/app/target") for argv in calls for a in argv))
        runner.had_image = True
        runner.cleanup()
        self.assertEqual(len(calls), 2)  # nothing to remove

    def test_gate_runs_in_parallel(self) -> None:
        import threading

        active, peak, lock = [0], [0], threading.Lock()
        release = threading.Event()

        class SlowRunner(FakeRunner):
            def run(self, mode, *, with_solution, output):
                with lock:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                    if active[0] >= 4:
                        release.set()
                release.wait(timeout=2)
                try:
                    return super().run(mode, with_solution=with_solution, output=output)
                finally:
                    with lock:
                        active[0] -= 1

        result = mechanical_gate(self.c, runner=SlowRunner(GOOD_RUNS), repeats=3, parallel=4)
        self.assertEqual(result.status, "PASS", self.findings(result))
        self.assertEqual(peak[0], 4)

    def test_timeout_removes_the_container(self) -> None:
        calls = []

        def runner_cmd(argv, **kw):
            calls.append(argv)
            return (124, "timed out") if argv[1] == "run" else (0, "")

        runner = PatchedImageRunner(self.c, run_cmd=runner_cmd)
        runner.run("base", with_solution=False, output=Path(self.tmp.name) / "out" / "base.xml")
        name = calls[0][calls[0].index("--name") + 1]
        self.assertEqual(calls[1], ["docker", "rm", "-f", name])


class FakeDocker:
    """run_cmd stand-in: remembers argv and answers `docker image inspect`."""

    def __init__(self, label: str | None = None) -> None:
        self.label = label  # None = no image
        self.calls: list[list[str]] = []
        self.slot_free_during_build: bool | None = None

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            if self.label is None:
                return 1, "Error: No such image"
            return 0, f"{' '.join(argv)} → exit 0\n{self.label}"
        if argv[:2] == ["docker", "build"]:
            # Probe the semaphore without blocking: a held slot means serialized.
            free = BUILD_SLOTS.acquire(blocking=False)
            if free:
                BUILD_SLOTS.release()
            self.slot_free_during_build = free
        return 0, ""

    def ran(self, *prefix: str) -> list[list[str]]:
        return [a for a in self.calls if a[: len(prefix)] == list(prefix)]


class ImageReuseTests(GateFixture):
    def test_gate_shares_the_workspace_image(self) -> None:
        self.assertEqual(PatchedImageRunner(self.c).tag, Workspace(self.c).dev_tag)
        self.assertEqual(image_tag(self.c), Workspace(self.c).dev_tag)

    def test_build_is_labelled_amd64_and_serialized(self) -> None:
        docker = FakeDocker()
        PatchedImageRunner(self.c, run_cmd=docker).build()
        argv = docker.ran("docker", "build")[0]
        self.assertEqual(argv[argv.index("--platform") + 1], "linux/amd64")
        self.assertIn(f"contrib.dockerfile={dockerfile_digest(self.c)}", argv)
        self.assertFalse(docker.slot_free_during_build)
        self.assertEqual(docker.ran("docker", "builder", "prune"), [])
        self.assertEqual(docker.ran("docker", "image", "prune"), [])

    def test_gate_keeps_an_image_the_workspace_already_had(self) -> None:
        docker = FakeDocker(label="whatever")
        runner = PatchedImageRunner(self.c, run_cmd=docker)
        runner.build()
        runner.cleanup()
        self.assertEqual(docker.ran("docker", "rmi"), [])

    def test_gate_keeps_an_image_it_just_built(self) -> None:
        docker = FakeDocker()
        runner = PatchedImageRunner(self.c, run_cmd=docker)
        code, _out = runner.build()
        runner.cleanup()
        self.assertEqual(code, 0)
        self.assertEqual(docker.ran("docker", "rmi"), [])

    def test_runner_skips_a_build_it_already_has(self) -> None:
        docker = FakeDocker(label=dockerfile_digest(self.c))
        code, out = PatchedImageRunner(self.c, run_cmd=docker).build()
        self.assertEqual(code, 0)
        self.assertIn("reused", out)
        self.assertEqual(docker.ran("docker", "build"), [])

    def test_build_image_skips_a_build_it_already_has(self) -> None:
        docker = FakeDocker(label=dockerfile_digest(self.c))
        out = Workspace(self.c, run_cmd=docker).build_image()
        self.assertTrue(out.startswith("docker build exit 0"))
        self.assertEqual(docker.ran("docker", "build"), [])

    def test_build_uses_the_clean_commit_and_leaves_the_clone_alone(self) -> None:
        repo = self.c.repo_dir
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
        (repo / "kept.txt").write_text("tracked\n", encoding="utf-8")
        ignore = repo / ".dockerignore"
        ignore.write_text("*.log\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
            cwd=repo, check=True, capture_output=True,
        )
        (repo / "dirty.txt").write_text("not in the image\n", encoding="utf-8")
        seen: dict[str, object] = {}

        def run_cmd(argv, **kw):
            if argv[:2] == ["docker", "build"]:
                context = Path(argv[-1])
                seen["context"] = context
                seen["kept"] = (context / "kept.txt").is_file()
                seen["dirty"] = (context / "dirty.txt").exists()
                seen["ignore"] = (context / ".dockerignore").read_text(encoding="utf-8")
            return 0, ""

        docker_build(run_cmd, self.c, "contrib-dev-test", timeout=30)
        self.assertNotEqual(Path(seen["context"]).resolve(), repo.resolve())
        self.assertTrue(seen["kept"])
        self.assertFalse(seen["dirty"])
        self.assertIn(".git", seen["ignore"])
        self.assertEqual(ignore.read_text(encoding="utf-8"), "*.log\n")
        self.assertTrue((repo / "dirty.txt").is_file())

    def test_non_git_context_is_the_repo(self) -> None:
        self.c.repo_dir.mkdir(parents=True)
        seen: dict[str, str] = {}

        def run_cmd(argv, **kw):
            if argv[:2] == ["docker", "build"]:
                seen["context"] = argv[-1]
            return 0, ""

        docker_build(run_cmd, self.c, "contrib-dev-test", timeout=30)
        self.assertEqual(Path(seen["context"]), self.c.repo_dir)
        self.assertFalse((self.c.repo_dir / ".dockerignore").exists())

    def test_label_ignores_a_warning_after_the_digest(self) -> None:
        def run_cmd(argv, **kw):
            return 0, "docker image inspect tag → exit 0\nabc123\nWARNING credential helper\n"

        exists, label = inspect_built_image(run_cmd, "tag")
        self.assertTrue(exists)
        self.assertEqual(label, "abc123")

    def test_missing_label_is_an_image_that_cannot_be_reused(self) -> None:
        def run_cmd(argv, **kw):
            return 0, "docker image inspect tag → exit 0\n<no value>\n"

        exists, label = inspect_built_image(run_cmd, "tag")
        self.assertTrue(exists)
        self.assertIsNone(label)

    def test_ensure_image_reuses_same_dockerfile(self) -> None:
        docker = FakeDocker(label=dockerfile_digest(self.c))
        out = Workspace(self.c, run_cmd=docker).ensure_image()
        self.assertTrue(out.startswith("docker build exit 0"))
        self.assertEqual(docker.ran("docker", "build"), [])

    def test_ensure_image_rebuilds_on_changed_or_missing_image(self) -> None:
        for label in ("stale-digest", "", None):
            docker = FakeDocker(label=label)
            Workspace(self.c, run_cmd=docker).ensure_image()
            self.assertEqual(len(docker.ran("docker", "build")), 1, label)


class JunitTests(unittest.TestCase):
    def test_bad_xml_is_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.xml"
            path.write_text("not xml")
            self.assertIsNone(junit_outcomes(path))
            self.assertIsNone(junit_outcomes(Path(tmp) / "missing.xml"))

    def test_strip_ansi(self) -> None:
        text = "\x1b[31m\x1b[1mCaused by: Error\x1b[22m: no jsdom\x1b[39m \x1b]8;;http://x\x07link\x1b]8;;\x07"
        self.assertEqual(strip_ansi(text), "Caused by: Error: no jsdom link")

    def test_problem_names_ansi_codes_in_the_report(self) -> None:
        # mocha's xunit reporter escapes ESC as &#x1B;, which XML 1.0 forbids.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.xml"
            path.write_text('<testsuite><testcase name="a"><failure>&#x1B;[31mboom</failure></testcase></testsuite>')
            self.assertIsNone(junit_outcomes(path))
            problem, fix = junit_problem(path)
            self.assertIn("control characters", problem)
            self.assertIn("NO_COLOR=1", fix)
            path.write_text('<testsuite><testcase name="a"><failure>tab&#x9;ok</failure>')
            self.assertIn("not well-formed", junit_problem(path)[0])
            self.assertEqual(junit_problem(Path(tmp) / "missing.xml")[0], "no file at --output_path")

    def test_gates_passed(self) -> None:
        self.assertTrue(gates_passed([]))


class ClassificationTests(GateFixture):
    def test_docker_run_failing_to_start_is_infrastructure(self) -> None:
        from contribute.gates import docker_infrastructure_error

        self.assertTrue(docker_infrastructure_error(125, "Error response from daemon: OCI runtime create failed"))
        self.assertTrue(docker_infrastructure_error(1, "write /var/lib: no space left on device"))
        self.assertFalse(docker_infrastructure_error(1, "FAILED tests/test_x.py::test_a"))
        self.assertFalse(docker_infrastructure_error(0, ""))

    def repo(self, ignore: str = "") -> None:
        repo = self.c.repo_dir
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        if ignore:
            (repo / ".gitignore").write_text(ignore)

    def generated(self, path: str) -> bool:
        self.write({"solution.patch": make_patch({path: "export const x = 1"})})
        return "Generated files or lockfiles in solution.patch" in self.findings(patches_gate(self.c))

    def test_source_directories_named_like_build_output_are_allowed(self) -> None:
        self.repo(ignore="/dist/\nnode_modules/\n")
        for path in ("packages/next/src/build/index.ts", "src/vendor/x.py", "crates/target/spec.rs"):
            self.assertFalse(self.generated(path), path)

    def test_build_output_the_repo_ignores_is_still_refused(self) -> None:
        self.repo(ignore="dist/\n/build/\n")
        for path in ("dist/bundle.js", "packages/a/dist/index.js", "build/out.js"):
            self.assertTrue(self.generated(path), path)

    def test_lockfiles_and_installed_packages_are_refused_wherever_they_are(self) -> None:
        self.repo()
        for path in ("pnpm-lock.yaml", "apps/web/package-lock.json", "node_modules/x/index.js",
                     "pkg/__pycache__/a.pyc"):
            self.assertTrue(self.generated(path), path)

    def test_without_a_clone_the_directory_rule_stays_strict(self) -> None:
        self.assertTrue(self.generated("src/build/index.ts"))


if __name__ == "__main__":
    unittest.main()
