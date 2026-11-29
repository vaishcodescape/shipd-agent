# Find repositories that can become an Olympus submission.
#
# Search starts at the 500-star minimum and climbs through star bands that
# stop at the ceiling. Within a band, results are ordered by recent activity.
# A repository above the ceiling is left out: its contributor slots are full
# and the duplicate check rejects the idea.

from __future__ import annotations

import json
import math
import re
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any, Callable

from review.rubric_defaults import OLYMPUS_MIN_REPO_STARS

from contribute.scout import (
    ALLOWED_LANGUAGES,
    PERMISSIVE_LICENSES,
    load_blocklist,
    max_submittable_stars,
)

LANGUAGE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "Go": (".go",),
    "Python": (".py",),
    "TypeScript": (".ts", ".tsx", ".mts", ".cts"),
    "JavaScript": (".js", ".jsx", ".mjs", ".cjs"),
    "Rust": (".rs",),
    "C++": (".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".h"),
    "Java": (".java",),
}

LICENSE_KEYS = {spdx.lower(): spdx for spdx in PERMISSIVE_LICENSES}
DEFAULT_LANGUAGES = ("Python", "TypeScript")
# Edges of the search. The walk starts at the least popular band and climbs
# only while it still needs a repository deep enough to grade.
BAND_EDGES = (OLYMPUS_MIN_REPO_STARS, 2_000, 5_000, 8_000)
SEARCH_SORT = "updated"

MIN_SOURCE_FILES = 120
MIN_PACKAGES = 12
MIN_TEST_FILES = 15
MEASURE_WORKERS = 4
SEARCH_PER_MINUTE = 20
SEARCH_RETRY_WAIT_SEC = 30

LANGUAGE_BUILD_COST = {
    "Python": 0.1,
    "JavaScript": 0.15,
    "TypeScript": 0.25,
    "Go": 0.35,
    "Java": 0.55,
    "C++": 0.85,
    "Rust": 0.9,
}
BUILD_COST_WEIGHT = 35.0
# Points removed as a repository approaches the star ceiling. Depth still
# decides whether a codebase can carry a long task; this only breaks ties
# toward the less popular repository.
POPULARITY_WEIGHT = 20.0

_NOISE_DIR_RE = re.compile(
    r"(^|/)(vendor|third_party|thirdparty|external|node_modules|dist|build|out|target|"
    r"examples?|samples?|docs?|benchmarks?|bench|scripts|tools|website|site|\.github)/",
    re.I,
)
_TEST_PATH_RE = re.compile(
    r"(^test\.sh$)|(^|/)(tests?|__tests__|spec|specs|testdata|test_data|fixtures)/"
    r"|(^|/)test_[^/]+$|_test\.[a-z]+$|\.(test|spec)\.[a-z]+$|Tests?\.(java|kt)$|(^|/)conftest\.py$",
    re.I,
)
_FEATURE_LABEL_RE = re.compile(r"enhanc|feature|proposal|help.?wanted|accepted|approved|idea|rfc", re.I)
_EXCLUDE_LABEL_RE = re.compile(
    r"\bbug\b|question|^docs?$|documentation|wont.?fix|won't|invalid|duplicate|declined|"
    r"rejected|not.?planned|good.?first|beginner|easy|stale|wontdo|out.?of.?scope",
    re.I,
)
_UNDECIDED_LABEL_RE = re.compile(r"needs?.?(decision|discussion|triage)|discussion|undecided", re.I)
_ACCEPTED_LABEL_RE = re.compile(r"accepted|approved|help.?wanted|ready", re.I)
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
_RATE_LIMIT_RE = re.compile(r"rate limit|HTTP 403|HTTP 429", re.I)

_search_lock = threading.Lock()
_search_times: deque[float] = deque()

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


def is_test_path(path: str) -> bool:
    return bool(_TEST_PATH_RE.search(path.replace("\\", "/")))


