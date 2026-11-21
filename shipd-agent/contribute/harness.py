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

from langchain.agents.middleware import AgentMiddleware
from langchain_core.callbacks import BaseCallbackHandler

from contribute.state import raise_if_stopped


class ContributionBudgetExceeded(RuntimeError):
    """This contribution has used its model-call or time budget."""


# The built-in deepagents worker (`task`) and host shell (`execute`). A
# contribution is solved by the one agent that owns its clone.
_HIDDEN_TOOLS = frozenset({"task", "execute"})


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

The repository changes only through read_repo, list_directory, search_repo,
write_repo, edit_repo, delete_repo, and write_artifact. Use read_artifact when
available to inspect the saved contribution files during a repair.
The built-in read_file, write_file, edit_file, ls, glob, and grep tools are
private scratch. Writing there does not change the repo, the patches, or the
Docker image.
Commands run only through run_in_container, after build_image. There is no
host shell.
"""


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


def create_contribution_harness(model: Any, tools: list, system: str):
    """A deep agent whose scratch filesystem is not the contribution clone."""
    from deepagents import create_deep_agent
    from deepagents.backends import StateBackend

    return create_deep_agent(
        model=model,
        tools=tools,
        system_prompt=system + "\n" + HARNESS_NOTES,
        backend=StateBackend(),
        middleware=[SingleContribution()],
        name="shipd-contributor",
    )
