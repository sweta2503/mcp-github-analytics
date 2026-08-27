"""
GitHub Analytics MCP Server — Production Grade

Production patterns demonstrated:
  ✓ Async HTTP with httpx  — connection pooling, configurable timeouts
  ✓ TTL response cache     — avoids redundant API calls for the same data
  ✓ Rate-limit awareness   — reads X-RateLimit-Remaining, warns before hitting 0
  ✓ Retry + backoff        — 3 attempts with exponential wait on 5xx / timeout
  ✓ Structured logging     — every API call logged with method, path, latency, status
  ✓ Input validation       — catches bad owner/repo before touching the network
"""

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer

load_dotenv()

# ── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("github-mcp")

# ── Config ───────────────────────────────────────────────────────────────────

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
BASE_URL      = "https://api.github.com"
TIMEOUT       = httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0)
MAX_RETRIES   = 3
RATE_LIMIT_WARN = 10          # warn when this many requests remain

# ── HTTP client (module-level, connection-pooled) ────────────────────────────

_headers = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
if GITHUB_TOKEN:
    _headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"

_client = httpx.AsyncClient(base_url=BASE_URL, headers=_headers, timeout=TIMEOUT, follow_redirects=True)

# ── TTL cache ────────────────────────────────────────────────────────────────

@dataclass
class _CacheEntry:
    value: Any
    expires_at: float

_cache: dict[str, _CacheEntry] = {}

def _cache_get(key: str) -> Any | None:
    entry = _cache.get(key)
    if entry and time.monotonic() < entry.expires_at:
        log.debug("cache hit: %s", key)
        return entry.value
    return None

def _cache_set(key: str, value: Any, ttl: int) -> None:
    _cache[key] = _CacheEntry(value=value, expires_at=time.monotonic() + ttl)

# ── Rate-limit state ─────────────────────────────────────────────────────────

_rl_remaining: int = 60
_rl_reset_at:  int = 0

def _update_rate_limit(resp: httpx.Response) -> None:
    global _rl_remaining, _rl_reset_at
    _rl_remaining = int(resp.headers.get("X-RateLimit-Remaining", _rl_remaining))
    _rl_reset_at  = int(resp.headers.get("X-RateLimit-Reset",     _rl_reset_at))
    if _rl_remaining <= RATE_LIMIT_WARN:
        reset_in = max(0, _rl_reset_at - int(time.time()))
        log.warning("GitHub rate limit low: %d requests left, resets in %ds", _rl_remaining, reset_in)

# ── Core HTTP helper ─────────────────────────────────────────────────────────

async def _get(path: str, params: dict | None = None, cache_ttl: int = 300) -> Any:
    cache_key = f"{path}?{params}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    last_exc: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        t0 = time.monotonic()
        try:
            resp = await _client.get(path, params=params)
            latency = (time.monotonic() - t0) * 1000
            _update_rate_limit(resp)
            log.info("GET %s → %d  (%.0fms, attempt %d)", path, resp.status_code, latency, attempt)

            if resp.status_code == 404:
                raise ValueError(f"Not found: {path}")
            if resp.status_code == 403:
                reset_in = max(0, _rl_reset_at - int(time.time()))
                raise ValueError(f"GitHub rate limit exceeded — resets in {reset_in}s. Set GITHUB_TOKEN for 5,000 req/hour.")
            if resp.status_code == 422:
                raise ValueError(f"Invalid request: {resp.json().get('message', 'unprocessable')}")

            resp.raise_for_status()
            data = resp.json()
            _cache_set(cache_key, data, ttl=cache_ttl)
            return data

        except (httpx.TimeoutException, httpx.ConnectError) as exc:
            latency = (time.monotonic() - t0) * 1000
            log.warning("attempt %d failed (%.0fms): %s", attempt, latency, exc)
            last_exc = exc
        except (httpx.HTTPStatusError,) as exc:
            if exc.response.status_code < 500:
                raise
            log.warning("attempt %d: server error %d", attempt, exc.response.status_code)
            last_exc = exc

        if attempt < MAX_RETRIES:
            wait = 2 ** (attempt - 1)   # 1s, 2s, 4s
            log.info("retrying in %ds…", wait)
            await asyncio.sleep(wait)

    raise RuntimeError(f"GitHub API unreachable after {MAX_RETRIES} attempts: {last_exc}")

# ── Input validation ─────────────────────────────────────────────────────────

_SLUG = re.compile(r"^[a-zA-Z0-9_.\-]{1,100}$")

def _validate(owner: str, repo: str) -> None:
    for name, val in [("owner", owner), ("repo", repo)]:
        if not _SLUG.match(val):
            raise ValueError(f"Invalid {name} '{val}' — use alphanumeric characters, hyphens, underscores, or dots only.")

# ── MCP server ───────────────────────────────────────────────────────────────

mcp = MCPServer("github-analytics")