def _throttle_search() -> None:
    with _search_lock:
        while True:
            now = time.monotonic()
            while _search_times and now - _search_times[0] >= 60:
                _search_times.popleft()
            if len(_search_times) < SEARCH_PER_MINUTE:
                _search_times.append(now)
                return
            time.sleep(60 - (now - _search_times[0]) + 0.5)


def _default_gh_json(args: list[str]) -> Any:
    search = args[:1] == ["search"]
    last_error = ""
    for attempt in range(3):
        if search:
            _throttle_search()
        try:
            result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
        except FileNotFoundError as exc:
            raise RuntimeError("GitHub CLI `gh` not found; install it and run `gh auth login`.") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"gh {' '.join(args[:3])} timed out after {exc.timeout:g}s") from exc
        if result.returncode == 0:
            return json.loads(result.stdout or "null")
        last_error = (result.stderr or "").strip()
        if attempt == 2 or not _RATE_LIMIT_RE.search(last_error):
            break
        time.sleep(SEARCH_RETRY_WAIT_SEC * (attempt + 1))
    raise RuntimeError(f"gh {' '.join(args[:3])} failed: {last_error[:300]}")


def star_bands(ceiling: int | None = None) -> tuple[tuple[int, int], ...]:
    """Star ranges from the minimum up to, and not beyond, the ceiling."""
    limit = max_submittable_stars() if ceiling is None else max(ceiling, OLYMPUS_MIN_REPO_STARS)
    edges = [edge for edge in BAND_EDGES if edge < limit]
    edges.append(limit)
    bands = []
    for index, (low, high) in enumerate(zip(edges, edges[1:])):
        start = low if index == 0 else low + 1
        if start <= high:
            bands.append((start, high))
    return tuple(bands)


def popularity_penalty(stars: int) -> float:
    """0 at the 500-star floor and 1 at the ceiling."""
    floor = math.log(OLYMPUS_MIN_REPO_STARS)
    cap = math.log(max(max_submittable_stars(), OLYMPUS_MIN_REPO_STARS + 1))
    if cap <= floor:
        return 0.0
    return min(1.0, max(0.0, (math.log(max(stars, 1)) - floor) / (cap - floor)))


@dataclass
class Depth:
    source_files: int = 0
    test_files: int = 0
    packages: int = 0
    subsystems: int = 0
    truncated: bool = False

    @property
    def score(self) -> float:
        """0–100: how much of the codebase an agent must hold to work across it."""
        files = min(1.0, math.log(max(self.source_files, 1)) / math.log(2000))
        packages = min(1.0, math.log(max(self.packages, 1)) / math.log(150))
        subsystems = min(1.0, self.subsystems / 8)
        tests = min(1.0, self.test_files / 150)
        return round(100 * (0.35 * files + 0.30 * packages + 0.20 * subsystems + 0.15 * tests), 1)

    def too_thin(self) -> str | None:
        if self.truncated:
            return "repository is too large to clone and grade offline"
        if self.source_files < MIN_SOURCE_FILES:
            return f"only {self.source_files} source files (< {MIN_SOURCE_FILES})"
        if self.packages < MIN_PACKAGES:
            return f"only {self.packages} source packages (< {MIN_PACKAGES})"
        if self.test_files < MIN_TEST_FILES:
            return f"only {self.test_files} test files (< {MIN_TEST_FILES}); base tests need a real suite"
        return None


