# Repo eligibility for Olympus contributions: Shipd's blocklist plus the
# public / 500+ stars / permissive license / recent commit bars (via `gh`).

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from review.rubric_defaults import OLYMPUS_MIN_REPO_STARS

BLOCKLIST_PATH = Path(__file__).resolve().parent / "olympus_blocked_repos.txt"

# SPDX IDs treated as permissive. Weak-copyleft licenses (MPL, LGPL, EPL) are
# not included; add them here if Shipd confirms they are allowed.
PERMISSIVE_LICENSES: frozenset[str] = frozenset(
    {
        "MIT",
        "MIT-0",
        "Apache-2.0",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "0BSD",
        "ISC",
        "Zlib",
        "Unlicense",
        "BSL-1.0",
    }
)
# The guide's allowed-license list was not in the pasted copy; this set is the
# common permissive licenses. Extend it once the list is confirmed.

# Olympus guide: "At least 1 commit in the last 12 months"; override with
# CONTRIB_MAX_COMMIT_AGE_DAYS.
DEFAULT_MAX_COMMIT_AGE_DAYS = 365

# Above this, a repository is heavily used: Shipd's per-repo contributor slots
# fill, and the duplicate check rejects the idea, so it cannot become a
# submission. Override with CONTRIB_MAX_REPO_STARS.
MAX_SUBMITTABLE_STARS = 12_000

# The Olympus guide allows TypeScript, JavaScript, Python, Go, Rust, C++ and
# Java, as GitHub names the repo's primary language.
ALLOWED_LANGUAGES: dict[str, str] = {
    "TypeScript": "typescript",
    "JavaScript": "typescript",
    "Python": "python",
    "Go": "go",
    "Rust": "rust",
    "Java": "jvm",
    "C++": "cpp",
}

_GITHUB_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/([^/\s]+)/([^/\s#?]+?)(?:\.git)?/?(?:[#?].*)?$",
    re.I,
)
_SLUG_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")

GhJson = Callable[[list[str]], Any]


def normalize_repo(spec: str) -> str:
    """Return ``owner/name`` (lowercase) from a slug or GitHub URL."""
    raw = spec.strip()
    match = _GITHUB_URL_RE.match(raw) or _SLUG_RE.match(raw.removesuffix(".git"))
    if not match:
        raise ValueError(f"Not a GitHub repo (expected owner/name or URL): {spec!r}")
    owner, name = match.groups()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner) or not re.fullmatch(
        r"[A-Za-z0-9_.-]{1,100}", name
    ) or name in {".", ".."}:
        raise ValueError("Invalid GitHub owner or repository name.")
    return f"{owner}/{name}".lower()


def load_blocklist(path: Path = BLOCKLIST_PATH) -> frozenset[str]:
    if not path.is_file():
        return frozenset()
    entries = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            entries.add(line.lower())
    return frozenset(entries)


def is_blocked(repo: str, *, blocklist: frozenset[str] | None = None) -> bool:
    blocked = load_blocklist() if blocklist is None else blocklist
    return normalize_repo(repo) in blocked


