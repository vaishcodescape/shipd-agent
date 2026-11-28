"""Local stdio MCP server for Codex, Claude Code and Cursor."""

from __future__ import annotations

import argparse
import os
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any, Literal

from anyio import from_thread, to_thread
from mcp.server.fastmcp import Context, FastMCP
from pydantic import BaseModel, Field, StringConstraints

from contribute import authoring, models, platform
from contribute.browser_checks import BrowserChecks, Check
from contribute.scout import check_repo_eligibility, search_overlap

AuthoringStage = Literal["plan", "tests", "solution", "review"]
Stage = Literal["plan", "tests", "solution", "review", "platform"]
Provider = Literal["codex", "claude-code", "cursor"]
Client = Literal["codex", "claude-code", "cursor", "human"]
Category = Literal["Feature Request", "Bugfix", "Refactor"]
Evidence = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)]

GUIDANCE: dict[str, tuple[str, ...]] = {
    "plan": (
        "Check repository eligibility. Inspect the pinned checkout and search public upstream issues, "
        "Discussions and PRs in every state for an existing implementation or a declined proposal.",
        "Choose one coherent, maintainer-worthy feature or fix with meaningful reasoning and offline grading. "
        "Write description.md in natural maintainer prose under 1,000 words including the title. State "
        "observable behavior and important edge cases. Leave implementation choices to the solver.",
        "Use public repository material and original task ideas. Keep private platform content in Shipd.",
    ),
    "tests": (
        "Edit the tests checkout at the pinned base. Add an executable root test.sh accepting "
        "--output_path <path> base|new. Run the relevant existing suite in base and only the added "
        "tests in new. Explain any base exclusions in environment.md.",
        "Use deterministic, behavior-level assertions. Trace each requirement to a test and check that "
        "other correct implementations could pass. Avoid tests that require network or examine source "
        "text or private implementation details. Write JUnit XML on failing runs as well as successes.",
        "Without the solution, base must pass and new must fail on missing behavior. With it, both pass.",
    ),
    "solution": (
        "Implement the behavior described in description.md in the solution checkout. Read the base "
        "repository for its conventions and solve from the description before reviewing hidden tests.",
        "Keep the solution scoped and merge-worthy. Handle relevant boundary cases and preserve existing APIs "
        "and behavior. Keep test edits in the tests checkout. Explain the design in approach.md.",
        "Write the Dockerfile in artifacts. Start from the matching Olympus base image, use /app, install "
        "dependencies at build time, copy the clean repository, and end with CMD [\"/bin/bash\"]. "
        "Describe the environment and test invocation in environment.md.",
    ),
    "review": (
        "Review the exact captured bundle and local verification evidence in a fresh session. "
        "Use the clean checkout and both patch files.",
        "Grade Problem, Tests and Solution from 1 to 3. Cite file paths, lines or a public upstream link "
        "in each assessment. Award 3 only when the description is clear and fair, tests are complete "
        "and behavior-based, and the solution is correct, scoped and maintainable.",
        "Review upstream overlap separately. Examine the pre-solution new-test failures for missing "
        "behavior instead of broken setup, and check that tests cannot be passed by a hardcoded or "
        "reward-hacking solution. Record blockers in the relevant band. Revisit findings after edits.",
    ),
    "platform": (
        "Open the exported draft through Shipd's own CLI or contributor interface. For revisions, "
        "push the exported directory to the existing draft. Confirm the saved version matches the bundle.",
        "Run Shipd's prechecks, Scope Gate, image build and quality checks. Review the test, solution, "
        "flakiness, task prompt, reward hacking and test quality verdicts on that version.",
        "Use Shipd's current rollout presets and readiness criteria. Review finished unhinted runs "
        "for genuine solves, fairness, cheating and environment blockers. Run Trial QA on the current "
        "version and use Shipd's readiness and final review to determine submission status.",
    ),
}


class Band(BaseModel):
    score: Literal[1, 2, 3]
    evidence: Evidence


class Assessment(BaseModel):
    problem: Band
    tests: Band
    solution: Band
    upstream_overlap: Literal["clear", "possible", "confirmed"]
    upstream_evidence: Evidence

    def receipt(self, reviewer: Client) -> dict[str, Any]:
        approved = all(band.score == 3 for band in (self.problem, self.tests, self.solution))
        return {
            **self.model_dump(), "reviewer": reviewer,
            "verdict": "approve" if approved and self.upstream_overlap == "clear" else "request_changes",
        }


