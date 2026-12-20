"""Use Moltskin antidetect browser alongside the battle.training MCP arena.

Connects to the public zero-auth Streamable HTTP MCP server at
``https://api.battle.training/mcp`` to fetch live ladder/match data, then opens
a Moltskin-managed browser session for visual inspection or replay review.

Requires:
    pip install playwright
    (Moltskin desktop app or `python run.py` running locally on 127.0.0.1:8765)
"""

from __future__ import annotations

import asyncio
import json
import urllib.request
from typing import Any

from moltskin.client import MoltskinClient

BATTLE_TRAINING_MCP_URL = "https://api.battle.training/mcp"


def fetch_battle_training_ladders(mcp_url: str = BATTLE_TRAINING_MCP_URL) -> dict[str, Any]:
    """Query ``list_ladders`` from the public battle.training Streamable HTTP MCP endpoint."""
    if not mcp_url.startswith("https://"):
        raise ValueError(f"Expected https:// MCP URL, got {mcp_url!r}")
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_ladders", "arguments": {}},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        mcp_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "Moltskin-BattleTraining-Example/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310 - HTTPS URL validated
        body = resp.read().decode("utf-8").strip()
    for line in body.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(body)


async def main() -> None:
    ladders = fetch_battle_training_ladders()
    print("battle.training MCP ladders:", json.dumps(ladders)[:300])

    client = MoltskinClient()
    profile = client.create_profile("battle-training-viewer", os_family="macos")

    with client.cdp_session(profile["id"]) as cdp_url:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(cdp_url)
            page = await browser.contexts[0].new_page()
            await page.goto("https://battle.training", wait_until="domcontentloaded")
            print("Loaded title:", await page.title())
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
