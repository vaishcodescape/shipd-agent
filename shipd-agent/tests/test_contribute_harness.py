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
    assert "read_file" in model.seen_tools  # private scratch, not the clone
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