def create_server(root: Path, *, enable_browser_checks: bool = False) -> FastMCP:
    root = root.expanduser().resolve()
    browser = BrowserChecks(root / ".shipd-browser") if enable_browser_checks else None

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield {}
        finally:
            if browser is not None:
                await browser.close()
    server = FastMCP(
        "shipd-contributor",
        lifespan=lifespan,
        instructions=(
            "Build local Olympus submission bundles from public repositories for authorized contribution work. "
            "Use contribution_workflow to select a stage. Author with workspace tools or run a coding-agent stage. "
            "Run the local gates and have a fresh session review the current bundle. Export it or publish an "
            "authorized draft through Shipd's CLI. Browser checks act on the selected Shipd draft. "
            "Shipd readiness comes from the saved platform version."
        ),
    )

    @server.tool()
    async def contributor_doctor() -> dict[str, Any]:
        """Check locally installed Git, GitHub CLI, Docker, and Shipd CLI."""
        result = await to_thread.run_sync(authoring.doctor)
        return {**result, "coding_agents": {name: models.binary(name) for name in models.BINARIES},
                "browser_checks_enabled": enable_browser_checks}

    @server.tool()
    def contribution_workflow(stage: Stage) -> dict[str, Any]:
        """Get rubric-based authoring, evaluation, or platform handoff instructions for a stage."""
        return {"stage": stage, "steps": GUIDANCE[stage]}

    @server.tool()
    async def check_contribution_repo(repo: str) -> dict[str, Any]:
        """Check local Olympus eligibility rules against live public GitHub repository metadata."""
        return asdict(await to_thread.run_sync(check_repo_eligibility, repo))

    @server.tool()
    async def search_contribution_upstream(repo: str, terms: str) -> list[dict[str, Any]]:
        """Find matching public upstream issues and pull requests to investigate task overlap."""
        return await to_thread.run_sync(search_overlap, repo, terms)

    @server.tool()
    async def prepare_submission(
        repo: str, title: str, category: Category = "Feature Request", base_commit: str | None = None,
    ) -> dict[str, Any]:
        """Pin an eligible public GitHub commit and create separate clean, tests and solution checkouts."""
        return await to_thread.run_sync(authoring.initialize, root, repo, title, category, base_commit)

    @server.tool()
    async def list_submissions() -> list[dict[str, Any]]:
        """Find local contribution workspaces, including legacy drafts with a pinned base."""
        return await to_thread.run_sync(authoring.list_workspaces, root)

    @server.tool()
    async def submission_status(workspace_id: str) -> dict[str, Any]:
        """Get workspace paths, missing artifacts and current-digest review and verification evidence."""
        return await to_thread.run_sync(lambda: authoring.status(authoring.load(root, workspace_id)))

    @server.tool()
    async def capture_submission_patches(workspace_id: str) -> dict[str, Any]:
        """Generate and check independent Git patches from the tests and solution checkouts."""
        return await to_thread.run_sync(lambda: authoring.capture(authoring.load(root, workspace_id)))

    @server.tool()
    async def verify_submission(workspace_id: str, ctx: Context) -> dict[str, Any]:
        """Run static checks and the offline Docker base/new matrix, including flakiness repeats."""
        step = 0

        async def progress(message: str) -> None:
            nonlocal step
            step += 1
            await ctx.report_progress(step, message=message)
            await ctx.info(message)

        def verify() -> dict[str, Any]:
            return authoring.verify(
                authoring.load(root, workspace_id),
                log=lambda message: from_thread.run(progress, message),
            )

        return await to_thread.run_sync(verify)

    @server.tool()
    async def run_authoring_stage(
        workspace_id: str, stage: AuthoringStage, provider: Provider, ctx: Context,
        model: str | None = None, brief: Annotated[str, Field(max_length=8000)] = "",
        timeout_seconds: Annotated[int, Field(ge=30, le=3600)] = 900,
    ) -> dict[str, Any]:
        """Generate or review one submission stage with the selected installed coding-agent CLI."""
        if stage == "plan" and not brief.strip():
            raise ValueError("Provide the intended behavior and any public upstream evidence in brief.")
        await ctx.info(f"Starting {stage} with {provider}.")
        def run() -> dict[str, Any]:
            c = authoring.load(root, workspace_id)
            result = models.run_stage(
                c, provider, stage, model, GUIDANCE[stage], brief=brief, timeout_seconds=timeout_seconds,
            )
            if stage == "review":
                assessment = Assessment.model_validate(result.pop("assessment"))
                result["review"] = authoring.record_review(c, result["digest"], assessment.receipt(provider))
            return result
        return await to_thread.run_sync(run)

    @server.tool()
    async def record_submission_review(workspace_id: str, digest: str, reviewer: Client, assessment: Assessment) -> dict[str, Any]:
        """Save a rubric assessment with cited evidence for the exact artifact digest reviewed."""
        return await to_thread.run_sync(
            lambda: authoring.record_review(authoring.load(root, workspace_id), digest, assessment.receipt(reviewer)),
        )

    @server.tool()
    async def export_submission(workspace_id: str) -> dict[str, Any]:
        """Export the locally verified and reviewed artifact version as a Shipd CLI content directory."""
        return await to_thread.run_sync(lambda: authoring.export(authoring.load(root, workspace_id)))

    @server.tool()
    async def publish_shipd_draft(
        workspace_id: str, digest: str, user_authorized: bool, existing_draft_id: str | None = None,
    ) -> dict[str, Any]:
        """Create or update the authorized verified bundle as an author-owned draft using the official Shipd CLI."""
        if not user_authorized:
            raise ValueError("Get the contributor's authorization for this artifact digest before publishing.")
        return await to_thread.run_sync(
            lambda: platform.publish(authoring.load(root, workspace_id), digest, existing_draft_id),
        )

    if browser is not None:
        @server.tool()
        async def open_shipd_checks(draft_id: str) -> dict[str, Any]:
            """Open your saved Olympus draft in a visible Chromium window and inspect its available check controls."""
            return await browser.inspect(draft_id)

        @server.tool()
        async def run_shipd_browser_check(
            draft_id: str, check: Check, user_authorized: bool, retry: bool = False,
        ) -> dict[str, Any]:
            """Click one authorized check on your draft. Confirm any cost in the visible Shipd dialog."""
            if not user_authorized:
                raise ValueError("Get the contributor's authorization to start this check.")
            return await browser.start(draft_id, check, retry=retry)

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Shipd Contributor MCP server over stdio.")
    parser.add_argument("--workspace-root", type=Path, default=os.environ.get("CONTRIBUTIONS_DIR", "contributions"))
    parser.add_argument("--enable-browser-checks", action="store_true",
                        help="Enable the headed Shipd browser check tools for authorized use.")
    args = parser.parse_args()
    create_server(args.workspace_root, enable_browser_checks=args.enable_browser_checks).run(transport="stdio")


if __name__ == "__main__":
    main()
