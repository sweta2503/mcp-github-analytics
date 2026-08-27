"""Real MCP demo client.

Unlike importing server functions directly, this script launches server.py as an MCP
stdio subprocess and calls its tools through the actual MCP protocol.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

ROOT = Path(__file__).resolve().parent
DIVIDER = "─" * 64


def _payload(result: Any) -> Any:
    if getattr(result, "is_error", False):
        return {
            "is_error": True,
            "content": [getattr(item, "text", str(item)) for item in result.content],
        }
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    return [getattr(item, "text", str(item)) for item in result.content]


def show(title: str) -> None:
    print(f"\n{DIVIDER}\n{title}\n{DIVIDER}")


async def timed_tool(client: Client, name: str, arguments: dict[str, Any]):
    t0 = time.monotonic()
    result = await client.call_tool(name, arguments)
    elapsed_ms = (time.monotonic() - t0) * 1000
    return result, elapsed_ms


async def main() -> None:
    env = dict(os.environ)
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "server.py")],
        cwd=str(ROOT),
        env=env,
    )

    async with Client(params) as client:
        show("MCP CONNECTED — discover the real server tools")
        tools = await client.list_tools()
        names = [tool.name for tool in tools.tools]
        print(f"Negotiated protocol: {client.protocol_version}")
        print(f"Tools discovered ({len(names)}): {', '.join(names)}")

        show("1) REAL TOOL CALL — get_repo_overview(facebook/react)")
        result, elapsed = await timed_tool(
            client,
            "get_repo_overview",
            {"owner": "facebook", "repo": "react"},
        )
        print(json.dumps(_payload(result), indent=2))
        print(f"\nClient-observed tool latency: {elapsed:.1f}ms")

        show("2) SAME MCP TOOL CALL AGAIN — should be served from TTL cache")
        result, elapsed = await timed_tool(
            client,
            "get_repo_overview",
            {"owner": "facebook", "repo": "react"},
        )
        print(json.dumps(_payload(result), indent=2))
        print(f"\nClient-observed cached latency: {elapsed:.1f}ms")

        show("3) PARALLEL I/O — two NEW, uncached repos")
        result, elapsed = await timed_tool(
            client,
            "compare_repos",
            {
                "owner1": "pallets",
                "repo1": "flask",
                "owner2": "django",
                "repo2": "django",
            },
        )
        print(json.dumps(_payload(result), indent=2))
        print(f"\nTwo upstream GETs completed behind one MCP tool call in: {elapsed:.1f}ms")

        show("4) INPUT VALIDATION — rejected before any GitHub request")
        result, elapsed = await timed_tool(
            client,
            "get_repo_overview",
            {"owner": "face../../book", "repo": "react"},
        )
        print(json.dumps(_payload(result), indent=2))
        print(f"\nRejected in: {elapsed:.1f}ms")

        show("5) RATE LIMIT + LOCAL PROOF COUNTERS")
        result, elapsed = await timed_tool(client, "get_rate_limit_status", {})
        print(json.dumps(_payload(result), indent=2))
        print(f"\nTool latency: {elapsed:.1f}ms")
        print("\nThe local counters prove how many outbound HTTP requests and cache hits this process made.")


if __name__ == "__main__":
    asyncio.run(main())
