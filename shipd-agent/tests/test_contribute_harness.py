"""The contribution harness is one deep agent per submission, with no host shell."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from contribute.harness import create_contribution_harness
from contribute.state import Contribution
from contribute.workspace import Workspace


class ScriptedContributor(BaseChatModel):
    seen_tools: list[str] = []
    scratch: bool = False

    @property
    def _llm_type(self) -> str:
        return "offline-contributor"

    def bind_tools(self, tools, **kwargs):
        self.seen_tools = [tool.name if hasattr(tool, "name") else tool["name"] for tool in tools]
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        def call(name, args):
            return {"name": name, "args": args, "id": uuid4().hex}

        outputs = [m for m in messages if isinstance(m, ToolMessage)]
        calls = []
        if self.scratch and not outputs:
            calls = [call("write_file", {"file_path": "/private-note.md", "content": "scratch only"})]
        elif not outputs:
            calls = [call("read_repo", {"path": "README.md"})]
        message = AIMessage(
            content="" if calls else "Read the repo and stopped.",
            tool_calls=calls,
            usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


def test_harness_reads_the_repo_and_does_not_delegate_or_shell(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTRIBUTIONS_DIR", str(tmp_path))
    contribution = Contribution(id="acme-db-1", repo="acme/db")
    contribution.repo_dir.mkdir(parents=True)
    (contribution.repo_dir / "README.md").write_text("the real repo\n", encoding="utf-8")
    workspace = Workspace(contribution, run_cmd=lambda argv, **kw: (0, ""))
    model = ScriptedContributor()
    harness = create_contribution_harness(model, workspace.read_tools(), "Set up this contribution.")
    result = harness.invoke({"messages": [{"role": "user", "content": "Read the readme."}]})
    assert model.seen_tools
    assert len(model.seen_tools) == len(set(model.seen_tools))
    assert "task" not in model.seen_tools
    assert "execute" not in model.seen_tools
    assert "read_repo" in model.seen_tools
    # The scratch file tools share names with what a model reaches for first;
    # only the contribution's own tools are offered.
    assert not {"read_file", "write_file", "edit_file", "grep", "glob", "ls", "delete"} & set(model.seen_tools)
    read = next(m for m in result["messages"] if isinstance(m, ToolMessage) and m.name == "read_repo")
    assert "the real repo" in str(read.content)


def test_scratch_writes_do_not_touch_the_contribution(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTRIBUTIONS_DIR", str(tmp_path))
    contribution = Contribution(id="acme-db-2", repo="acme/db")
    contribution.repo_dir.mkdir(parents=True)
    model = ScriptedContributor(scratch=True)
    harness = create_contribution_harness(model, [], "Notes only.")
    harness.invoke({"messages": [{"role": "user", "content": "Make a scratch note."}]})
    assert not (contribution.repo_dir / "private-note.md").exists()
    assert not Path("/private-note.md").exists()
    assert "execute" not in model.seen_tools
    assert "task" not in model.seen_tools


class FlakyModel(ScriptedContributor):
    """Fails its first ``failures`` calls, then answers; records each system prompt."""

    failures: int = 0
    error: object = None
    calls: int = 0
    systems: list[str] = []
    tool_rounds: int = 0

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        system = messages[0].content
        self.systems.append(system if isinstance(system, str) else " ".join(
            block.get("text", "") for block in system if isinstance(block, dict)))
        outputs = [m for m in messages if isinstance(m, ToolMessage)]
        calls = []
        if len(outputs) < self.tool_rounds:
            calls = [{"name": "note", "args": {"text": "x"}, "id": uuid4().hex}]
        message = AIMessage(content="" if calls else "Final notes.", tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=message)])


class Overloaded(Exception):
    status_code = 529


class BadRequest(Exception):
    status_code = 400


def _final(result) -> str:
    return str(result["messages"][-1].content)


def test_a_failed_model_call_is_retried_inside_the_agent(monkeypatch):
    import contribute.harness as harness

    monkeypatch.setattr(harness, "MODEL_RETRY_DELAYS_SEC", (0, 0))
    model = FlakyModel(failures=2, error=Overloaded("overloaded"))
    result = create_contribution_harness(model, [], "Work.").invoke({"messages": [{"role": "user", "content": "go"}]})
    assert _final(result) == "Final notes."
    assert model.calls == 3


def test_retries_end_and_the_error_reaches_the_caller(monkeypatch):
    import pytest

    import contribute.harness as harness

    monkeypatch.setattr(harness, "MODEL_RETRY_DELAYS_SEC", (0, 0))
    model = FlakyModel(failures=99, error=Overloaded("overloaded"))
    with pytest.raises(Overloaded):
        create_contribution_harness(model, [], "Work.").invoke({"messages": [{"role": "user", "content": "go"}]})
    assert model.calls == 3  # the first try and both retries


def test_a_rejected_request_is_not_retried(monkeypatch):
    import pytest

    import contribute.harness as harness

    monkeypatch.setattr(harness, "MODEL_RETRY_DELAYS_SEC", (0, 0))
    model = FlakyModel(failures=99, error=BadRequest("invalid model"))
    with pytest.raises(BadRequest):
        create_contribution_harness(model, [], "Work.").invoke({"messages": [{"role": "user", "content": "go"}]})
    assert model.calls == 1


def test_which_errors_are_worth_another_model_call():
    from contribute.harness import ContributionBudgetExceeded, retryable_llm_error
    from contribute.state import StopRequested
    from review.llm import LLMConfigError

    class WithResponse(Exception):
        def __init__(self, status):
            self.response = type("R", (), {"status_code": status})()

    assert retryable_llm_error(Overloaded())
    assert retryable_llm_error(WithResponse(429))
    assert retryable_llm_error(TimeoutError("read timed out"))
    assert retryable_llm_error(ConnectionError("reset"))
    assert not retryable_llm_error(BadRequest())
    assert not retryable_llm_error(WithResponse(401))
    assert not retryable_llm_error(ContributionBudgetExceeded("budget"))
    assert not retryable_llm_error(StopRequested("stop"))
    assert not retryable_llm_error(LLMConfigError("no key"))
    assert not retryable_llm_error(KeyboardInterrupt())


def test_wrap_up_note_appears_only_when_the_budget_is_nearly_spent():
    from contribute.harness import WRAP_UP_CALLS, WRAP_UP_SECONDS, StepBudget

    clock = [0.0]
    budget = StepBudget(10, deadline=1000.0, clock=lambda: clock[0])
    assert budget.wrap_up_note() == ""  # nothing used yet
    budget._started.update(range(10 - WRAP_UP_CALLS - 1))
    assert budget.wrap_up_note() == ""
    budget._started.add("one more")
    assert f"{WRAP_UP_CALLS} model call(s)" in budget.wrap_up_note()
    few = StepBudget(50, deadline=1000.0, clock=lambda: clock[0])
    few._started.add(1)
    clock[0] = 1000.0 - WRAP_UP_SECONDS - 1
    assert few.wrap_up_note() == ""
    clock[0] = 1000.0 - WRAP_UP_SECONDS + 5
    assert "seconds" in few.wrap_up_note()
    clock[0] = 2000.0  # past the deadline: never a negative number
    assert "about 0 seconds" in few.wrap_up_note()
    assert StepBudget(50).wrap_up_note() == ""  # no deadline, many calls left


def test_the_agent_is_told_to_wrap_up_before_its_last_calls():
    from langchain_core.tools import tool

    from contribute.harness import StepBudget

    @tool
    def note(text: str) -> str:
        """Record a note."""
        return "noted"

    model = FlakyModel(tool_rounds=3)
    budget = StepBudget(5)
    harness = create_contribution_harness(model, [note], "Work.", budget=budget)
    harness.invoke({"messages": [{"role": "user", "content": "go"}]}, config={"callbacks": [budget.callback()]})
    assert len(model.systems) == 4
    assert "BUDGET NOTICE" not in model.systems[0]
    assert "BUDGET NOTICE" not in model.systems[1]
    assert "BUDGET NOTICE" in model.systems[2]  # 3 of 5 calls left, this one included
    assert "Work." in model.systems[2]  # the phase's own instructions stay


def _llm(monkeypatch, replies):
    """contribute.agents.LLM whose structured model plays ``replies`` in order."""
    import contribute.agents as agents

    class Model:
        calls = 0

        def invoke(self, messages):
            Model.calls += 1
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

    monkeypatch.setattr(agents, "make_chat_model", lambda *a, **kw: Model())
    monkeypatch.setattr(agents, "STRUCTURED_RETRY_DELAYS_SEC", (0, 0))
    llm = agents.LLM.__new__(agents.LLM)
    llm.config = None
    llm.log = lambda message: None
    return llm, Model


def test_structured_calls_retry_overloads_and_empty_replies(monkeypatch):
    from contribute.agents import TaskDescription

    good = TaskDescription(title="t", description="d")
    llm, model = _llm(monkeypatch, [Overloaded("overloaded"), None, good])
    assert llm.structured(TaskDescription, "sys", "user") is good
    assert model.calls == 3


def test_structured_calls_give_up_after_their_retries(monkeypatch):
    import pytest

    from contribute.agents import TaskDescription

    llm, model = _llm(monkeypatch, [Overloaded("a"), Overloaded("b"), Overloaded("c"), "never"])
    with pytest.raises(Overloaded):
        llm.structured(TaskDescription, "sys", "user")
    assert model.calls == 3


def test_structured_calls_do_not_retry_a_rejected_request_or_after_a_stop(monkeypatch):
    import pytest

    from contribute.agents import TaskDescription
    from contribute.state import STOP_REQUESTED, StopRequested

    llm, model = _llm(monkeypatch, [BadRequest("bad"), "never"])
    with pytest.raises(BadRequest):
        llm.structured(TaskDescription, "sys", "user")
    assert model.calls == 1
    llm, model = _llm(monkeypatch, ["never"])
    STOP_REQUESTED.set()
    try:
        with pytest.raises(StopRequested):
            llm.structured(TaskDescription, "sys", "user")
    finally:
        STOP_REQUESTED.clear()
    assert model.calls == 0