@mcp.tool()
async def get_repo_overview(owner: str, repo: str) -> dict:
    """
    Get a full overview of a GitHub repository — stars, forks, language,
    description, size, and last push date.

    Args:
        owner: GitHub username or org (e.g. 'facebook')
        repo:  Repository name (e.g. 'react')
    """
    _validate(owner, repo)
    d = await _get(f"/repos/{owner}/{repo}", cache_ttl=300)
    return {
        "full_name":   d["full_name"],
        "description": d["description"],
        "stars":       d["stargazers_count"],
        "forks":       d["forks_count"],
        "open_issues": d["open_issues_count"],
        "watchers":    d["watchers_count"],
        "language":    d["language"],
        "topics":      d.get("topics", []),
        "created_at":  d["created_at"],
        "last_push":   d["pushed_at"],
        "size_kb":     d["size"],
        "license":     d["license"]["name"] if d.get("license") else None,
        "homepage":    d.get("homepage"),
    }


@mcp.tool()
async def list_recent_commits(owner: str, repo: str, limit: int = 15) -> list[dict]:
    """
    List the most recent commits for a repository.

    Args:
        owner: GitHub username or org
        repo:  Repository name
        limit: Number of commits to return (max 30)
    """
    _validate(owner, repo)
    data = await _get(
        f"/repos/{owner}/{repo}/commits",
        params={"per_page": min(limit, 30)},
        cache_ttl=120,
    )
    return [
        {
            "sha":     c["sha"][:7],
            "author":  c["commit"]["author"]["name"],
            "message": c["commit"]["message"].split("\n")[0][:120],
            "date":    c["commit"]["author"]["date"],
            "url":     c["html_url"],
        }
        for c in data
    ]


@mcp.tool()
async def get_contributors(owner: str, repo: str, limit: int = 10) -> list[dict]:
    """
    Get the top contributors ranked by number of commits.

    Args:
        owner: GitHub username or org
        repo:  Repository name
        limit: Number of contributors to return (max 30)
    """
    _validate(owner, repo)
    data = await _get(
        f"/repos/{owner}/{repo}/contributors",
        params={"per_page": min(limit, 30)},
        cache_ttl=600,
    )
    return [
        {
            "username": c["login"],
            "commits":  c["contributions"],
            "profile":  c["html_url"],
        }
        for c in data[:limit]
    ]


@mcp.tool()
async def list_open_issues(
    owner: str, repo: str, limit: int = 10, label: str = ""
) -> list[dict]:
    """
    List open issues for a repository (pull requests excluded).

    Args:
        owner: GitHub username or org
        repo:  Repository name
        limit: Number of issues to return (max 30)
        label: Optional label filter (e.g. 'bug', 'good first issue')
    """
    _validate(owner, repo)
    params: dict[str, Any] = {"state": "open", "per_page": min(limit * 2, 60)}
    if label:
        params["labels"] = label

    data = await _get(f"/repos/{owner}/{repo}/issues", params=params, cache_ttl=120)
    issues = [i for i in data if "pull_request" not in i][:limit]

    return [
        {
            "number":   i["number"],
            "title":    i["title"],
            "author":   i["user"]["login"],
            "labels":   [la["name"] for la in i["labels"]],
            "comments": i["comments"],
            "created":  i["created_at"],
            "url":      i["html_url"],
        }
        for i in issues
    ]


@mcp.tool()
async def get_commit_activity(owner: str, repo: str) -> dict:
    """
    Get weekly commit activity for the past year — total, weekly average,
    peak week, and the last 12 weeks broken down.

    Args:
        owner: GitHub username or org
        repo:  Repository name
    """
    _validate(owner, repo)
    data = await _get(
        f"/repos/{owner}/{repo}/stats/commit_activity",
        cache_ttl=1800,
    )
    if not data:
        return {"message": "GitHub is computing stats — wait 30s and try again"}

    total = sum(w["total"] for w in data)
    peak  = max(data, key=lambda w: w["total"])

    return {
        "total_commits_last_year": total,
        "avg_commits_per_week":    round(total / 52, 1),
        "peak_week_commits":       peak["total"],
        "last_12_weeks": [
            {"week_unix": w["week"], "commits": w["total"]}
            for w in data[-12:]
        ],
    }


@mcp.tool()
async def compare_repos(
    owner1: str, repo1: str, owner2: str, repo2: str
) -> dict:
    """
    Compare two GitHub repositories side by side — stars, forks,
    open issues, language, and last activity.

    Args:
        owner1: First repo owner
        repo1:  First repo name
        owner2: Second repo owner
        repo2:  Second repo name
    """
    _validate(owner1, repo1)
    _validate(owner2, repo2)

    a, b = await asyncio.gather(
        _get(f"/repos/{owner1}/{repo1}", cache_ttl=300),
        _get(f"/repos/{owner2}/{repo2}", cache_ttl=300),
    )

    def _extract(d: dict) -> dict:
        return {
            "full_name":   d["full_name"],
            "stars":       d["stargazers_count"],
            "forks":       d["forks_count"],
            "open_issues": d["open_issues_count"],
            "language":    d["language"],
            "last_push":   d["pushed_at"],
        }

    return {"repo_a": _extract(a), "repo_b": _extract(b)}


@mcp.tool()
async def get_rate_limit_status() -> dict:
    """
    Check your current GitHub API rate limit — how many requests remain
    and when the limit resets.
    """
    data = await _get("/rate_limit", cache_ttl=30)
    core = data["resources"]["core"]
    return {
        "limit":     core["limit"],
        "used":      core["used"],
        "remaining": core["remaining"],
        "reset_at":  core["reset"],
        "resets_in_seconds": max(0, core["reset"] - int(time.time())),
    }


# ── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    log.info("Starting GitHub Analytics MCP server")
    mcp.run()
