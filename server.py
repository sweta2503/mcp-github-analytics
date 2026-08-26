"""
GitHub Analytics MCP Server

Gives Claude the ability to analyze any public GitHub repository:
  - repo overview (stars, forks, language, description)
  - recent commits
  - top contributors
  - open issues
  - weekly commit activity

Usage (Claude Desktop):
  Add this server to your claude_desktop_config.json (see README)
  then ask Claude: "Analyze the repo facebook/react for me"

Environment:
  GITHUB_TOKEN  optional — raises rate limit from 60 to 5000 req/hour
"""

import os

import requests
from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer

load_dotenv()

mcp = MCPServer("github-analytics")

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
_HEADERS = {"Authorization": f"Bearer {GITHUB_TOKEN}"} if GITHUB_TOKEN else {}
_BASE = "https://api.github.com"


def _get(path: str, params: dict | None = None) -> dict | list:
    url = f"{_BASE}{path}"
    r = requests.get(url, headers=_HEADERS, params=params, timeout=10)
    if r.status_code == 404:
        raise ValueError(f"Repository not found: {path}")
    if r.status_code == 403:
        raise ValueError("GitHub rate limit hit — set GITHUB_TOKEN for 5000 req/hour")
    r.raise_for_status()
    return r.json()


# ── Tools ────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_repo_overview(owner: str, repo: str) -> dict:
    """
    Get a full overview of a GitHub repository — stars, forks, language,
    description, size, and last push date.

    Args:
        owner: GitHub username or org (e.g. 'facebook')
        repo:  Repository name (e.g. 'react')
    """
    d = _get(f"/repos/{owner}/{repo}")
    return {
        "full_name":    d["full_name"],
        "description":  d["description"],
        "stars":        d["stargazers_count"],
        "forks":        d["forks_count"],
        "open_issues":  d["open_issues_count"],
        "watchers":     d["watchers_count"],
        "language":     d["language"],
        "topics":       d.get("topics", []),
        "created_at":   d["created_at"],
        "last_push":    d["pushed_at"],
        "size_kb":      d["size"],
        "license":      d["license"]["name"] if d.get("license") else None,
        "homepage":     d.get("homepage"),
    }


@mcp.tool()
def list_recent_commits(owner: str, repo: str, limit: int = 15) -> list[dict]:
    """
    List the most recent commits for a repository.

    Args:
        owner: GitHub username or org
        repo:  Repository name
        limit: Number of commits to return (max 30)
    """
    data = _get(f"/repos/{owner}/{repo}/commits", params={"per_page": min(limit, 30)})
    return [
        {
            "sha":     c["sha"][:7],
            "author":  c["commit"]["author"]["name"],
            "email":   c["commit"]["author"]["email"],
            "message": c["commit"]["message"].split("\n")[0][:120],
            "date":    c["commit"]["author"]["date"],
            "url":     c["html_url"],
        }
        for c in data
    ]


@mcp.tool()
def get_contributors(owner: str, repo: str, limit: int = 10) -> list[dict]:
    """
    Get the top contributors ranked by number of commits.

    Args:
        owner: GitHub username or org
        repo:  Repository name
        limit: Number of contributors to return (max 30)
    """
    data = _get(f"/repos/{owner}/{repo}/contributors", params={"per_page": min(limit, 30)})
    return [
        {
            "username":  c["login"],
            "commits":   c["contributions"],
            "profile":   c["html_url"],
            "avatar":    c["avatar_url"],
        }
        for c in data[:limit]
    ]


@mcp.tool()
def list_open_issues(owner: str, repo: str, limit: int = 10, label: str = "") -> list[dict]:
    """
    List open issues for a repository (excludes pull requests).

    Args:
        owner: GitHub username or org
        repo:  Repository name
        limit: Number of issues to return (max 30)
        label: Optional label to filter by (e.g. 'bug', 'enhancement')
    """
    params = {"state": "open", "per_page": min(limit * 2, 60)}
    if label:
        params["labels"] = label

    data = _get(f"/repos/{owner}/{repo}/issues", params=params)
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
def get_commit_activity(owner: str, repo: str) -> dict:
    """
    Get weekly commit activity for the past year.
    Returns total commits, weekly average, and a breakdown of the last 12 weeks.

    Args:
        owner: GitHub username or org
        repo:  Repository name
    """
    data = _get(f"/repos/{owner}/{repo}/stats/commit_activity")
    if not data:
        return {"message": "GitHub is computing stats — wait 30s and try again"}

    total = sum(w["total"] for w in data)
    avg   = round(total / 52, 1)

    last_12 = [
        {"week_unix": w["week"], "commits": w["total"]}
        for w in data[-12:]
    ]

    peak = max(data, key=lambda w: w["total"])

    return {
        "total_commits_last_year": total,
        "avg_commits_per_week":    avg,
        "peak_week_commits":       peak["total"],
        "peak_week_unix":          peak["week"],
        "last_12_weeks":           last_12,
    }


@mcp.tool()
def compare_repos(owner1: str, repo1: str, owner2: str, repo2: str) -> dict:
    """
    Compare two GitHub repositories side by side — stars, forks,
    issues, language, and last activity.

    Args:
        owner1: First repo owner
        repo1:  First repo name
        owner2: Second repo owner
        repo2:  Second repo name
    """
    a = _get(f"/repos/{owner1}/{repo1}")
    b = _get(f"/repos/{owner2}/{repo2}")

    def extract(d: dict) -> dict:
        return {
            "full_name":   d["full_name"],
            "stars":       d["stargazers_count"],
            "forks":       d["forks_count"],
            "open_issues": d["open_issues_count"],
            "language":    d["language"],
            "last_push":   d["pushed_at"],
        }

    return {"repo_a": extract(a), "repo_b": extract(b)}


# ── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run()
