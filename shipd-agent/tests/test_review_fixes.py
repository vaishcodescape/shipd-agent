# Regression tests for reviewer faults found in an audit of the review package:
# a review thrown away at the token cap, crashes on tool and subprocess edge
# cases, harness rules that fired on correct submissions, and verdicts whose
# reason never reached the author.

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from review import docker_tests, graph, review_bundles
from review.config import get_review_config
from review.deep import ReviewBudget, ReviewBudgetExceeded
from review.docker_tests import DockerLayout, plan_docker_build, run_test_sh_in_docker
from review.feedback_format import format_compact_author_note
from review.harness_checks import evaluate_dockerfile, evaluate_test_harness
from review.prompt_checks import style_findings
from review.review_phases import run_phase0_tests
from review.schemas import BandRating, BandRatings, Finding, PhaseResult, ReviewResult
from review.tools import make_review_tools

OLYMPUS_DOCKERFILE = (
    "FROM public.ecr.aws/d3j8x8q7/olympus-base-python:latest\n"
    "WORKDIR /app\n"
    "RUN pip install pytest==8.3.4 pytest-cov==5.0.0\n"
    "COPY . .\n"
    'CMD ["/bin/bash"]\n'
)
TEST_SH = (
    "#!/bin/bash\n"
    "# dependencies come from pip install in the Dockerfile\n"
    "rm -rf .pytest_cache 2>/dev/null\n"
    'case "$3" in\n'
    '  base) python -X dev -m pytest tests --junitxml="$2" ;;\n'
    '  new) pytest tests/test_feature.py --junitxml="$2" ;;\n'
    "esac\n"
)


def _titles(findings: list[Finding]) -> list[str]:
    return [finding.finding for finding in findings]


def _harness(test_sh: str = "", *, paths: tuple[str, ...] = ()) -> list[str]:
    patch_text = "".join(f"+++ b/{path}\n+x = 1\n" for path in paths)
    return _titles(evaluate_test_harness(test_sh, executable=True, test_patch=patch_text, solution_patch=""))


# --- Budget ---------------------------------------------------------------


def test_token_cap_stops_exploring_but_not_the_final_score():
    budget = ReviewBudget(explore_calls=5, recheck_calls=2, max_tokens=100)
    budget.tokens = 250
    with pytest.raises(ReviewBudgetExceeded):
        budget.callback().on_chat_model_start({}, [], run_id="explore")
    with pytest.raises(ReviewBudgetExceeded):
        budget.callback(recheck=True).on_chat_model_start({}, [], run_id="recheck")

    budget.callback(finalize=True).on_chat_model_start({}, [], run_id="final")
    assert budget.snapshot()["model_calls"] == 1


def test_final_score_still_respects_the_call_limit():
    budget = ReviewBudget(explore_calls=1, recheck_calls=0, max_tokens=0)
    final = budget.callback(finalize=True)
    for run_id in ("a", "b", "c"):
        final.on_chat_model_start({}, [], run_id=run_id)
    with pytest.raises(ReviewBudgetExceeded):
        final.on_chat_model_start({}, [], run_id="d")


# --- Tools and subprocess output -------------------------------------------


def test_listing_a_path_outside_the_repo_is_a_tool_error(tmp_path):
    (tmp_path / "pkg").mkdir()
    tools = {tool.name: tool for tool in make_review_tools(tmp_path, quest="olympus", config=get_review_config())}
    answer = tools["list_directory"].invoke({"path": "../.."})
    assert answer.startswith("Error:")


def test_command_output_that_is_not_utf8_does_not_crash():
    code, output = docker_tests._default_run_cmd(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'caf\\xe9 \\xff ok')"], timeout=60,
    )
    assert code == 0
    assert "ok" in output


def test_a_failed_bundle_write_keeps_the_previous_bundle(tmp_path):
    path = tmp_path / "pending-submit.json"
    review_bundles._write_json(path, {"decision": "approve"})
    with patch("review.review_bundles.os.replace", side_effect=OSError("disk full")), pytest.raises(OSError):
        review_bundles._write_json(path, {"decision": "request_changes"})
    assert '"approve"' in path.read_text(encoding="utf-8")

    review_bundles._write_json(path, {"decision": "reject"})
    assert '"reject"' in path.read_text(encoding="utf-8")
    assert [item.name for item in tmp_path.iterdir()] == ["pending-submit.json"]


# --- Settings --------------------------------------------------------------


def test_blank_numeric_setting_uses_the_default(monkeypatch):
    monkeypatch.setenv("REVIEW_MAX_TOTAL_TOKENS", "")
    monkeypatch.setenv("REVIEW_LLM_TIMEOUT_S", "  ")
    config = get_review_config()
    assert config.review_max_total_tokens == 200000
    assert config.llm_timeout_s > 0


def test_bad_numeric_setting_names_the_variable(monkeypatch):
    monkeypatch.setenv("REVIEW_MAX_TOOL_STEPS", "600  (legacy)")
    with pytest.raises(ValueError, match="REVIEW_MAX_TOOL_STEPS"):
        get_review_config()


