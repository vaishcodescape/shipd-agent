# Find repos and task opportunities on GitHub that can reach Olympus difficulty,
# with GitHub API calls only (no LLM tokens).
#
# The guide: "a thin or flat repo caps your difficulty ceiling no matter how
# good your idea is", and Orion's solves must average ≥256K tokens of sequence
# length, which needs a deep, multi-subsystem codebase. So repos are ranked by
# measured depth (source files, packages, subsystems, an existing test suite),
# and their open feature requests are kept only when no PR in ANY state
# references them (rule R2, "the #1 reason tasks get dropped") and maintainers
# have not declined them (R3).

from __future__ import annotations

import json
import math
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any, Callable

from contribute.scout import ALLOWED_LANGUAGES, PERMISSIVE_LICENSES, load_blocklist
from contribute.workspace import SEARCH_RATE_LIMIT_RE, SEARCH_RETRY_WAIT_SEC, is_test_path, throttle_search

LANGUAGE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "Go": (".go",),
    "Python": (".py",),
    "TypeScript": (".ts", ".tsx", ".mts", ".cts"),
    "JavaScript": (".js", ".jsx", ".mjs", ".cjs"),
    "Rust": (".rs",),
    "C++": (".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".h"),
    "Java": (".java",),
}

# GitHub search license keys → SPDX ids in scout.PERMISSIVE_LICENSES.
LICENSE_KEYS = {spdx.lower(): spdx for spdx in PERMISSIVE_LICENSES}

# Directories whose files say nothing about the project's own depth.
_NOISE_DIR_RE = re.compile(
    r"(^|/)(vendor|third_party|thirdparty|external|node_modules|dist|build|out|target|"
    r"examples?|samples?|docs?|benchmarks?|bench|scripts|tools|website|site|\.github)/",
    re.I,
)

# Depth floors: below these a repo is too thin to reach the bar.
MIN_SOURCE_FILES = 120
MIN_PACKAGES = 12
MIN_TEST_FILES = 15

# Issue labels: what marks a wanted feature, and what rules an issue out.
_FEATURE_LABEL_RE = re.compile(r"enhanc|feature|proposal|help.?wanted|accepted|approved|idea|rfc", re.I)
_EXCLUDE_LABEL_RE = re.compile(
    r"\bbug\b|question|^docs?$|documentation|wont.?fix|won't|invalid|duplicate|declined|"
    r"rejected|not.?planned|good.?first|beginner|easy|stale|wontdo|out.?of.?scope",
    re.I,
)
_UNDECIDED_LABEL_RE = re.compile(r"needs?.?(decision|discussion|triage)|discussion|undecided", re.I)
_ACCEPTED_LABEL_RE = re.compile(r"accepted|approved|help.?wanted|ready", re.I)
# Work that can't be built and graded offline in one Linux container, or that
# isn't a code feature at all: platforms, VMs, GPUs, UIs, CI, packaging, support.
_ENV_BOUND_RE = re.compile(
    r"\b(windows|macos|mac os|darwin|ios|android|arm64|gpu|cuda|rocm|vm|virtualbox|hyper-?v|"
    r"wsl|ui|ux|dashboard|frontend|browser|ci|github actions|helm chart|installer|"
    r"homebrew|packaging|website|docs?|documentation|performance|perf|flaky|"
    r"qps|latency|throughput|slow(?:er|ness)?|regression|memory leak|oom|benchmark)\b"
    r"|\b(?:drop|increase[sd]?|becomes? high)\b.*\b(?:qps|duration|latency|cpu|memory)\b"
    r"|\b(?:qps|duration|latency|cpu|memory)\b.*\b(?:drop|increase[sd]?|becomes? high)\b"
    r"|^\s*\[?(support|question|help)\]?\s*[:\]]",
    re.I,
)
_FEATURE_TITLE_RE = re.compile(r"^\s*(\[?feat|support|add|allow|implement|introduce|enable|provide)", re.I)

GhJson = Callable[[list[str]], Any]

