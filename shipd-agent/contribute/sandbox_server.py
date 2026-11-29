"""Stage-scoped stdio MCP server that a coding-agent CLI uses to run code.

models.run_stage starts the coding agent with this server attached, so the
agent can build the environment and run test.sh in the grader's offline
container while it writes. It exposes only the tools its stage may use.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Annotated, Literal

from anyio import to_thread
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from contribute import authoring
from contribute.sandbox import STAGES, Sandbox

TOOL_NAMES = {
    "environment": ("build_image", "run_in_environment"),
    "tests": ("run_in_environment", "run_tests"),
    "solution": ("run_in_environment", "run_tests"),
    "review": ("run_in_environment", "run_tests"),
}
Seconds = Annotated[int, Field(ge=10, le=3600)]


def create_server(root: Path, workspace_id: str, stage: str) -> FastMCP:
    if stage not in STAGES:
        raise ValueError(f"Stage {stage} has no sandbox.")
    root = root.expanduser().resolve()
    rules = STAGES[stage]
    server = FastMCP(
        "sandbox",
        instructions=(
            f"Offline Linux containers for the {stage} stage. Each call starts a fresh container from the clean "
            "pinned commit with networking disabled, applies this stage's checkout changes with git apply, and "
            "runs in /app. Nothing persists between calls, so pass the whole command each time."
        ),
    )

    def sandbox() -> Sandbox:
        return Sandbox(authoring.load(root, workspace_id), stage)

    if rules.build:
        @server.tool()
        async def build_image(dockerfile: Annotated[str, Field(min_length=1, max_length=16_000)]) -> dict:
            """Check a complete Dockerfile against Shipd's rules and build it from the clean commit.
            Later run_in_environment calls use the last Dockerfile you built."""
            return await to_thread.run_sync(lambda: sandbox().build_image(dockerfile))

    if stage == "environment":
        @server.tool()
        async def run_in_environment(command: str, timeout_seconds: Seconds = 600) -> dict:
            """Run a bash command in /app of the clean repository, in the image you last built."""
            return await to_thread.run_sync(lambda: sandbox().run(command, timeout_seconds=timeout_seconds))
    elif stage == "tests":
        @server.tool()
        async def run_in_environment(command: str, timeout_seconds: Seconds = 600) -> dict:
            """Run a bash command in /app with your current test changes applied (no solution exists here)."""
            return await to_thread.run_sync(lambda: sandbox().run(command, timeout_seconds=timeout_seconds))

        @server.tool()
        async def run_tests(mode: Literal["base", "new"], timeout_seconds: Seconds = 1200) -> dict:
            """Run ./test.sh in base or new mode and summarise its JUnit XML. Without the solution, base
            must pass and new must fail with failing (not erroring) tests."""
            return await to_thread.run_sync(lambda: sandbox().run_tests(mode, timeout_seconds=timeout_seconds))
    elif stage == "solution":
        @server.tool()
        async def run_in_environment(command: str, with_tests: bool = False, timeout_seconds: Seconds = 600) -> dict:
            """Run a bash command in /app with your solution applied. Set with_tests to also apply the
            hidden tests; do that only after the implementation is complete."""
            return await to_thread.run_sync(
                lambda: sandbox().run(command, with_tests=with_tests, timeout_seconds=timeout_seconds))

        @server.tool()
        async def run_tests(mode: Literal["base", "new"], timeout_seconds: Seconds = 1200) -> dict:
            """Run the hidden ./test.sh with your solution applied; both modes must pass."""
            return await to_thread.run_sync(lambda: sandbox().run_tests(mode, timeout_seconds=timeout_seconds))
    else:
        @server.tool()
        async def run_in_environment(command: str, with_tests: bool = True, with_solution: bool = True,
                                     timeout_seconds: Seconds = 600) -> dict:
            """Run a bash command in /app with the chosen patches applied."""
            return await to_thread.run_sync(lambda: sandbox().run(
                command, with_tests=with_tests, with_solution=with_solution, timeout_seconds=timeout_seconds))

        @server.tool()
        async def run_tests(mode: Literal["base", "new"], with_solution: bool = True,
                            timeout_seconds: Seconds = 1200) -> dict:
            """Run ./test.sh with or without the solution and summarise its JUnit XML."""
            return await to_thread.run_sync(lambda: sandbox().run_tests(
                mode, with_solution=with_solution, timeout_seconds=timeout_seconds))

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline Docker tools for one authoring stage.")
    parser.add_argument("--workspace-root", type=Path, required=True)
    parser.add_argument("--workspace-id", required=True)
    parser.add_argument("--stage", choices=sorted(STAGES), required=True)
    args = parser.parse_args()
    create_server(args.workspace_root, args.workspace_id, args.stage).run(transport="stdio")


if __name__ == "__main__":
    main()
