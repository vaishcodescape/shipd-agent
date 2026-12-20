# One review cycle with the browser, Shipd, the LLM and Docker stubbed: what
# is counted, what is cleaned up, and when the Shipd clock is stopped.

from __future__ import annotations

import subprocess
import sys
from contextlib import ExitStack, contextmanager
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import workflow.submit as submit_module
from auth import auth
from stats import session_stats, watch_batch
from workflow import orchestrator
from workflow import review as review_module

REVIEW_URL = "https://shipd.example/quests/olympus/challenges/abc"
APPROVED = {"decision": "approve", "review_complete": True, "recommendation_summary": "ok"}
PACKAGE_ROOT = Path(orchestrator.__file__).resolve().parents[1]


@contextmanager
def stubbed_cycle(tmp: Path, *, review_agent, submit_review=None, clone=None):
    """Patch every outside effect of run_workflow and record the calls."""
    calls = {"clock_out": [], "cleanup": [], "submit": 0, "returned_to": []}

    @contextmanager
    def browser(**_kwargs):
        yield SimpleNamespace(
            page=SimpleNamespace(url=REVIEW_URL),
            context=SimpleNamespace(storage_state=lambda path=None: {}),
        )

    def clock_out(_page, message="", *, quest="olympus"):
        calls["clock_out"].append(message)
        return True

    def submit(page, review, **kwargs):
        calls["submit"] += 1
        return submit_review(page, review, **kwargs)

    replacements = {
        "managed_browser": browser,
        "ensure_signed_in": lambda *a, **k: None,
        "wait_for_time_logs": lambda *a, **k: None,
        "clock_in": lambda *a, **k: None,
        "return_to_reviews": lambda _page, quest: calls["returned_to"].append(quest),
        "reserve_and_open_review": lambda *a, **k: None,
        "goto_page": lambda *a, **k: None,
        "extract_setup_script": lambda *a, **k: "git clone https://example.org/x.git widget",
        "clone_submission_locally": clone or (lambda *a, **k: tmp / "widget"),
        "snapshot_docker_state": lambda: None,
        "cleanup_submission_artifacts": lambda path, **_k: calls["cleanup"].append(path),
        "run_review_agent": review_agent,
        "save_review_bundle": lambda *a, **k: tmp / "pending-submit.json",
        "clock_out": clock_out,
        "set_activity_log_file": lambda *_a: None,
        "get_review_config": lambda: SimpleNamespace(
            llm_provider="stub", review_model="stub", review_explore_model="stub", review_phase0="off",
        ),
    }
    with ExitStack() as stack:
        stack.enter_context(patch.object(session_stats, "STATS_PATH", tmp / "stats.json"))
        stack.enter_context(patch.object(watch_batch, "BATCH_PATH", tmp / "batch.json"))
        for name, replacement in replacements.items():
            stack.enter_context(patch.object(orchestrator, name, replacement))
        if submit_review is not None:
            stack.enter_context(patch.object(submit_module, "submit_review", submit))
        session_stats.reset_session()
        yield calls


def run_cycle(tmp: Path, **overrides):
    options = dict(review=True, submit=False, cleanup=True, clock_out_on_exit=True,
                   auth_state_path=tmp / "auth.json", clone_dir=tmp)
    return orchestrator.run_workflow(**{**options, **overrides})


def test_confirmed_submit_counts_the_review_once(tmp_path):
    with stubbed_cycle(tmp_path, review_agent=lambda **_k: dict(APPROVED),
                       submit_review=lambda *a, **k: True) as calls:
        run_cycle(tmp_path, submit=True)
        assert calls["submit"] == 1
        assert session_stats.get_summary() == {
            "approved": 1, "request_changes": 0, "rejected": 0, "failed": 0, "total_completed": 1,
        }
        assert calls["clock_out"] == ["Reviewed 1 olympus submissions, 0 changes requested, 1 approved."]


