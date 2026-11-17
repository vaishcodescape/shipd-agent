# Regression tests for the review-agent audit fixes (rubric excerpt, finalize
# retry, client timeouts, finalize payload, tool output caps, credentials).

from __future__ import annotations

import json
import os
import re
import unittest
from unittest.mock import MagicMock, patch

from langchain_core.exceptions import OutputParserException
from pydantic import ValidationError

from review import graph as g
from review import llm
from review.config import get_review_config
from review.deep import ReviewBudgetExceeded
from review.schemas import ReviewResult


class RubricExcerptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = get_review_config().rubric_path
        self.excerpt = g._load_rubric_excerpt(self.path, max_chars=16_000)

    def test_phase_sections_and_decision_rules_survive(self) -> None:
        rubric = open(self.path, encoding="utf-8").read()
        headings = re.findall(r"(?m)^## (Phase [0-6] .*|Decision rules.*)$", rubric)
        self.assertEqual(len([h for h in headings if h.startswith("Phase")]), 7)
        for heading in headings:
            self.assertIn(f"## {heading}", self.excerpt)
        # Last line of the decision table and of Phase 6 prove nothing is cut.
        self.assertIn("### When uncertain", self.excerpt)
        self.assertNotIn("middle truncated", self.excerpt)

    def test_low_value_sections_dropped(self) -> None:
        for heading in ("## Inputs", "## Required output format", "## Execution notes"):
            self.assertNotIn(heading, self.excerpt)

    def test_small_budget_does_not_cut_phases(self) -> None:
        tiny = g._load_rubric_excerpt(self.path, max_chars=1_000)
        self.assertIn("## Phase 6", tiny)
        self.assertIn("## Decision rules", tiny)


def _validation_error() -> ValidationError:
    try:
        ReviewResult.model_validate({})
    except ValidationError as exc:
        return exc
    raise AssertionError("expected validation error")


class FinalizeRetryTests(unittest.TestCase):
    def _run(self, *outcomes):
        llm_mock = MagicMock()
        llm_mock.invoke.side_effect = list(outcomes)
        review, error = g._invoke_finalize(llm_mock, "sys", "human", callbacks=None)
        return llm_mock, review, error

    def test_none_is_failure_not_success(self) -> None:
        llm_mock, review, error = self._run(None)
        self.assertIsNone(review)
        self.assertIn("no structured", str(error))
        self.assertEqual(llm_mock.invoke.call_count, 1)

    def test_validation_error_retried_with_hint(self) -> None:
        ok = MagicMock()
        llm_mock, review, error = self._run(_validation_error(), ok)
        self.assertIs(review, ok)
        self.assertIsNone(error)
        second_human = llm_mock.invoke.call_args_list[1].args[0][1].content
        self.assertIn("Previous validation error", second_human)

    def test_parse_error_retried_once_then_fails(self) -> None:
        llm_mock, review, _ = self._run(OutputParserException("bad"), OutputParserException("bad"))
        self.assertIsNone(review)
        self.assertEqual(llm_mock.invoke.call_count, 2)

    def test_transport_and_budget_errors_not_retried(self) -> None:
        for exc in (RuntimeError("401 auth"), ConnectionError("net"), ReviewBudgetExceeded("cap")):
            llm_mock, review, error = self._run(exc, MagicMock())
            self.assertIsNone(review)
            self.assertIs(error, exc)
            self.assertEqual(llm_mock.invoke.call_count, 1, exc)

    def test_truncated_output_not_retried(self) -> None:
        exc = json.JSONDecodeError("EOF while parsing a string", "{", 1)
        llm_mock, review, _ = self._run(exc, MagicMock())
        self.assertIsNone(review)
        self.assertEqual(llm_mock.invoke.call_count, 1)