ISSUES_QUERY = """
query($owner: String!, $name: String!, $count: Int!) {
  repository(owner: $owner, name: $name) {
    issues(first: $count, states: OPEN, orderBy: {field: COMMENTS, direction: DESC}) {
      nodes {
        number title url createdAt body
        comments { totalCount }
        reactions { totalCount }
        labels(first: 15) { nodes { name } }
        timelineItems(itemTypes: [CROSS_REFERENCED_EVENT, CONNECTED_EVENT], first: 25) {
          nodes {
            __typename
            ... on CrossReferencedEvent { source { __typename ... on PullRequest { number state } } }
            ... on ConnectedEvent { subject { __typename ... on PullRequest { number state } } }
          }
        }
      }
    }
  }
}
"""

MEASURE_WORKERS = 4  # gh calls in flight while measuring repos


def _default_gh_json(args: list[str]) -> Any:
    search = args[:1] == ["search"]
    for attempt in range(3):
        if search:
            throttle_search()  # shares the 30-a-minute search limit with ideation
        try:
            result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"gh {' '.join(args[:3])} timed out after {exc.timeout:g}s") from exc
        if result.returncode == 0:
            return json.loads(result.stdout or "null")
        if attempt == 2 or not SEARCH_RATE_LIMIT_RE.search(result.stderr or ""):
            break
        time.sleep(SEARCH_RETRY_WAIT_SEC * (attempt + 1))
    raise RuntimeError(f"gh {' '.join(args[:3])} failed: {result.stderr.strip()[:300]}")


@dataclass
class Depth:
    source_files: int = 0
    test_files: int = 0
    packages: int = 0
    subsystems: int = 0
    truncated: bool = False

    @property
    def score(self) -> float:
        """0–100: how much codebase an agent must hold to work across it."""
        if self.truncated:
            # Over GitHub's tree limit: certainly deep, but slow to build/run.
            return 90.0
        # Log scales: 120 source files is the floor, ~2,000 saturates.
        files = min(1.0, math.log(max(self.source_files, 1)) / math.log(2000))
        packages = min(1.0, math.log(max(self.packages, 1)) / math.log(150))
        subsystems = min(1.0, self.subsystems / 8)
        tests = min(1.0, self.test_files / 150)
        return round(100 * (0.35 * files + 0.30 * packages + 0.20 * subsystems + 0.15 * tests), 1)

    def too_thin(self) -> str | None:
        if self.truncated:
            return None
        if self.source_files < MIN_SOURCE_FILES:
            return f"only {self.source_files} source files (< {MIN_SOURCE_FILES})"
        if self.packages < MIN_PACKAGES:
            return f"only {self.packages} source packages (< {MIN_PACKAGES})"
        if self.test_files < MIN_TEST_FILES:
            return f"only {self.test_files} test files (< {MIN_TEST_FILES}); base tests need a real suite"
        return None


def measure_depth(paths: list[str], language: str, *, truncated: bool = False) -> Depth:
    """Depth of a repo from its file list (git tree)."""
    extensions = LANGUAGE_EXTENSIONS.get(language, ())
    depth = Depth(truncated=truncated)
    packages: set[str] = set()
    per_top: dict[str, int] = {}
    for path in paths:
        if not path.endswith(extensions) or _NOISE_DIR_RE.search(path):
            continue
        if is_test_path(path):
            depth.test_files += 1
            continue
        depth.source_files += 1
        parent = str(PurePosixPath(path).parent)
        packages.add(parent)
        top = path.split("/", 1)[0] if "/" in path else "."
        per_top[top] = per_top.get(top, 0) + 1
    depth.packages = len(packages)
    # A subsystem: a top-level directory (or, in single-root layouts like
    # src/, second-level) holding a meaningful share of the code.
    if len(per_top) <= 2:
        per_top = {}
        for path in paths:
            if path.endswith(extensions) and not _NOISE_DIR_RE.search(path) and not is_test_path(path):
                parts = path.split("/")
                if len(parts) >= 3:
                    key = "/".join(parts[:2])
                    per_top[key] = per_top.get(key, 0) + 1
    depth.subsystems = sum(1 for n in per_top.values() if n >= 10)
    return depth


