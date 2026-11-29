"""Local stdio MCP server for Codex, Claude Code and Cursor."""

from __future__ import annotations

import argparse
import os
import threading
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any, Callable, Literal

from anyio import from_thread, to_thread
from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field, StringConstraints

from contribute import authoring, feedback, guidance, models, orchestrate, platform
from contribute.browser_checks import BrowserChecks, Check
from contribute.outputs import Assessment
from contribute.discover import find_submittable_repos, submission_view
from contribute.scout import check_repo_eligibility, max_submittable_stars, search_overlap

AuthoringStage = Literal["ideate", "plan", "environment", "tests", "solution", "review"]
Stage = Literal["ideate", "plan", "environment", "tests", "solution", "review", "platform"]
Provider = Literal["codex", "claude-code", "cursor"]
Client = Literal["codex", "claude-code", "cursor", "human"]
Category = Literal["Feature Request", "Bugfix", "Refactor"]
Language = Literal["Python", "TypeScript", "JavaScript", "Go", "Rust", "Java", "C++"]
Model = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Brief = Annotated[str, Field(max_length=8000)]


def reporter(ctx: Context) -> Callable[[str], None]:
    """A thread-safe progress callback that also keeps clients' timeouts alive."""
    step = 0

    async def progress(message: str) -> None:
        nonlocal step
        step += 1
        await ctx.report_progress(step, message=message)
        await ctx.info(message)

    def log(message: str) -> None:
        """Call from a worker thread only (to_thread.run_sync work)."""
        try:
            from_thread.run(progress, message)
        except Exception:
            pass  # A closed session must not fail the work itself.

    return log


def pick_providers(provider: str, model: str | None, review_provider: str | None, review_model: str | None,
                   stage_providers: dict | None, stage_models: dict | None) -> dict[str, tuple[str, str | None]]:
    """Each stage's (provider, model). A per-stage choice wins, then the review choice, then the default.

    A model ID belongs to its provider, so a stage on another provider never inherits the default model.
    """
    by_stage, models_by_stage = stage_providers or {}, stage_models or {}
    chosen = {}
    for stage in ("plan", "environment", "tests", "solution", "review"):
        if stage in by_stage:
            chosen[stage] = (by_stage[stage], models_by_stage.get(stage))
        elif stage == "review" and review_provider:
            chosen[stage] = (review_provider, models_by_stage.get(stage) or review_model)
        elif stage == "review":
            chosen[stage] = (provider, models_by_stage.get(stage) or review_model or model)
        else:
            chosen[stage] = (provider, models_by_stage.get(stage) or model)
    return chosen


