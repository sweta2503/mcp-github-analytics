"""
GitHub Analytics MCP Server — MCP 2.x production patterns demo.

This is intentionally a single-process server for local/stdio use.
It demonstrates production patterns that also transfer to remote MCP services:
  ✓ async HTTP + connection pooling + explicit timeouts
  ✓ bounded TTL cache
  ✓ rate-limit awareness (403/429 + headers)
  ✓ retry + exponential backoff for transient failures
  ✓ structured stderr logging (stdout stays reserved for MCP)
  ✓ input validation before network access
  ✓ parallel I/O with asyncio.gather
  ✓ clean startup/shutdown via MCP lifespan
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

load_dotenv()

# ── Logging ──────────────────────────────────────────────────────────────────
# Python logging defaults to stderr, which is important for stdio MCP servers:
# stdout is the protocol channel.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)  # avoid duplicate request lines
log = logging.getLogger("github-mcp")

# ── Config ───────────────────────────────────────────────────────────────────
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
BASE_URL = "https://api.github.com"
TIMEOUT = httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0)
LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10)
MAX_RETRIES = 3
RATE_LIMIT_WARN = 10
CACHE_MAX_ENTRIES = 256

_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2026-03-10",
}
if GITHUB_TOKEN:
    _HEADERS["Authorization"] = f"Bearer {GITHUB_TOKEN}"

# ── Runtime state ────────────────────────────────────────────────────────────
_client: httpx.AsyncClient | None = None
_outbound_http_requests = 0
_cache_hits = 0


@asynccontextmanager
async def app_lifespan(_server: MCPServer) -> AsyncIterator[dict[str, Any]]:
    """Create one pooled HTTP client for the server lifetime and close it cleanly."""
    global _client
    _client = httpx.AsyncClient(
        base_url=BASE_URL,
        headers=_HEADERS,
        timeout=TIMEOUT,
        limits=LIMITS,
        follow_redirects=True,
    )
    log.info("HTTP client ready (pooled connections, explicit timeouts)")
    try:
        yield {}
    finally:
        await _client.aclose()
        _client = None
        log.info("HTTP client closed")


# ── TTL cache ────────────────────────────────────────────────────────────────
@dataclass
class _CacheEntry:
    value: Any
    expires_at: float


_cache: dict[str, _CacheEntry] = {}


def _cache_key(path: str, params: dict[str, Any] | None) -> str:
    items = tuple(sorted((params or {}).items()))
    return f"{path}?{items}"


def _cache_get(key: str) -> Any | None:
    global _cache_hits
    entry = _cache.get(key)
    if entry is None:
        return None
    if time.monotonic() >= entry.expires_at:
        _cache.pop(key, None)
        return None
    _cache_hits += 1
    log.info("CACHE HIT %s", key)
    return entry.value


def _prune_cache() -> None:
    now = time.monotonic()
    expired = [key for key, entry in _cache.items() if entry.expires_at <= now]
    for key in expired:
        _cache.pop(key, None)
    while len(_cache) >= CACHE_MAX_ENTRIES:
        _cache.pop(next(iter(_cache)))


def _cache_set(key: str, value: Any, ttl: int) -> None:
    if len(_cache) >= CACHE_MAX_ENTRIES:
        _prune_cache()
    _cache[key] = _CacheEntry(value=value, expires_at=time.monotonic() + ttl)


# ── Rate-limit state ─────────────────────────────────────────────────────────
_rl_limit: int | None = None
_rl_used: int | None = None
_rl_remaining: int | None = None
_rl_reset_at: int | None = None


def _header_int(resp: httpx.Response, name: str, fallback: int | None = None) -> int | None:
    raw = resp.headers.get(name)
    if raw is None:
        return fallback
    try:
        return int(raw)
    except ValueError:
        return fallback


def _update_rate_limit(resp: httpx.Response) -> None:
    global _rl_limit, _rl_used, _rl_remaining, _rl_reset_at
    _rl_limit = _header_int(resp, "X-RateLimit-Limit", _rl_limit)
    _rl_used = _header_int(resp, "X-RateLimit-Used", _rl_used)
    _rl_remaining = _header_int(resp, "X-RateLimit-Remaining", _rl_remaining)
    _rl_reset_at = _header_int(resp, "X-RateLimit-Reset", _rl_reset_at)

    if _rl_remaining is not None and _rl_remaining <= RATE_LIMIT_WARN:
        reset_in = max(0, (_rl_reset_at or int(time.time())) - int(time.time()))
        log.warning(
            "GitHub rate limit low: %d requests left, resets in %ds",
            _rl_remaining,
            reset_in,
        )


def _github_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("message"):
            return str(body["message"])
    except Exception:
        pass
    return resp.text.strip() or resp.reason_phrase


def _rate_limit_wait(resp: httpx.Response) -> int | None:
    retry_after = _header_int(resp, "Retry-After")
    if retry_after is not None:
        return max(0, retry_after)
    remaining = _header_int(resp, "X-RateLimit-Remaining")
    reset_at = _header_int(resp, "X-RateLimit-Reset")
    if remaining == 0 and reset_at is not None:
        return max(0, reset_at - int(time.time()))
    return None


# ── Core HTTP helper ─────────────────────────────────────────────────────────
async def _get(path: str, params: dict[str, Any] | None = None, cache_ttl: int = 300) -> Any:
    global _outbound_http_requests

    key = _cache_key(path, params)
    cached = _cache_get(key)
    if cached is not None:
        return cached

    if _client is None:
        raise RuntimeError("HTTP client is not initialized; start the MCP server first")

    last_exc: Exception | None = None

    for attempt in range(1, MAX_RETRIES + 1):
        t0 = time.monotonic()
        try:
            _outbound_http_requests += 1
            resp = await _client.get(path, params=params)
            latency = (time.monotonic() - t0) * 1000
            _update_rate_limit(resp)
            log.info("GET %s → %d (%.0fms, attempt %d)", path, resp.status_code, latency, attempt)

            # GitHub statistics endpoints may return 202/204 while data is being computed.
            if resp.status_code in (202, 204):
                return None

            message = _github_message(resp)

            if resp.status_code == 404:
                raise ToolError(f"GitHub resource not found: {path}")
            if resp.status_code == 422:
                raise ToolError(f"GitHub rejected the request: {message}")

            if resp.status_code in (403, 429):
                wait = _rate_limit_wait(resp)
                rate_limited = wait is not None or "rate limit" in message.lower()
                if rate_limited:
                    wait_text = f" Retry after about {wait}s." if wait is not None else ""
                    raise ToolError(
                        "GitHub rate limit reached." + wait_text + " Add GITHUB_TOKEN for a higher primary limit."
                    )
                raise ToolError(f"GitHub denied the request ({resp.status_code}): {message}")

            if 400 <= resp.status_code < 500:
                raise ToolError(f"GitHub API error {resp.status_code}: {message}")

            resp.raise_for_status()  # 5xx reaches retry path below
            data = resp.json()
            _cache_set(key, data, ttl=cache_ttl)
            return data

        except ToolError:
            raise
        except httpx.RequestError as exc:
            latency = (time.monotonic() - t0) * 1000
            log.warning("attempt %d network failure (%.0fms): %s", attempt, latency, exc)
            last_exc = exc
        except httpx.HTTPStatusError as exc:
            # Only 5xx reaches here; 4xx was handled above.
            log.warning("attempt %d: upstream server error %d", attempt, exc.response.status_code)
            last_exc = exc

        if attempt < MAX_RETRIES:
            wait = 2 ** (attempt - 1)  # 1s, 2s; then give up after attempt 3
            log.info("RETRY in %ds…", wait)
            await asyncio.sleep(wait)

    raise ToolError(f"GitHub API unreachable after {MAX_RETRIES} attempts") from last_exc


# ── Input validation ─────────────────────────────────────────────────────────
_SLUG = re.compile(r"^[a-zA-Z0-9_.\-]{1,100}$")


def _validate(owner: str, repo: str) -> None:
    for name, value in (("owner", owner), ("repo", repo)):
        if not _SLUG.fullmatch(value):
            raise ToolError(
                f"Invalid {name} {value!r} — use letters, numbers, hyphens, underscores, or dots only."
            )


# ── MCP server ───────────────────────────────────────────────────────────────
mcp = MCPServer("github-analytics", lifespan=app_lifespan)


@mcp.tool()
async def get_repo_overview(owner: str, repo: str) -> dict:
    """Get repository stars, forks, language, description, size, and last push."""
    _validate(owner, repo)
    d = await _get(f"/repos/{owner}/{repo}", cache_ttl=300)
    return {
        "full_name": d["full_name"],
        "description": d["description"],
        "stars": d["stargazers_count"],
        "forks": d["forks_count"],
        "open_issues": d["open_issues_count"],
        "watchers": d["watchers_count"],
        "language": d["language"],
        "topics": d.get("topics", []),
        "created_at": d["created_at"],
        "last_push": d["pushed_at"],
        "size_kb": d["size"],
        "license": d["license"]["name"] if d.get("license") else None,
        "homepage": d.get("homepage"),
    }


@mcp.tool()
async def list_recent_commits(owner: str, repo: str, limit: int = 15) -> list[dict]:
    """List the most recent commits for a repository (max 30)."""
    _validate(owner, repo)
    limit = max(1, min(limit, 30))
    data = await _get(
        f"/repos/{owner}/{repo}/commits",
        params={"per_page": limit},
        cache_ttl=120,
    )
    return [
        {
            "sha": c["sha"][:7],
            "author": c["commit"]["author"]["name"],
            "message": c["commit"]["message"].split("\n")[0][:120],
            "date": c["commit"]["author"]["date"],
            "url": c["html_url"],
        }
        for c in data
    ]


@mcp.tool()
async def get_contributors(owner: str, repo: str, limit: int = 10) -> list[dict]:
    """Get top contributors ranked by commit count (max 30)."""
    _validate(owner, repo)
    limit = max(1, min(limit, 30))
    data = await _get(
        f"/repos/{owner}/{repo}/contributors",
        params={"per_page": limit},
        cache_ttl=600,
    )
    return [
        {"username": c["login"], "commits": c["contributions"], "profile": c["html_url"]}
        for c in data[:limit]
    ]


@mcp.tool()
async def list_open_issues(owner: str, repo: str, limit: int = 10, label: str = "") -> list[dict]:
    """List open issues (pull requests excluded)."""
    _validate(owner, repo)
    limit = max(1, min(limit, 30))
    params: dict[str, Any] = {"state": "open", "per_page": min(limit * 2, 60)}
    if label:
        params["labels"] = label

    data = await _get(f"/repos/{owner}/{repo}/issues", params=params, cache_ttl=120)
    issues = [item for item in data if "pull_request" not in item][:limit]
    return [
        {
            "number": item["number"],
            "title": item["title"],
            "author": item["user"]["login"],
            "labels": [tag["name"] for tag in item["labels"]],
            "comments": item["comments"],
            "created": item["created_at"],
            "url": item["html_url"],
        }
        for item in issues
    ]


@mcp.tool()
async def get_commit_activity(owner: str, repo: str) -> dict:
    """Get weekly commit activity for the last year."""
    _validate(owner, repo)
    data = await _get(f"/repos/{owner}/{repo}/stats/commit_activity", cache_ttl=1800)
    if not data:
        return {"message": "GitHub is computing repository statistics; try again shortly."}

    total = sum(week["total"] for week in data)
    peak = max(data, key=lambda week: week["total"])
    return {
        "total_commits_last_year": total,
        "avg_commits_per_week": round(total / 52, 1),
        "peak_week_commits": peak["total"],
        "last_12_weeks": [
            {"week_unix": week["week"], "commits": week["total"]}
            for week in data[-12:]
        ],
    }


@mcp.tool()
async def compare_repos(owner1: str, repo1: str, owner2: str, repo2: str) -> dict:
    """Compare two GitHub repositories side by side."""
    _validate(owner1, repo1)
    _validate(owner2, repo2)

    a, b = await asyncio.gather(
        _get(f"/repos/{owner1}/{repo1}", cache_ttl=300),
        _get(f"/repos/{owner2}/{repo2}", cache_ttl=300),
    )

    def extract(data: dict) -> dict:
        return {
            "full_name": data["full_name"],
            "stars": data["stargazers_count"],
            "forks": data["forks_count"],
            "open_issues": data["open_issues_count"],
            "language": data["language"],
            "last_push": data["pushed_at"],
        }

    return {"repo_a": extract(a), "repo_b": extract(b)}


@mcp.tool()
async def get_rate_limit_status() -> dict:
    """Check GitHub rate-limit status plus this server process's local cache/network counters."""
    data = await _get("/rate_limit", cache_ttl=30)
    core = data["resources"]["core"]
    return {
        "limit": core["limit"],
        "used": core["used"],
        "remaining": core["remaining"],
        "reset_at": core["reset"],
        "resets_in_seconds": max(0, core["reset"] - int(time.time())),
        "server_outbound_http_requests": _outbound_http_requests,
        "server_cache_hits": _cache_hits,
    }


if __name__ == "__main__":
    auth_mode = "token" if GITHUB_TOKEN else "unauthenticated"
    log.info("Starting GitHub Analytics MCP server (%s)", auth_mode)
    mcp.run()