@dataclass
class Opportunity:
    number: int
    title: str
    url: str
    labels: list[str]
    comments: int
    reactions: int
    body: str
    score: float
    accepted: bool


def classify_issue(raw: dict) -> Opportunity | None:
    """A wanted, undeclined feature with no PR in any state, or None."""
    labels = [label["name"] for label in (raw.get("labels") or {}).get("nodes", [])]
    if any(_EXCLUDE_LABEL_RE.search(label) for label in labels):
        return None
    if _ENV_BOUND_RE.search(raw.get("title", "")) or any(_ENV_BOUND_RE.search(label) for label in labels):
        return None
    feature = any(_FEATURE_LABEL_RE.search(label) for label in labels) or _FEATURE_TITLE_RE.search(
        raw.get("title", "")
    )
    if not feature:
        return None
    for item in (raw.get("timelineItems") or {}).get("nodes", []):
        linked = item.get("source") or item.get("subject") or {}
        if linked.get("__typename") == "PullRequest":
            return None  # R2: any PR — open, merged or closed — rules it out
    comments = (raw.get("comments") or {}).get("totalCount", 0)
    reactions = (raw.get("reactions") or {}).get("totalCount", 0)
    body = (raw.get("body") or "").strip()
    accepted = any(_ACCEPTED_LABEL_RE.search(label) for label in labels)
    undecided = any(_UNDECIDED_LABEL_RE.search(label) for label in labels)
    # Demand, maintainer acceptance and a substantive write-up; undecided
    # features risk a Scope Gate "declined/misaligned" drop.
    score = 2 * reactions + comments + min(len(body), 3000) / 300 + (15 if accepted else 0) - (20 if undecided else 0)
    return Opportunity(
        number=raw["number"],
        title=raw.get("title", ""),
        url=raw.get("url", ""),
        labels=labels,
        comments=comments,
        reactions=reactions,
        body=body[:1200],
        score=round(score, 1),
        accepted=accepted,
    )


# How slow each language's build + test loop is in our amd64-emulated dev
# containers, 0–1. Interpreted stacks start their tests in seconds; a large Rust
# workspace takes 10+ minutes cold and minutes per rebuild, every agent step.
LANGUAGE_BUILD_COST = {
    "Python": 0.1,
    "JavaScript": 0.15,
    "TypeScript": 0.25,
    "Go": 0.35,
    "Java": 0.55,
    "C++": 0.85,
    "Rust": 0.9,
}
# Score points a maximal build cost removes (depth tops out at 100).
BUILD_COST_WEIGHT = 35.0


def build_cost(language: str, depth: Depth) -> float:
    """0–1: how long building and testing this repo keeps a contribution waiting."""
    base = LANGUAGE_BUILD_COST.get(language, 0.5)
    size = 1.0 if depth.truncated else min(1.0, math.log(max(depth.source_files, 1)) / math.log(5000))
    return round(base * (0.4 + 0.6 * size), 2)


@dataclass
class RepoCandidate:
    repo: str
    language: str
    stars: int
    license: str
    pushed_at: str
    default_branch: str
    depth: Depth = field(default_factory=Depth)
    rejected: str = ""
    opportunities: list[Opportunity] = field(default_factory=list)

    @property
    def score(self) -> float:
        if self.rejected:
            return 0.0
        best = sum(sorted((o.score for o in self.opportunities), reverse=True)[:3])
        # Depth decides the ceiling; open, unclaimed feature demand helps; a slow
        # build costs hours on every contribution, so it pulls the repo down.
        return round(
            self.depth.score + min(25.0, best / 4) - BUILD_COST_WEIGHT * self.build_cost, 1
        )

    @property
    def build_cost(self) -> float:
        return build_cost(self.language, self.depth)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["score"] = self.score
        data["depth_score"] = self.depth.score
        data["build_cost"] = self.build_cost
        return data