@pytest.mark.parametrize("outcome", ["unconfirmed", "raises"])
def test_failed_submit_is_an_error_and_never_counted_as_a_review(tmp_path, outcome):
    def submit_review(*_a, **_k):
        if outcome == "raises":
            raise RuntimeError("Submit Review button never became enabled")
        return False

    with stubbed_cycle(tmp_path, review_agent=lambda **_k: dict(APPROVED), submit_review=submit_review) as calls:
        with pytest.raises(RuntimeError, match="not confirmed|never became enabled"):
            run_cycle(tmp_path, submit=True)
        summary = session_stats.get_summary()
        assert (summary["approved"], summary["total_completed"]) == (0, 0)
        # The Shipd clock is stopped, and the note claims no finished review.
        assert calls["clock_out"] == [""]
        assert calls["cleanup"] == [tmp_path / "widget"]


def test_review_without_submit_is_counted_and_nothing_is_posted(tmp_path):
    with stubbed_cycle(tmp_path, review_agent=lambda **_k: dict(APPROVED),
                       submit_review=lambda *a, **k: True) as calls:
        run_cycle(tmp_path, submit=False)
        assert calls["submit"] == 0
        assert session_stats.get_summary()["approved"] == 1


def test_failed_review_still_stops_the_clock(tmp_path):
    def failing_agent(**_kwargs):
        raise RuntimeError("provider overloaded")

    with stubbed_cycle(tmp_path, review_agent=failing_agent) as calls:
        with pytest.raises(orchestrator.ReviewAgentError):
            run_cycle(tmp_path)
        assert calls["clock_out"] == [""]
        assert session_stats.get_summary()["failed"] == 1


def test_quick_setup_failure_removes_the_partial_clone(tmp_path):
    (tmp_path / "widget").mkdir()
    (tmp_path / "outside").mkdir()

    def failing_clone(*_a, **_k):
        raise subprocess.CalledProcessError(1, "bash")

    with stubbed_cycle(tmp_path, review_agent=lambda **_k: dict(APPROVED), clone=failing_clone) as calls:
        with pytest.raises(subprocess.CalledProcessError):
            run_cycle(tmp_path)
        assert calls["cleanup"] == [tmp_path / "widget"]
        calls["cleanup"].clear()
        with pytest.raises(subprocess.CalledProcessError):
            run_cycle(tmp_path, cleanup=False)
        assert calls["cleanup"] == []


def test_mars_run_returns_to_the_mars_deck(tmp_path):
    with stubbed_cycle(tmp_path, review_agent=lambda **_k: dict(APPROVED)) as calls:
        run_cycle(tmp_path, quest="mars")
        assert calls["returned_to"] == ["mars"]
    from workflow.time_logs import reviews_url

    assert reviews_url("mars") == "https://shipd.ai/quests/mars/reviews"


def test_paused_batch_stops_the_clock_and_keeps_its_counters(tmp_path):
    watcher = SimpleNamespace(requested=False, install=lambda: None, restore=lambda: None)
    watcher.sleep = lambda _seconds: setattr(watcher, "requested", True)
    with (
        patch.object(watch_batch, "BATCH_PATH", tmp_path / "batch.json"),
        patch.object(session_stats, "STATS_PATH", tmp_path / "stats.json"),
        patch.object(orchestrator, "ShutdownWatcher", lambda: watcher),
        patch.object(orchestrator, "run_workflow", return_value=None),
        patch.object(orchestrator, "run_clock_out") as clock_out,
    ):
        session_stats.reset_session()
        orchestrator.run_watch_loop(
            quest="olympus", config=None, headless=True, auth_state_path=tmp_path / "auth.json",
            clone_dir=tmp_path, clone=True, review=False, submit=False, cleanup=False,
            interval_sec=1, cooldown_every=0, cooldown_sec=0, max_runs=5, log_file=None,
        )
        clock_out.assert_called_once()
        assert watch_batch.get_active_batch()["completed_runs"] == 1
        # A single run in between must not wipe the paused batch's counters.
        assert not orchestrator._should_reset_session(watch=False, fresh=False)
        assert orchestrator._should_reset_session(watch=False, fresh=True)
    # The patched path is honoured: nothing was written to the real batch file.
    assert (tmp_path / "batch.json").is_file()