def _default_gh_json(args: list[str]) -> Any:
    try:
        result = subprocess.run(
            ["gh", "api", *args],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("GitHub CLI `gh` not found; install it and run `gh auth login`.") from exc
    if result.returncode != 0:
        raise RuntimeError(f"gh api {' '.join(args)} failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def _max_commit_age_days() -> int:
    raw = os.getenv("CONTRIB_MAX_COMMIT_AGE_DAYS", "").strip()
    return int(raw) if raw else DEFAULT_MAX_COMMIT_AGE_DAYS


def max_submittable_stars() -> int:
    raw = os.getenv("CONTRIB_MAX_REPO_STARS", "").strip()
    ceiling = int(raw) if raw else MAX_SUBMITTABLE_STARS
    return max(ceiling, OLYMPUS_MIN_REPO_STARS)


@dataclass
class RepoEligibility:
    repo: str
    eligible: bool = False
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    stars: int | None = None
    license: str | None = None
    language: str | None = None
    default_branch: str | None = None
    last_commit_at: str | None = None
    clone_url: str | None = None
    base_commit: str | None = None

    def format(self) -> str:
        verdict = "ELIGIBLE" if self.eligible else "NOT ELIGIBLE"
        lines = [f"{self.repo}: {verdict}"]
        if self.stars is not None:
            lines.append(
                f"  stars={self.stars}  license={self.license or 'none'}  "
                f"language={self.language or 'unknown'}  "
                f"last commit={self.last_commit_at or 'unknown'}"
            )
        lines.extend(f"  ✗ {p}" for p in self.problems)
        lines.extend(f"  · {n}" for n in self.notes)
        return "\n".join(lines)


def check_repo_eligibility(
    repo: str,
    *,
    gh_json: GhJson = _default_gh_json,
    blocklist: frozenset[str] | None = None,
    now: datetime | None = None,
) -> RepoEligibility:
    """Check ``repo`` against the blocklist and Olympus repo bars."""
    slug = normalize_repo(repo)
    result = RepoEligibility(repo=slug)

    if is_blocked(slug, blocklist=blocklist):
        result.problems.append(
            "On Shipd's Olympus blocklist — no new submissions are accepted "
            "(contribute/olympus_blocked_repos.txt)."
        )
        return result

    info = gh_json([f"repos/{slug}"])
    result.stars = int(info.get("stargazers_count") or 0)
    result.license = (info.get("license") or {}).get("spdx_id")
    result.language = info.get("language")
    result.default_branch = info.get("default_branch")
    result.clone_url = info.get("clone_url")

    if info.get("private") or info.get("visibility", "public") != "public":
        result.problems.append("Repository is not public.")
    if info.get("archived"):
        result.problems.append("Repository is archived.")
    if info.get("fork"):
        result.problems.append("Repository is a fork; use the upstream project.")
    if result.stars < OLYMPUS_MIN_REPO_STARS:
        result.problems.append(
            f"{result.stars} stars (needs ≥ {OLYMPUS_MIN_REPO_STARS})."
        )
    ceiling = max_submittable_stars()
    if result.stars > ceiling:
        result.problems.append(
            f"{result.stars} stars (over {ceiling}; heavily used repositories "
            "cannot become a submission)."
        )
    if result.license not in PERMISSIVE_LICENSES:
        result.problems.append(
            f"License {result.license or 'missing'} is not in the permissive list."
        )

    commits = gh_json(
        ["--method", "GET", f"repos/{slug}/commits", "-f", "per_page=1", "-f",
         f"sha={result.default_branch or 'HEAD'}"]
    )
    if commits:
        result.base_commit = commits[0].get("sha")
        stamp = commits[0]["commit"]["committer"]["date"]
        result.last_commit_at = stamp
        committed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        age_days = ((now or datetime.now(timezone.utc)) - committed).days
        limit = _max_commit_age_days()
        if age_days > limit:
            result.problems.append(
                f"Last commit was {age_days} days ago (limit {limit})."
            )
    else:
        result.problems.append("No commits found on the default branch.")

    if result.language not in ALLOWED_LANGUAGES:
        result.problems.append(
            f"Primary language {result.language or 'unknown'} is not one of "
            + ", ".join(ALLOWED_LANGUAGES)
            + "."
        )
    result.notes.append(
        "Check upstream PRs, issues and Discussions. Confirm no open, merged or closed PR implements the idea, and "
        "maintainers have not declined it in issues or Discussions."
    )
    result.eligible = not result.problems
    return result


def search_overlap(repo: str, terms: str) -> list[dict]:
    """Find upstream issues and PRs using GitHub's public search."""
    slug = normalize_repo(repo)
    query = " ".join(terms.split())
    if not query or len(query) > 300:
        raise ValueError("Use one to 300 characters of upstream search terms.")
    result = subprocess.run(
        ["gh", "search", "issues", "--include-prs", "--repo", slug, "--limit", "20",
         "--json", "title,state,url,number", "--", query],
        check=True, capture_output=True, text=True, timeout=60,
    )
    return json.loads(result.stdout)