def search_repos(
    language: str,
    *,
    min_stars: int = 500,
    max_stars: int = 60_000,
    limit: int = 30,
    sort: str = "help-wanted-issues",
    gh_json: GhJson = _default_gh_json,
    now: datetime | None = None,
) -> list[RepoCandidate]:
    """Eligible repos for ``language`` (blocklist, license, activity, forks applied).

    ``max_stars`` keeps away from the most-used repos: the FAQ warns a heavily
    used repo makes it harder to clear the duplicate check and Scope Gate.
    """
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=365)).strftime("%Y-%m-%d")
    rows = gh_json(
        [
            "search", "repos", f"pushed:>={since}",
            "--language", language,
            "--stars", f"{min_stars}..{max_stars}",
            "--archived=false",
            "--license", ",".join(sorted(LICENSE_KEYS)),
            "--sort", sort,
            "--limit", str(limit),
            "--json", "fullName,stargazersCount,license,language,pushedAt,isFork,isArchived,defaultBranch",
        ]
    ) or []
    blocked = load_blocklist()
    found = []
    for row in rows:
        slug = row["fullName"].lower()
        license_spdx = LICENSE_KEYS.get(((row.get("license") or {}).get("key") or "").lower(), "")
        if slug in blocked or row.get("isFork") or row.get("isArchived") or not license_spdx:
            continue
        if row.get("language") not in ALLOWED_LANGUAGES:
            continue
        found.append(
            RepoCandidate(
                repo=slug,
                language=row["language"],
                stars=row.get("stargazersCount", 0),
                license=license_spdx,
                pushed_at=row.get("pushedAt", ""),
                default_branch=row.get("defaultBranch") or "HEAD",
            )
        )
    return found


def fetch_depth(candidate: RepoCandidate, *, gh_json: GhJson = _default_gh_json) -> Depth:
    tree = gh_json(["api", f"repos/{candidate.repo}/git/trees/{candidate.default_branch}?recursive=1"]) or {}
    paths = [entry["path"] for entry in tree.get("tree", []) if entry.get("type") == "blob"]
    return measure_depth(paths, candidate.language, truncated=bool(tree.get("truncated")))


def fetch_opportunities(
    repo: str, *, count: int = 40, gh_json: GhJson = _default_gh_json
) -> list[Opportunity]:
    owner, name = repo.split("/", 1)
    data = gh_json(
        ["api", "graphql", "-f", f"query={ISSUES_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
         "-F", f"count={count}"]
    ) or {}
    nodes = (((data.get("data") or {}).get("repository") or {}).get("issues") or {}).get("nodes", [])
    found = [o for o in (classify_issue(node) for node in nodes) if o is not None]
    return sorted(found, key=lambda o: o.score, reverse=True)


def discover(
    languages: list[str],
    *,
    per_language: int = 15,
    min_stars: int = 500,
    max_stars: int = 60_000,
    exclude: set[str] | None = None,
    skip: set[str] | None = None,
    gh_json: GhJson = _default_gh_json,
    log: Callable[[str], None] = print,
) -> list[RepoCandidate]:
    """Search, measure and rank. Rejected repos are kept with their reason.

    ``skip`` repos (measured in an earlier round) are dropped unmeasured.
    """
    exclude = {r.lower() for r in (exclude or set())}
    skip = {r.lower() for r in (skip or set())}
    candidates: list[RepoCandidate] = []
    for language in languages:
        log(f"Searching {language} repos ({min_stars}–{max_stars} stars, active in the last year)…")
        try:
            candidates += search_repos(
                language, min_stars=min_stars, max_stars=max_stars, limit=per_language, gh_json=gh_json
            )
        except RuntimeError as exc:
            log(f"  search failed: {exc}")
    candidates = [c for c in candidates if c.repo not in skip]
    # Each repo costs two gh calls (tree, issues) of a second or more; they are
    # independent, so measure them side by side. Logs stay in ranking order.
    def measure(candidate: RepoCandidate) -> str | None:
        if candidate.repo in exclude:
            candidate.rejected = "already used by one of your contributions"
            return None
        try:
            candidate.depth = fetch_depth(candidate, gh_json=gh_json)
        except RuntimeError as exc:
            candidate.rejected = f"tree unavailable: {exc}"
            return None
        thin = candidate.depth.too_thin()
        if thin:
            candidate.rejected = thin
            return None
        note = ""
        try:
            candidate.opportunities = fetch_opportunities(candidate.repo, gh_json=gh_json)
        except RuntimeError as exc:
            note = f"  {candidate.repo}: issues unavailable ({exc})\n"
        return note + (
            f"  {candidate.repo}: depth {candidate.depth.score}, "
            f"{len(candidate.opportunities)} open feature request(s) without PRs"
        )

    with ThreadPoolExecutor(max_workers=MEASURE_WORKERS) as pool:
        for line in pool.map(measure, candidates):
            if line:
                log(line)
    return sorted(candidates, key=lambda c: c.score, reverse=True)