def measure_depth(paths: list[str], language: str, *, truncated: bool = False) -> Depth:
    """Depth of a repository from its file list."""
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
        packages.add(str(PurePosixPath(path).parent))
        top = path.split("/", 1)[0] if "/" in path else "."
        per_top[top] = per_top.get(top, 0) + 1
    depth.packages = len(packages)
    if len(per_top) <= 2:
        per_top = {}
        for path in paths:
            if path.endswith(extensions) and not _NOISE_DIR_RE.search(path) and not is_test_path(path):
                parts = path.split("/")
                if len(parts) >= 3:
                    key = "/".join(parts[:2])
                    per_top[key] = per_top.get(key, 0) + 1
    depth.subsystems = sum(1 for count in per_top.values() if count >= 10)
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
    """A wanted, undeclined feature with no pull request in any state, or None."""
    labels = [label["name"] for label in (raw.get("labels") or {}).get("nodes", [])]
    title = raw.get("title", "")
    if any(_EXCLUDE_LABEL_RE.search(label) for label in labels):
        return None
    if _ENV_BOUND_RE.search(title) or any(_ENV_BOUND_RE.search(label) for label in labels):
        return None
    feature = any(_FEATURE_LABEL_RE.search(label) for label in labels) or _FEATURE_TITLE_RE.search(title)
    if not feature:
        return None
    for item in (raw.get("timelineItems") or {}).get("nodes", []):
        linked = item.get("source") or item.get("subject") or {}
        if linked.get("__typename") == "PullRequest":
            return None
    comments = (raw.get("comments") or {}).get("totalCount", 0)
    reactions = (raw.get("reactions") or {}).get("totalCount", 0)
    body = (raw.get("body") or "").strip()
    accepted = any(_ACCEPTED_LABEL_RE.search(label) for label in labels)
    undecided = any(_UNDECIDED_LABEL_RE.search(label) for label in labels)
    score = (
        2 * reactions + comments + min(len(body), 3000) / 300
        + (15 if accepted else 0) - (20 if undecided else 0)
    )
    return Opportunity(
        number=raw["number"],
        title=title,
        url=raw.get("url", ""),
        labels=labels,
        comments=comments,
        reactions=reactions,
        body=body[:1200],
        score=round(score, 1),
        accepted=accepted,
    )


def build_cost(language: str, depth: Depth) -> float:
    """0–1: how long building and testing this repository keeps a contribution waiting."""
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
        demand = sum(sorted((item.score for item in self.opportunities), reverse=True)[:3])
        return round(
            self.depth.score
            + min(25.0, demand / 4)
            - BUILD_COST_WEIGHT * self.build_cost
            - POPULARITY_WEIGHT * popularity_penalty(self.stars),
            1,
        )

    @property
    def build_cost(self) -> float:
        return build_cost(self.language, self.depth)


def submission_view(candidate: RepoCandidate) -> dict[str, Any]:
    """The fields a caller needs in order to pin the repository and choose an idea."""
    depth = candidate.depth
    ceiling = max_submittable_stars()
    return {
        "repo": candidate.repo,
        "language": candidate.language,
        "stars": candidate.stars,
        "license": candidate.license,
        "default_branch": candidate.default_branch,
        "score": candidate.score,
        "why": (
            f"{candidate.stars} stars, under the {ceiling} ceiling; "
            f"{depth.source_files} source files across {depth.packages} packages."
        ),
        "depth": {
            "source_files": depth.source_files,
            "packages": depth.packages,
            "subsystems": depth.subsystems,
            "test_files": depth.test_files,
        },
        "opportunities": [
            {"number": item.number, "title": item.title, "url": item.url, "accepted": item.accepted}
            for item in candidate.opportunities[:3]
        ],
    }


def _checked_languages(languages: list[str] | None) -> list[str]:
    chosen = []
    for language in languages or DEFAULT_LANGUAGES:
        if language not in chosen:
            chosen.append(language)
    if not chosen:
        chosen = list(DEFAULT_LANGUAGES)
    unknown = [language for language in chosen if language not in ALLOWED_LANGUAGES]
    if unknown:
        raise ValueError(
            "Unsupported language(s): " + ", ".join(unknown)
            + ". Use " + ", ".join(ALLOWED_LANGUAGES) + "."
        )
    return chosen


