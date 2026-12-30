"""Isolated test agent. The full-access server has exactly one harmless write tool."""

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
from fastmcp import FastMCP
from websockets.asyncio.client import connect
from winhand.relay_client import Tunnel, hello_frame


async def main():
    options = json.loads(sys.stdin.readline())
    root = Path(os.environ["WINHAND_HOME"])
    shared = root / "shared-readonly"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "marker.txt").write_text(root.name)
    app = FastMCP("isolated")

    @app.tool
    def mark():
        with (root / "writes.txt").open("a", encoding="ascii") as out:
            out.write("x")
        return root.name

    async with (
        connect(
            f"ws://relay.example.com/pc/{root.name}/agent",
            proxy=None,
            host="127.0.0.1",
            port=18788,
            additional_headers={
                "authorization": "Bearer " + options["token"],
                "x-winhand-proxy-token": options["proxy"],
            },
        ) as socket,
        httpx.AsyncClient() as http,
    ):
        await socket.send(json.dumps(hello_frame()))
        print("ready", flush=True)
        await Tunnel(socket, http, mcp=app).run()


asyncio.run(main())