def discover_enough(
    need: int,
    languages: list[str],
    *,
    per_language: int = 8,
    max_per_language: int = 64,
    exclude: set[str] | None = None,
    gh_json: GhJson = _default_gh_json,
    log: Callable[[str], None] = print,
) -> list[RepoCandidate]:
    """Search GitHub wider until ``need`` usable repos turn up.

    Most top results are too thin or already used, so one fixed page can come
    back with nothing usable. Each round doubles the page and measures only the
    repos not seen yet; it stops at ``max_per_language`` or when GitHub has no
    more matches.
    """
    candidates: list[RepoCandidate] = []
    limit = per_language
    while True:
        found = discover(
            languages, per_language=limit, exclude=exclude, skip={c.repo for c in candidates},
            gh_json=gh_json, log=log,
        )
        candidates += found
        usable = sum(1 for c in candidates if not c.rejected)
        if usable >= need or not found or limit >= max_per_language:
            break
        limit = min(limit * 2, max_per_language)
        log(f"{usable} of {need} usable repo(s) so far; searching wider ({limit} per language)…")
    return sorted(candidates, key=lambda c: c.score, reverse=True)


def format_candidates(candidates: list[RepoCandidate], *, top: int = 15, issues: int = 3) -> str:
    lines = []
    ranked = [c for c in candidates if not c.rejected][:top]
    for i, c in enumerate(ranked, start=1):
        d = c.depth
        size = "huge (tree truncated)" if d.truncated else (
            f"{d.source_files} src files, {d.packages} pkgs, {d.subsystems} subsystems, {d.test_files} test files"
        )
        lines.append(f"{i:>2}. {c.repo}  [{c.language}, {c.stars}★, {c.license}]  score {c.score}")
        speed = "fast" if c.build_cost < 0.3 else "medium" if c.build_cost < 0.6 else "slow"
        lines.append(f"    {size}; {speed} build (cost {c.build_cost})")
        for o in c.opportunities[:issues]:
            tag = " (accepted)" if o.accepted else ""
            lines.append(f"    · #{o.number} {o.title[:90]}{tag}  — {o.reactions}👍 {o.comments}💬")
    rejected = [c for c in candidates if c.rejected]
    if rejected:
        lines.append(f"\n{len(rejected)} repo(s) skipped:")
        lines.extend(f"    {c.repo}: {c.rejected}" for c in rejected[:10])
    return "\n".join(lines) or "No candidates found."


CACHE_MAX_AGE = timedelta(hours=24)


def cache_path():
    from contribute.state import contributions_dir

    return contributions_dir() / "discovery.json"


def save_discovery(candidates: list[RepoCandidate], languages: list[str]) -> None:
    path = cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "at": datetime.now(timezone.utc).isoformat(),
        "languages": languages,
        "candidates": [c.to_dict() for c in candidates],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def cached_repo_ranking(
    *, languages: list[str] | None = None, now: datetime | None = None
) -> list[str] | None:
    """Ranked, non-rejected repos from a discovery run under a day old.

    None when there is no such run, or it did not search all of ``languages``.
    """
    path = cache_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(payload["at"])
        if (now or datetime.now(timezone.utc)) - at > CACHE_MAX_AGE:
            return None
        if languages and not set(languages) <= set(payload.get("languages") or []):
            return None
        # A ranking from before the language list changed can hold Rust or Go repos.
        return [
            c["repo"] for c in payload["candidates"]
            if not c.get("rejected") and c.get("language") in ALLOWED_LANGUAGES
        ]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # An interrupted write or old cache format should never prevent discovery.
        return None
