"""Turn verification and review receipts into repair work for a stage.

Each finding goes to the stage that can fix it, so a repair round only reruns
the authors whose output failed, and each author sees only its own findings.
"""

from __future__ import annotations

import re
from pathlib import Path

from contribute.authoring import REVIEW_RECEIPT, VERIFY_RECEIPT
from contribute.state import Contribution, read_file, read_json

MAX_FEEDBACK_CHARS = 9000

# mechanical_gate labels runs "base|new with|without solution". Harness
# problems belong to the tests author whichever run showed them; an exit code
# that is wrong only with the solution applied belongs to the solution.
_HARNESS = re.compile(
    r"flaky|junit|reported no tests|killed for memory|no test is marked failed|skipped|without a passing", re.I,
)
_WITH_SOLUTION = re.compile(r"\bwith (?:the )?solution\b", re.I)
_PATCH_ROUTES = (
    (re.compile(r"Solution edits files the test patch owns", re.I), "solution"),
    (re.compile(r"solution\.patch", re.I), "solution"),
    (re.compile(r"test\.patch|test\.sh|Fail-fast|challenge", re.I), "tests"),
)


def route(gate: str, finding: str) -> str | None:
    """The stage that owns a failed gate finding, or None for infrastructure."""
    if gate == "description":
        return "plan"
    if gate == "Dockerfile":
        return "environment"
    if gate == "reviewer checks":
        return "tests"
    if gate == "patches" or gate == "git apply":
        for pattern, stage in _PATCH_ROUTES:
            if pattern.search(finding):
                return stage
        return "tests"
    if gate == "tests in Docker":
        if re.search(r"does not build", finding, re.I):
            return "environment"
        if _HARNESS.search(finding):
            return "tests"
        if _WITH_SOLUTION.search(finding):
            return "solution"
        return "tests"
    return None


def _receipt(c: Contribution, name: str) -> dict | None:
    try:
        return read_json(c.root / name)
    except (FileNotFoundError, ValueError):
        return None


def verification_findings(receipt: dict | None) -> dict[str, list[dict]]:
    """Blocking findings of a failed verification, grouped by owning stage."""
    grouped: dict[str, list[dict]] = {}
    if not receipt or receipt.get("passed"):
        return grouped
    for gate in receipt.get("gates", []):
        if gate.get("status") != "FAIL":
            continue
        findings = gate.get("findings") or [{"severity": "BLOCKER", "finding": gate.get("detail", ""), "evidence": ""}]
        for finding in findings:
            if finding.get("severity") not in ("BLOCKER", "MAJOR"):
                continue
            stage = route(gate["name"], finding.get("finding", ""))
            if stage is None:
                stage = "infrastructure"
            grouped.setdefault(stage, []).append({"gate": gate["name"], **finding})
    return grouped


def infrastructure_failure(receipt: dict | None) -> str | None:
    """Why a verification failed for reasons no author can fix, if it did."""
    if not receipt or receipt.get("passed"):
        return None
    for gate in receipt.get("gates", []):
        if gate.get("infrastructure_error"):
            details = "; ".join(f.get("finding", "") for f in gate.get("findings", []))
            return f"{gate['name']}: {details or 'infrastructure error'}"
    return None


REVIEW_ROUTES = {"problem": "plan", "tests": "tests", "solution": "solution"}


def review_findings(receipt: dict | None) -> dict[str, list[str]]:
    """Evidence from review bands under 3, grouped by owning stage."""
    grouped: dict[str, list[str]] = {}
    if not receipt or receipt.get("verdict") != "request_changes":
        return grouped
    for band, stage in REVIEW_ROUTES.items():
        value = receipt.get(band) or {}
        if value.get("score", 3) < 3:
            grouped.setdefault(stage, []).append(f"{band} {value.get('score')}/3: {value.get('evidence', '')}")
    return grouped


def _docker_tail(receipt: dict | None, limit: int = 2500) -> str:
    folder = (receipt or {}).get("evidence_dir")
    if not folder:
        return ""
    try:
        text = read_file(Path(folder) / "docker.log", limit=2_000_000).decode(errors="replace")
    except (OSError, ValueError):
        return ""
    return text[-limit:]


def open_findings(c: Contribution) -> dict:
    """Which stage owns each finding of the last verification and review."""
    verification = _receipt(c, VERIFY_RECEIPT)
    return {
        "verification": {stage: [f"{item['gate']}: {item.get('finding')}" for item in items]
                         for stage, items in verification_findings(verification).items()},
        "review": review_findings(_receipt(c, REVIEW_RECEIPT)),
    }


def stage_feedback(c: Contribution, stage: str) -> str:
    """What the last verification and review found that this stage must fix."""
    verification = _receipt(c, VERIFY_RECEIPT)
    review = _receipt(c, REVIEW_RECEIPT)
    lines = []
    for item in verification_findings(verification).get(stage, []):
        line = f"- [{item['gate']}] {item.get('severity')}: {item.get('finding')}"
        if item.get("evidence"):
            line += f"\n  Evidence: {str(item['evidence'])[:1500]}"
        if item.get("suggested_fix"):
            line += f"\n  Fix: {item['suggested_fix']}"
        lines.append(line)
    if lines and stage in ("tests", "solution", "environment"):
        log = _docker_tail(verification)
        if log:
            lines.append(f"Docker log tail:\n{log}")
    for item in review_findings(review).get(stage, []):
        lines.append(f"- [review] {item}")
    if not lines:
        return ""
    text = "The last local verification or review found these problems for this stage. Fix every one:\n"
    text += "\n".join(lines)
    return text[:MAX_FEEDBACK_CHARS]
