# One Deep Agents harness per contribution.
#
# A batch runs several of these at once, and each one creates and solves a
# different submission. This harness does not hand the clone to another
# writer: two agents editing one repo race, and a second docker build of the
# same tree is what makes creation look stuck.

from __future__ import annotations

import time
from threading import Lock
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ModelRetryMiddleware
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import SystemMessage

from contribute.state import StopRequested, raise_if_stopped


class ContributionBudgetExceeded(RuntimeError):
    """This contribution has used its model-call or time budget."""


# The built-in deepagents worker (`task`), host shell (`execute`) and scratch
# file tools. A contribution is solved by the one agent that owns its clone,
# and only through the contribution's own tools: the scratch tools carry the
# names a model reaches for first (read_file, write_file, grep), but work on an
# empty private filesystem, so a solution "written" with them never reached
# the repo and the phase ended with nothing changed.
_HIDDEN_TOOLS = frozenset({
    "task", "execute", "ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "write_todos",
})

# Model calls left (or seconds left) at which the agent is told to wrap up.
WRAP_UP_CALLS = 3
WRAP_UP_SECONDS = 75
# Waits between retries of a failed model call (rate limit, overload, timeout).
MODEL_RETRY_DELAYS_SEC = (5, 15, 30, 60)
_NO_RETRY_STATUS = {400, 401, 402, 403, 404, 405, 413, 422}


def retryable_llm_error(exc: BaseException) -> bool:
    """Whether calling the model again can get past ``exc``.

    Rate limits, overloads, timeouts and dropped connections pass; a stop
    request, a used-up budget and requests the provider rejects (bad key,
    unknown model, invalid request) do not.
    """
    from langgraph.errors import GraphRecursionError

    from review.llm import LLMConfigError

    if not isinstance(exc, Exception):
        return False
    if isinstance(exc, (ContributionBudgetExceeded, StopRequested, LLMConfigError, GraphRecursionError)):
        return False
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return status not in _NO_RETRY_STATUS
    return True


def _tool_name(tool: Any) -> str:
    if isinstance(tool, dict):
        return str(tool.get("name") or "")
    return str(getattr(tool, "name", "") or "")


class SingleContribution(AgentMiddleware):
    """Keep this harness on its own contribution.

    The default deep agent can delegate to a general-purpose subagent and can
    offer a host shell. Neither belongs here: the subagent would be a second
    writer on the same clone, and the shell would run on the host instead of
    in the offline dev container.
    """

    def wrap_model_call(self, request, handler):
        tools = [tool for tool in request.tools if _tool_name(tool) not in _HIDDEN_TOOLS]
        return handler(request.override(tools=tools))

    async def awrap_model_call(self, request, handler):
        tools = [tool for tool in request.tools if _tool_name(tool) not in _HIDDEN_TOOLS]
        return await handler(request.override(tools=tools))


HARNESS_NOTES = """
You are the only agent working on this contribution. Other submissions are
created and solved at the same time by other agents, each on its own clone.
Do not try to split this contribution.

Use only the tools you are given: read_repo, list_directory and search_repo
to read the repository; write_repo, edit_repo and delete_repo to change it;
write_artifact and read_artifact, when available, for the saved contribution
files. Nothing else changes the repo, the patches or the Docker image.
Commands run only through run_in_container, after build_image. There is no
host shell.
You have a limited number of model calls and limited time. Save work in the
repository as you go, batch independent tool calls into one reply, and end
with your notes as plain text.
"""


class WrapUp(AgentMiddleware):
    """Tell the agent when its budget is nearly spent.

    Without it a budget stop lands mid-edit: the solution is half written,
    test.sh is missing or the notes the next phase needs were never given.
    """

    def __init__(self, budget: "StepBudget") -> None:
        super().__init__()
        self.budget = budget

    def _request(self, request):
        note = self.budget.wrap_up_note()
        if not note:
            return request
        system = request.system_message
        content = system.content if system is not None else ""
        if isinstance(content, str):
            content = f"{content}\n\n{note}".strip()
        else:
            content = [*content, {"type": "text", "text": note}]
        return request.override(system_message=SystemMessage(content=content))

    def wrap_model_call(self, request, handler):
        return handler(self._request(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._request(request))


class StepBudget:
    """Counts model calls for one contribution, including nested graph nodes.

    ``deadline`` (time.monotonic() seconds) also ends the agent: no model call
    starts after it, so a phase cannot eat the submission's time budget.
    """

    def __init__(self, limit: int, *, deadline: float | None = None, clock=time.monotonic) -> None:
        self.limit = max(1, limit)
        self.deadline = deadline
        self.clock = clock
        self._lock = Lock()
        self._started: set[Any] = set()

    def callback(self) -> BaseCallbackHandler:
        budget = self

        class _Callback(BaseCallbackHandler):
            raise_error = True
            run_inline = True

            def on_chat_model_start(self, serialized: dict, messages: list, *, run_id: Any, **kwargs: Any) -> None:
                raise_if_stopped()
                with budget._lock:
                    if run_id in budget._started:
                        return
                    if len(budget._started) >= budget.limit:
                        raise ContributionBudgetExceeded(
                            f"Contribution model-call budget reached ({budget.limit})."
                        )
                    # The first call always runs, so an agent never ends empty-handed.
                    if budget._started and budget.deadline is not None and budget.clock() >= budget.deadline:
                        raise ContributionBudgetExceeded("Contribution time budget reached.")
                    budget._started.add(run_id)

        return _Callback()

    @property
    def used(self) -> int:
        with self._lock:
            return len(self._started)

    def wrap_up_note(self) -> str:
        """What to tell the agent once the budget is nearly spent ("" before that)."""
        calls_left = self.limit - self.used
        seconds_left = None if self.deadline is None else self.deadline - self.clock()
        low_calls = calls_left <= WRAP_UP_CALLS
        low_time = seconds_left is not None and seconds_left <= WRAP_UP_SECONDS
        if not (low_calls or low_time) or not self.used:
            return ""
        left = f"{max(calls_left, 1)} model call(s)" if low_calls else f"about {max(int(seconds_left), 0)} seconds"
        return (
            f"BUDGET NOTICE: you have {left} left, this one included. Stop exploring. Make sure "
            "everything you produced is saved through the repository tools, then reply with your "
            "final notes as plain text and no tool call."
        )


def model_retry() -> ModelRetryMiddleware:
    """Retry a failed model call inside the agent, keeping its conversation.

    Without it one rate-limit or overload answer ends the whole phase and the
    batch starts that phase again from its first step.
    """
    delays = MODEL_RETRY_DELAYS_SEC
    return ModelRetryMiddleware(
        max_retries=len(delays),
        retry_on=retryable_llm_error,
        on_failure="error",
        initial_delay=float(delays[0]),
        backoff_factor=2.0,
        max_delay=float(delays[-1]),
    )


def create_contribution_harness(model: Any, tools: list, system: str, *, budget: StepBudget | None = None):
    """A deep agent that works on the contribution clone through ``tools`` only."""
    from deepagents import create_deep_agent
    from deepagents.backends import StateBackend

    middleware: list[AgentMiddleware] = [SingleContribution(), model_retry()]
    if budget is not None:
        middleware.append(WrapUp(budget))
    return create_deep_agent(
        model=model,
        tools=tools,
        system_prompt=system + "\n" + HARNESS_NOTES,
        backend=StateBackend(),
        middleware=middleware,
        name="shipd-contributor",
    )