def test_env_example_has_no_value_with_a_trailing_note():
    example = Path(__file__).resolve().parents[2] / ".env.example"
    for line in example.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.lstrip("# ").partition("=")
        if separator and name.isupper() and "_" in name:
            assert "  (" not in value, line


# --- Dockerfile and test.sh rules ------------------------------------------


def test_shipd_olympus_base_image_is_accepted():
    assert _titles(evaluate_dockerfile(OLYMPUS_DOCKERFILE)) == []


def test_other_images_still_need_a_pinned_tag_and_the_model_user():
    titles = _titles(evaluate_dockerfile(OLYMPUS_DOCKERFILE.replace(
        "public.ecr.aws/d3j8x8q7/olympus-base-python:latest", "python:latest")))
    assert "Dockerfile base image is not a pinned accepted image" in titles
    assert "Dockerfile does not run as model:1000" in titles


@pytest.mark.parametrize(("run", "runs_tests"), [
    ("RUN pip install pytest==8.3.4 pytest-cov==5.0.0", False),
    ("RUN npm install --save-dev jest@29.7.0", False),
    ("RUN pip install pytest==8.3.4 && python -m pytest -q", True),
    ("RUN CI=1 npm test", True),
    ("RUN go mod download && go test ./...", True),
    ("RUN ./test.sh --output_path /tmp/out.xml base", True),
])
def test_installing_a_test_runner_is_not_running_the_tests(run, runs_tests):
    dockerfile = OLYMPUS_DOCKERFILE.replace("RUN pip install pytest==8.3.4 pytest-cov==5.0.0", run)
    assert ("Dockerfile runs tests during the build" in _titles(evaluate_dockerfile(dockerfile))) is runs_tests


def test_ordinary_test_sh_has_no_findings():
    # A comment that mentions installs, stderr dropped on a cleanup line, and
    # the interpreter's -X option are none of the things the rules look for.
    assert _harness(TEST_SH) == []


def test_fail_fast_and_hidden_stderr_are_still_caught_on_the_test_command():
    script = TEST_SH.replace("pytest tests/test_feature.py", "pytest -x tests/test_feature.py 2>/dev/null")
    titles = _harness(script)
    assert "Tests use a fail-fast flag" in titles
    assert "Tests hide failure diagnostics" in titles
    assert "test.sh installs packages" in _harness(TEST_SH + "pip install requests\n")


@pytest.mark.parametrize("path", [
    "tests/conftest.py",
    "tests/__init__.py",
    "tests/fixtures/sample_spec.json",
    "tests/helpers/builders.py",
    "tests/test_nested_labels_f62394.py",
    "test/unit/query-builder.spec.ts",
    "test/functional/my-feature.test.ts",
    "pkg/router/router_test.go",
    "src/test/java/app/RouterTests.java",
    "docs/latest.md",
])
def test_support_files_and_usual_test_names_are_not_flagged(path):
    assert "Test file name is not predictable" not in _harness(paths=(path,))


def test_an_oddly_named_test_module_is_still_flagged():
    assert "Test file name is not predictable" in _harness(paths=("tests/odd_case.py",))


def test_blank_line_rule_needs_four_blank_lines():
    title = "Task prompt has four or more blank lines in a row"
    assert title not in _titles(style_findings("First.\n\n\n\nSecond.\n", source="prompt"))
    assert title in _titles(style_findings("First.\n\n\n\n\nSecond.\n", source="prompt"))


# --- Docker ----------------------------------------------------------------


def _layout() -> DockerLayout:
    return DockerLayout(kind="dockerfile", dockerfile_rel="Dockerfile", compose_rel=None,
                        context_dir=Path("."), workdir="/app")