@pytest.mark.parametrize("content", ["null", "[]", '{"version": "x"}', '{"version": 1, "max_runs": null}'])
def test_batch_file_of_the_wrong_shape_reads_as_no_batch(tmp_path, content):
    path = tmp_path / "batch.json"
    path.write_text(content)
    assert watch_batch.load_batch(path) is None


def test_stats_file_of_the_wrong_shape_does_not_break_recording(tmp_path):
    path = tmp_path / "stats.json"
    path.write_text('{"counts": null, "reviews": {}, "per_quest": []}')
    with patch.object(session_stats, "STATS_PATH", path):
        session_stats.record_failure()
        assert session_stats.get_summary()["failed"] == 1


@pytest.mark.parametrize("module", ["workflow.review", "workflow.time_logs", "workflow.submit_from_json",
                                    "workflow.cleanup", "review.agent"])
def test_separate_step_modules_start_the_way_the_launcher_runs_them(module):
    result = subprocess.run(
        [sys.executable, "-m", module, "--help"], cwd=PACKAGE_ROOT, capture_output=True, text=True, timeout=120,
        env={"PYTHONPATH": str(PACKAGE_ROOT), "PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr[-800:]
    launcher = (PACKAGE_ROOT.parent / "scripts" / "shipd.sh").read_text()
    assert f"-m {module}" in launcher


def test_quick_setup_cannot_prompt_or_run_for_ever(tmp_path, monkeypatch):
    monkeypatch.setenv("QUICK_SETUP_TIMEOUT_SEC", "1")
    # Reads stdin (closed: returns at once), then outlives the limit.
    with pytest.raises(RuntimeError, match="did not finish in 1s"):
        review_module.clone_submission_locally("read answer; sleep 30", clone_dir=tmp_path)
    monkeypatch.setenv("QUICK_SETUP_TIMEOUT_SEC", "not-a-number")
    assert review_module.quick_setup_timeout_sec() == review_module.DEFAULT_QUICK_SETUP_TIMEOUT_SEC
    script = 'test "$GIT_TERMINAL_PROMPT" = 0 && mkdir widget && git clone https://example.org/x.git widget 2>/dev/null; true'
    monkeypatch.delenv("QUICK_SETUP_TIMEOUT_SEC")
    assert review_module.clone_submission_locally(script, clone_dir=tmp_path) == tmp_path / "widget"


def otp_mail(*, subject: str, html: str, date: str = "Sun, 20 Dec 2026 10:00:00 +0000") -> EmailMessage:
    message = EmailMessage()
    message["From"] = "Shipd <notifications@shipd.ai>"
    message["Subject"] = subject
    message["Date"] = date
    message.set_content(html, subtype="html")
    return message


def test_otp_fallback_reads_visible_text_not_markup():
    html = '<html><head><style>p{color:#111827}</style></head><body><p style="color:#374151">Use 482913 to sign in.</p></body></html>'
    sender = auth.DEFAULT_OTP_SENDER
    assert auth.extract_otp_from_message(otp_mail(subject="Sign in to Shipd", html=html), otp_sender=sender) == "482913"
    numbered = otp_mail(subject="Sign-in request 100234", html="<p>Use 482913 to sign in.</p>")
    assert auth.extract_otp_from_message(numbered, otp_sender=sender) == "482913"
    labelled = otp_mail(subject="482913 is your verification code", html="<p>Request 100234</p>")
    assert auth.extract_otp_from_message(labelled, otp_sender=sender) == "482913"
    assert auth.extract_otp_from_message(otp_mail(subject="Hello", html="<p style='color:#111827'>Hi</p>"), otp_sender=sender) is None


def test_mail_date_without_an_offset_is_read_as_utc():
    aware = auth._message_received_epoch(otp_mail(subject="s", html="x"))
    naive = auth._message_received_epoch(otp_mail(subject="s", html="x", date="Sun, 20 Dec 2026 10:00:00 -0000"))
    assert naive == aware


def test_missing_credential_module_means_no_stored_password():
    with patch.dict(sys.modules, {"review.credentials": None}):
        assert auth.stored_imap_password() == ""