class FinalizeCachingTests(unittest.TestCase):
    def test_anthropic_system_prompt_gets_cache_breakpoint(self) -> None:
        cfg = get_review_config()
        blocks = g._cacheable_system("rubric", type(cfg)(**{**cfg.__dict__, "llm_provider": "anthropic"}))
        self.assertEqual(blocks[0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(blocks[0]["text"], "rubric")

    def test_other_providers_unchanged(self) -> None:
        cfg = get_review_config()
        other = type(cfg)(**{**cfg.__dict__, "llm_provider": "openai"})
        self.assertEqual(g._cacheable_system("rubric", other), "rubric")


class FinalizePayloadTests(unittest.TestCase):
    def test_notes_survive_while_other_context_is_trimmed(self) -> None:
        from review.evidence import fit_finalize_payload

        payload = {
            "review_evidence": {"phases": {}},
            "phase0_log": "p" * 5000, "agent_runs": "a" * 5000, "loc_analysis": "l" * 5000,
            "explore_notes": "FINAL NOTES",
        }
        data = json.loads(fit_finalize_payload(payload, 1500))
        self.assertEqual(data["explore_notes"], "FINAL NOTES")
        self.assertLess(len(data["phase0_log"]), 5000)

    def test_notes_trimmed_only_as_last_resort(self) -> None:
        from review.evidence import fit_finalize_payload

        payload = {"review_evidence": {}, "phase0_log": "p" * 100, "explore_notes": "n" * 5000}
        data = json.loads(fit_finalize_payload(payload, 800))
        self.assertEqual(data["phase0_log"], "")
        self.assertTrue(data["explore_notes"])

    def test_finalize_payload_has_no_duplicate_fields_and_notes_last(self) -> None:
        captured: dict = {}

        def fake_fit(payload: dict, max_chars: int) -> str:
            captured.update(payload)
            raise ValueError("stop")

        cfg = get_review_config()
        state = {"config": cfg, "quest": "olympus", "explore_notes": "N", "loc_info": {"a": 1},
                 "phase_results": {"0": {"status": "PASS", "summary": "ok"}}}
        with patch.object(g, "fit_finalize_payload", fake_fit), \
                patch.object(g, "llm_config_error", return_value=None):
            g.finalize_node(state)
        self.assertNotIn("phase0_result", captured)
        self.assertNotIn("loc_info", captured)
        self.assertEqual(list(captured)[-1], "explore_notes")


class ToolOutputTests(unittest.TestCase):
    def _tools(self, repo, **overrides):
        import dataclasses

        from review.tools import make_review_tools

        cfg = dataclasses.replace(get_review_config(), **overrides)
        return {t.name: t for t in make_review_tools(repo, quest="olympus", config=cfg)}

    def test_listing_skips_vendored_dirs_and_is_capped(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for name in ("node_modules", ".git", "vendor", "dist", "build", "src"):
                (repo / name).mkdir()
                (repo / name / "f.txt").write_text("x")
            for i in range(400):
                (repo / "src" / f"file_{i:04d}_{'x' * 40}.py").write_text("x")
            tools = self._tools(repo, review_tool_read_max_chars=2000)
            listing = tools["list_directory"].invoke({"path": ".", "max_depth": 3})
        for name in ("node_modules", "vendor", "dist", "build", ".git"):
            self.assertNotIn(f"{name}/", listing)
        self.assertIn("src/", listing)
        self.assertLessEqual(len(listing), 2000)
        self.assertIn("truncated", listing)

    def test_search_output_is_capped(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "a.txt").write_text("needle " + "y" * 190 + "\n" * 1 + "needle\n" * 60)
            tools = self._tools(repo, review_tool_read_max_chars=500)
            with patch("review.tools.subprocess.run", side_effect=FileNotFoundError):
                out = tools["search_repo"].invoke({"pattern": "needle"})
        self.assertLessEqual(len(out), 500)


class ConfigRenderedThresholdTests(unittest.TestCase):
    def test_finalize_preamble_uses_config_thresholds(self) -> None:
        import dataclasses

        cfg = dataclasses.replace(
            get_review_config(), max_prompt_words=777, min_unhinted_runs=6,
            max_solve_rate=0.4, nova_min_sequence_tokens=123_000, mars_min_loc=55,
        )
        text = g._load_rubric_excerpt(cfg.rubric_path, config=cfg)
        for expected in ("At most 777 words", "at least 6 finished unhinted", "at most 40%",
                         "above 123,000 tokens", "Mars minimum 55"):
            self.assertIn(expected, text)

    def test_user_prompt_uses_config_thresholds(self) -> None:
        from review.prompts import build_unified_review_user_prompt

        text = build_unified_review_user_prompt(
            quest="mars", repo_path="r", commit=None, phase0_log="", phase0_status="PASS",
            agent_runs="x", related_submissions="y", max_prompt_words=777,
            min_unhinted_runs=6, nova_min_sequence_tokens=123_000, max_cheat_rate=0.1,
        )
        for expected in ("at most 777 words", "at least 6 finished unhinted",
                         "123,000 tokens", "below 10%"):
            self.assertIn(expected, text)


class ClientLimitTests(unittest.TestCase):
    def _kwargs(self, provider: str, target: str, **overrides) -> dict:
        from tests.test_llm_factory import make_config

        cfg = make_config(provider, llm_timeout_s=42.0, llm_max_retries=1, **overrides)
        with patch(target) as chat:
            llm.make_chat_model(cfg, "explore")
        return chat.call_args.kwargs

    def test_every_provider_client_gets_timeout_and_retries(self) -> None:
        kw = self._kwargs("anthropic", "langchain_anthropic.ChatAnthropic")
        self.assertEqual((kw["timeout"], kw["max_retries"]), (42.0, 1))
        kw = self._kwargs("openai", "langchain_openai.ChatOpenAI")
        self.assertEqual((kw["timeout"], kw["max_retries"]), (42.0, 1))
        kw = self._kwargs("google", "langchain_google_genai.ChatGoogleGenerativeAI")
        self.assertEqual((kw["request_timeout"], kw["retries"]), (42.0, 1))

    def test_openai_compatible_gets_timeout_and_retries(self) -> None:
        from tests.test_llm_factory import make_config

        cfg = make_config("deepseek", llm_timeout_s=42.0, llm_max_retries=0)
        model = llm.make_chat_model(cfg, "explore")
        self.assertEqual(model.request_timeout, 42.0)
        self.assertEqual(model.max_retries, 0)

    def test_config_defaults_and_env(self) -> None:
        cfg = get_review_config()
        self.assertEqual((cfg.llm_timeout_s, cfg.llm_max_retries), (180.0, 2))
        env = {"REVIEW_LLM_TIMEOUT_S": "30", "REVIEW_LLM_MAX_RETRIES": "5"}
        with patch.dict(os.environ, env):
            cfg = get_review_config()
        self.assertEqual((cfg.llm_timeout_s, cfg.llm_max_retries), (30.0, 5))


if __name__ == "__main__":
    unittest.main()