def test_olympus_base_builds_for_amd64(tmp_path):
    (tmp_path / "Dockerfile").write_text(OLYMPUS_DOCKERFILE, encoding="utf-8")
    argv = plan_docker_build(_layout(), tmp_path, "tag")
    assert argv[:4] == ["docker", "build", "--platform", "linux/amd64"]

    (tmp_path / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    assert "--platform" not in plan_docker_build(_layout(), tmp_path, "tag")


def test_a_timed_out_container_is_removed(tmp_path):
    calls: list[list[str]] = []

    def run_cmd(args, *, cwd=None, timeout):
        calls.append(list(args))
        return (124, "timed out") if args[1] == "run" else (0, "")

    code, _ = run_test_sh_in_docker(
        _layout(), tmp_path, "shipd-review-x", test_sh_rel="test.sh", mode="new",
        host_output_path=tmp_path / "junit" / "new.xml", run_timeout=5, run_cmd=run_cmd,
    )
    assert code == 124
    run, cleanup = calls
    name = run[run.index("--name") + 1]
    assert name.startswith("shipd-review-x-new-")
    assert cleanup == ["docker", "rm", "-f", name]


def test_a_finished_run_removes_nothing(tmp_path):
    calls: list[list[str]] = []

    def run_cmd(args, *, cwd=None, timeout):
        calls.append(list(args))
        return 1, "1 failed"

    run_test_sh_in_docker(
        _layout(), tmp_path, "shipd-review-x", test_sh_rel="test.sh", mode="new",
        host_output_path=tmp_path / "junit" / "new.xml", run_cmd=run_cmd,
    )
    assert len(calls) == 1


# --- Phase 0 ---------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def submission(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    (tmp_path / "test.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tmp_path / "test.sh").chmod(0o755)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "base")
    (tmp_path / "test.patch").write_text(
        "--- /dev/null\n+++ b/tests_new.txt\n@@ -0,0 +1 @@\n+new test marker\n", encoding="utf-8",
    )
    return tmp_path


class _Runner:
    """base passes; `new` ends with the given exit code and output."""

    def __init__(self, new_code: int, new_output: str = "new output") -> None:
        self.new_code = new_code
        self.new_output = new_output

    def run_test_sh(self, test_sh_rel, mode, output_path, *, timeout):
        output_path.write_text('<?xml version="1.0"?><testsuite name="t" tests="1" failures="0"/>', encoding="utf-8")
        return (self.new_code, self.new_output) if mode == "new" else (0, "ok")


def _phase0(repo: Path, runner: _Runner) -> tuple[list[Finding], bool]:
    artifacts = {"test.sh": "test.sh", "test.patch": "test.patch", "solution.patch": None, "Dockerfile": None}
    _, findings, critical = run_phase0_tests(
        repo, artifacts=artifacts, timeout=30, test_runner=runner, flakiness_repeats=0,
    )
    return findings, critical


@pytest.mark.parametrize("code", [124, 127])
def test_a_new_run_that_never_ran_is_not_the_expected_failure(submission, code):
    findings, critical = _phase0(submission, _Runner(code, "test.sh new timed out"))
    assert critical
    assert any("did not run to completion" in finding.finding for finding in findings)


def test_a_new_run_that_fails_its_tests_is_the_expected_failure(submission):
    findings, critical = _phase0(submission, _Runner(1))
    assert not critical
    assert findings == []


def test_failure_evidence_keeps_the_end_of_the_output(submission):
    output = "collecting\n" + "." * 6000 + "\nFAILED tests/test_feature.py::test_it - AssertionError"
    findings, _ = _phase0(submission, _Runner(0, output))
    evidence = next(f.evidence for f in findings if "new PASS without solution" in f.finding)
    assert evidence.startswith("collecting")
    assert evidence.endswith("AssertionError")
    assert len(evidence) <= 2000


# --- Author note -----------------------------------------------------------


def _review(*, feedback: str, findings: list[Finding]) -> ReviewResult:
    band = BandRating(score=3, confidence="high", reasoning="Clear.")
    return ReviewResult(
        decision="approve",
        band_ratings=BandRatings(problem=band, tests=band, solution=band),
        phase_results={str(i): PhaseResult(status="PASS", summary="ok") for i in range(7)},
        findings=findings,
        recommendation_summary="Summary.",
        contributor_feedback=feedback,
    )


def test_a_guarded_approval_tells_the_author_why():
    finding = Finding(
        phase="3", severity="MAJOR", finding="Tests use a fail-fast flag",
        evidence="pytest -x", suggested_fix="Run the whole suite.",
    )
    guarded = graph._apply_rubric_guards(_review(feedback="Looks good.", findings=[finding]), {"quest": "olympus"})
    assert guarded.decision == "request_changes"
    assert "Changes requested:" in guarded.contributor_feedback
    assert "Tests use a fail-fast flag. Run the whole suite." in guarded.contributor_feedback


def test_a_reason_already_in_the_note_is_not_repeated():
    finding = Finding(phase="3", severity="MAJOR", finding="Tests use a fail-fast flag", evidence="pytest -x")
    feedback = "Tests use a fail-fast flag, please drop -x."
    guarded = graph._apply_rubric_guards(_review(feedback=feedback, findings=[finding]), {"quest": "olympus"})
    assert guarded.decision == "request_changes"
    assert guarded.contributor_feedback == feedback


def test_an_untouched_approval_keeps_its_note():
    minor = Finding(phase="3", severity="MINOR", finding="Naming nit", evidence="x")
    guarded = graph._apply_rubric_guards(_review(feedback="Looks good.", findings=[minor]), {"quest": "olympus"})
    assert guarded.decision == "approve"
    assert guarded.contributor_feedback == "Looks good."


def test_distinct_notes_on_different_bands_all_reach_the_author():
    note = format_compact_author_note({
        "contributor_feedback": (
            "Problem (2/3): Scope unclear for nested labels.\n"
            "Tests (2/3): Missing edge cases for nested labels.\n"
            "Solution (2/3): Does not handle nested labels.\n"
            "Tests (2/3): test.sh hides failures with --tb=no.\n"
            "Solution (2/3): Retry loop never backs off.\n"
        ),
        "band_ratings": {},
    })
    assert len(note.splitlines()) == 5


def test_a_repeated_note_is_still_dropped():
    note = format_compact_author_note({
        "contributor_feedback": (
            "Tests (2/3): Missing edge cases for nested labels.\n"
            "Tests (2/3): Missing edge cases for nested labels in groups.\n"
        ),
        "band_ratings": {},
    })
    assert len(note.splitlines()) == 1
