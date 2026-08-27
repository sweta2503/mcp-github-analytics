import asyncio
import json
import time


async def main():
    from server import (
        compare_repos,
        get_rate_limit_status,
        get_repo_overview,
        list_recent_commits,
    )

    DIVIDER = "─" * 52

    # ── 1. Basic tool call ────────────────────────────────
    print(f"\n{DIVIDER}")
    print("  Tool 1: get_repo_overview — facebook/react")
    print(DIVIDER)
    result = await get_repo_overview("facebook", "react")
    print(json.dumps(result, indent=2))

    # ── 2. Same call again — should be a cache hit ────────
    print(f"\n{DIVIDER}")
    print("  Same call again (watch the server log on the left)")
    print(DIVIDER)
    t0 = time.monotonic()
    await get_repo_overview("facebook", "react")
    elapsed = (time.monotonic() - t0) * 1000
    print(f"  Returned in {elapsed:.1f}ms  ← cache hit, zero API calls")

    # ── 3. Parallel requests via asyncio.gather ───────────
    print(f"\n{DIVIDER}")
    print("  Tool 2: compare_repos — React vs Vue (parallel)")
    print(DIVIDER)
    t0 = time.monotonic()
    result = await compare_repos("facebook", "react", "vuejs", "vue")
    elapsed = (time.monotonic() - t0) * 1000
    print(json.dumps(result, indent=2))
    print(f"\n  Both repos fetched in {elapsed:.0f}ms  ← asyncio.gather")

    # ── 4. Recent commits ─────────────────────────────────
    print(f"\n{DIVIDER}")
    print("  Tool 3: list_recent_commits — vuejs/core")
    print(DIVIDER)
    result = await list_recent_commits("vuejs", "core", limit=5)
    print(json.dumps(result, indent=2))

    # ── 5. Rate limit status — proof caching saved calls ──
    print(f"\n{DIVIDER}")
    print("  Tool 4: get_rate_limit_status")
    print(DIVIDER)
    result = await get_rate_limit_status()
    print(json.dumps(result, indent=2))
    used = result["used"]
    remaining = result["remaining"]
    print(f"\n  Used {used} of {used + remaining} requests this window.")
    print("  Most calls were served from cache — not counted here.")
    print(f"{DIVIDER}\n")


if __name__ == "__main__":
    asyncio.run(main())