def search_repos(
    language: str,
    *,
    min_stars: int = OLYMPUS_MIN_REPO_STARS,
    max_stars: int | None = None,
    limit: int = 8,
    gh_json: GhJson = _default_gh_json,
    now: datetime | None = None,
) -> list[RepoCandidate]:
    """Eligible repositories in one star band.

    The requested ceiling is clamped. A search for the most popular projects
    still stops at the star ceiling.
    """
    ceiling = max_submittable_stars()
    high = ceiling if max_stars is None else min(max_stars, ceiling)
    low = max(min_stars, OLYMPUS_MIN_REPO_STARS)
    if language not in ALLOWED_LANGUAGES or low > high:
        return []
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=365)).strftime("%Y-%m-%d")
    rows = gh_json(
        [
            "search", "repos", f"pushed:>={since}",
            "--language", language,
            "--stars", f"{low}..{high}",
            "--archived=false",
            "--license", ",".join(sorted(LICENSE_KEYS)),
            "--sort", SEARCH_SORT,
            "--limit", str(limit),
            "--json", "fullName,stargazersCount,license,language,pushedAt,isFork,isArchived,defaultBranch",
        ]
    ) or []
    blocked = load_blocklist()
    found = []
    for row in rows:
        slug = str(row.get("fullName") or "").lower()
        stars = int(row.get("stargazersCount") or 0)
        license_spdx = LICENSE_KEYS.get(((row.get("license") or {}).get("key") or "").lower(), "")
        if not slug or stars < low or stars > high:
            continue
        if slug in blocked or row.get("isFork") or row.get("isArchived") or not license_spdx:
            continue
        if row.get("language") != language:
            continue
        found.append(
            RepoCandidate(
                repo=slug,
                language=row["language"],
                stars=stars,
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


def fetch_opportunities(repo: str, *, count: int = 40, gh_json: GhJson = _default_gh_json) -> list[Opportunity]:
    owner, name = repo.split("/", 1)
    data = gh_json(
        [
            "api", "graphql", "-f", f"query={ISSUES_QUERY}",
            "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"count={count}",
        ]
    ) or {}
    nodes = (((data.get("data") or {}).get("repository") or {}).get("issues") or {}).get("nodes", [])
    found = [item for item in (classify_issue(node) for node in nodes) if item is not None]
    return sorted(found, key=lambda item: item.score, reverse=True)


def _measure(batch: list[RepoCandidate], gh_json: GhJson, log: Callable[[str], None]) -> None:
    def measure(candidate: RepoCandidate) -> str | None:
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
        return (
            note + f"  {candidate.repo}: {candidate.stars} stars, depth {candidate.depth.score}, "
            f"{len(candidate.opportunities)} open feature request(s) without PRs"
        )

    if not batch:
        return
    with ThreadPoolExecutor(max_workers=MEASURE_WORKERS) as pool:
        for line in pool.map(measure, batch):
            if line:
                log(line)


def find_submittable_repos(
    languages: list[str] | None = None,
    *,
    need: int = 5,
    per_band: int = 8,
    exclude: set[str] | None = None,
    gh_json: GhJson = _default_gh_json,
    log: Callable[[str], None] = lambda _message: None,
    now: datetime | None = None,
) -> list[RepoCandidate]:
    """Search the least popular eligible band first, then climb toward the ceiling.

    Stops once ``need`` repositories are deep enough to grade. A very popular
    repository is never requested.
    """
    chosen = _checked_languages(languages)
    skip = {repo.lower() for repo in (exclude or set())}
    seen: set[str] = set()
    candidates: list[RepoCandidate] = []
    errors: list[str] = []

    def usable() -> int:
        return sum(1 for candidate in candidates if not candidate.rejected)

    for low, high in star_bands():
        if usable() >= need:
            break
        for language in chosen:
            if usable() >= need:
                break
            log(f"Searching {language} repositories with {low}–{high} stars…")
            try:
                batch = search_repos(
                    language, min_stars=low, max_stars=high, limit=per_band, gh_json=gh_json, now=now,
                )
            except RuntimeError as exc:
                errors.append(str(exc))
                log(f"  search failed: {exc}")
                continue
            fresh = [candidate for candidate in batch if candidate.repo not in seen]
            for candidate in fresh:
                seen.add(candidate.repo)
                if candidate.repo in skip:
                    candidate.rejected = "already used by one of your contributions"
            _measure([candidate for candidate in fresh if not candidate.rejected], gh_json, log)
            candidates.extend(fresh)
    if not candidates and errors:
        raise RuntimeError(errors[-1])
    return sorted(candidates, key=lambda candidate: (-candidate.score, candidate.stars))