async def run_cancellable(work: Callable[[threading.Event], Any]) -> Any:
    """Run blocking work in a thread; a client cancellation stops its CLI child."""
    cancel = threading.Event()
    try:
        return await to_thread.run_sync(lambda: work(cancel), abandon_on_cancel=True)
    finally:
        cancel.set()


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
            "Build Olympus submission bundles from public repositories for authorized contribution work. "
            "Start with find_contribution_repos: it returns repositories that can become a submission and skips "
            "heavily starred ones, whose contributor slots are full and whose ideas fail the duplicate check. "
            "contribution_workflow lists the stages and Shipd's rules for each. "
            "prepare_submission pins a commit of one found repository; run_authoring_stage runs one stage (ideate, plan, environment, "
            "tests, solution, review) with an installed coding-agent CLI, and author_submission runs every "
            "remaining stage with verification and repair rounds. Coding stages get offline Docker sandbox tools "
            "when Docker runs. Check every idea upstream before building it. Export or publish only a verified, "
            "approved digest, with the contributor's authorization. Shipd readiness comes from the saved "
            "platform version, never from local results."
        ),
    )

    @server.tool()
    async def contributor_doctor() -> dict[str, Any]:
        """Check locally installed Git, GitHub CLI, Docker, Shipd CLI and coding-agent CLIs."""
        result = await to_thread.run_sync(authoring.doctor)
        return {**result, "coding_agents": {name: models.binary(name) for name in models.BINARIES},
                "browser_checks_enabled": enable_browser_checks}

    @server.tool()
    def contribution_workflow(stage: Stage) -> dict[str, Any]:
        """Get Shipd's rules for one authoring, review or platform stage, plus the overall stage order."""
        return {"stage": stage, "steps": guidance.steps(stage), "workflow": guidance.WORKFLOW}

    @server.tool()
    async def find_contribution_repos(
        ctx: Context,
        count: Annotated[int, Field(ge=1, le=12)] = 5,
        languages: list[Language] | None = None,
    ) -> dict[str, Any]:
        """Find public repositories that can become an Olympus submission.

        Starts at the 500-star minimum and stops at the star ceiling. Heavier repositories are omitted:
        their contributor slots fill and the duplicate check rejects them. Pass one result to prepare_submission.
        """
        log = reporter(ctx)

        def find() -> dict[str, Any]:
            used = {item["repo"] for item in authoring.list_workspaces(root) if item.get("repo")}
            found = find_submittable_repos(
                list(languages) if languages else None, need=count, exclude=used, log=log,
            )
            usable = [candidate for candidate in found if not candidate.rejected]
            skipped = [
                {"repo": candidate.repo, "reason": candidate.rejected}
                for candidate in found if candidate.rejected
            ]
            return {
                "star_ceiling": max_submittable_stars(),
                "repos": [submission_view(candidate) for candidate in usable[:count]],
                "skipped": skipped[:12],
            }

        return await to_thread.run_sync(find)

    @server.tool()
    async def check_contribution_repo(repo: str) -> dict[str, Any]:
        """Check local Olympus eligibility rules against live public GitHub repository metadata.
        A repository over the star ceiling is rejected: it cannot become a submission."""
        return asdict(await to_thread.run_sync(check_repo_eligibility, repo))

    @server.tool()
    async def search_contribution_upstream(repo: str, terms: str) -> list[dict[str, Any]]:
        """Find matching public upstream issues and pull requests, in any state, to check task overlap.
        Run it with several phrasings and synonyms; closed not-planned issues count as declines."""
        return await to_thread.run_sync(search_overlap, repo, terms)

    @server.tool()
    async def prepare_submission(
        repo: str, title: str = "", category: Category = "Feature Request", base_commit: str | None = None,
    ) -> dict[str, Any]:
        """Pin an eligible public GitHub commit and create separate clean, tests and solution checkouts.
        Leave title empty to ideate first; the plan stage then sets it."""
        return await to_thread.run_sync(authoring.initialize, root, repo, title, category, base_commit)

    @server.tool()
    async def list_submissions() -> list[dict[str, Any]]:
        """Find local contribution workspaces, including legacy drafts with a pinned base."""
        return await to_thread.run_sync(authoring.list_workspaces, root)

    @server.tool()
    async def submission_status(workspace_id: str) -> dict[str, Any]:
        """Get workspace paths, missing artifacts, current-digest review and verification evidence, and the
        findings each stage still has to fix."""
        def status() -> dict[str, Any]:
            c = authoring.load(root, workspace_id)
            return {**authoring.status(c), "open_findings": feedback.open_findings(c)}

        return await to_thread.run_sync(status)

    @server.tool()
    async def capture_submission_patches(workspace_id: str) -> dict[str, Any]:
        """Generate and check independent Git patches from the tests and solution checkouts."""
        return await to_thread.run_sync(lambda: authoring.capture(authoring.load(root, workspace_id)))

    @server.tool()
    async def verify_submission(workspace_id: str, ctx: Context) -> dict[str, Any]:
        """Run static checks and the offline Docker base/new matrix, including flakiness repeats."""
        log = reporter(ctx)
        return await to_thread.run_sync(lambda: authoring.verify(authoring.load(root, workspace_id), log=log))

    @server.tool()
    async def run_authoring_stage(
        workspace_id: str, stage: AuthoringStage, provider: Provider, ctx: Context,
        model: Model | None = None, brief: Brief = "",
        timeout_seconds: Annotated[int, Field(ge=30, le=3600)] = 1800,
        include_feedback: bool = True, use_sandbox: bool = True,
        idea_count: Annotated[int, Field(ge=1, le=8)] = 4,
    ) -> dict[str, Any]:
        """Run one stage in a fresh session of the selected coding-agent CLI.

        ideate proposes tasks (saved to ideas.json); plan writes description.md and the title from the chosen
        idea in brief; environment writes and builds the Dockerfile and environment.md; tests and solution
        edit their own checkouts; review grades the captured bundle and records the verdict. The prompt holds
        Shipd's rules for the stage and, with include_feedback, the last verification and review findings it
        owns. environment, tests, solution and review get offline Docker sandbox tools when use_sandbox is set
        and Docker runs (not with cursor)."""
        await ctx.info(f"Starting {stage} with {provider}.")
        log = reporter(ctx)

        def run(cancel: threading.Event) -> dict[str, Any]:
            c = authoring.load(root, workspace_id)
            context = brief
            if stage == "review":
                # The review session has no network: hand it the upstream search.
                context = "\n\n".join(part for part in (brief, orchestrate.upstream_evidence(c, brief)) if part)
            result = models.run_stage(
                c, provider, stage, model, brief=context, timeout_seconds=timeout_seconds,
                include_feedback=include_feedback, use_sandbox=use_sandbox, count=idea_count,
                log=log, cancel=cancel,
            )
            if stage == "review":
                assessment = Assessment.model_validate(result.pop("assessment"))
                result["review"] = authoring.record_review(c, result["digest"], assessment.receipt(provider))
            return result

        return await run_cancellable(run)

    @server.tool()
    async def author_submission(
        workspace_id: str, provider: Provider, ctx: Context, model: Model | None = None, brief: Brief = "",
        review_provider: Provider | None = None, review_model: Model | None = None,
        stage_providers: dict[AuthoringStage, Provider] | None = None,
        stage_models: dict[AuthoringStage, Model] | None = None,
        max_rounds: Annotated[int, Field(ge=0, le=6)] = 3,
        stage_timeout_seconds: Annotated[int, Field(ge=60, le=3600)] = 1800,
        use_sandbox: bool = True,
    ) -> dict[str, Any]:
        """Author the rest of a submission with coding-agent CLIs, then verify, review and repair it.

        Runs each missing stage (plan from brief, environment, tests, solution), captures the patches, runs
        local verification, and sends each failed finding back to the stage that owns it, for up to max_rounds
        repair rounds. A verified bundle gets a fresh review (review_provider, default provider); review
        findings are repaired the same way. Returns status approved, needs_changes, rethink (the idea is too
        easy or overlaps upstream: choose another), or blocked (Docker or tooling failed). Long-running: each
        stage may take stage_timeout_seconds, and progress is reported throughout."""
        providers = pick_providers(provider, model, review_provider, review_model, stage_providers, stage_models)
        log = reporter(ctx)

        def run(cancel: threading.Event) -> dict[str, Any]:
            return orchestrate.author(
                root, workspace_id, providers=providers, brief=brief, max_rounds=max_rounds,
                stage_timeout=stage_timeout_seconds, use_sandbox=use_sandbox, log=log, cancel=cancel,
            )

        return await run_cancellable(run)

    @server.tool()
    async def record_submission_review(workspace_id: str, digest: str, reviewer: Client, assessment: Assessment) -> dict[str, Any]:
        """Save a rubric assessment with cited evidence for the exact artifact digest reviewed.
        Approval needs problem, tests and solution at 3, difficulty at least 2, and clear upstream overlap."""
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
