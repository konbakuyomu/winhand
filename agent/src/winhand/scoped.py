"""Execution boundary for the multi-computer connector.

The restricted path has no HTTP fallback, generic dispatch or tool discovery
through the full server. Only the relay can choose an access level.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat

from . import __version__, config, guard, redact
from .actions import Action

READ_TOOLS = [
    {
        "name": "device_status",
        "description": "WinHand version on this computer",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "read_shared",
        "description": "Read a shared UTF-8 text file by filename (max 64 KiB).",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
]


def _plain(info: os.stat_result) -> bool:
    return not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def read_shared(name: str) -> str:
    # A single, deliberate export directory. No traversal, subdirectories, ADS,
    # DOS devices, short-name aliases, symbolic links, junctions or hardlinks.
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[\w-]{1,100}\.(?:txt|md|csv|json|log)", name, re.I)
        or re.fullmatch(r"con|prn|aux|nul|(?:com|lpt)[0-9¹²³]", name.split(".")[0], re.I)
    ):
        raise PermissionError
    root = config.home().resolve(strict=True) / "shared-readonly"
    folder = root.lstat()
    if not _plain(folder) or not stat.S_ISDIR(folder.st_mode):
        raise PermissionError
    path = root / name
    before = path.lstat()
    if not _plain(before) or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise PermissionError
    verdict = guard.judge([Action("read", "fs_read", (str(path),))])
    if verdict.decision in ("deny", "ask") or verdict.commands or verdict.broken:
        raise PermissionError
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (
            not os.path.samestat(opened, before)
            or opened.st_nlink != 1
            or not os.path.samestat(root.lstat(), folder)
        ):
            raise PermissionError
        data = stream.read(65537)
    if len(data) > 65536 or b"\0" in data:
        raise PermissionError
    return redact.mask(data.decode("utf-8-sig"))


def message(value, error=False):
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "isError": error}


async def execute(mcp, access: str, body: bytes) -> dict:
    try:
        rpc = json.loads(body)
        params = rpc["params"]
        name = params["name"]
        args = params.get("arguments", {})
        if (
            rpc["method"] != "tools/call"
            or not isinstance(name, str)
            or not isinstance(args, dict)
            or set(params) - {"name", "arguments"}
        ):
            raise ValueError
        if name == "device_status" and not args and access in ("read", "full"):
            return message({"online": True, "version": __version__})
        if name == "read_shared" and set(args) == {"name"} and access in ("read", "full"):
            return message({"text": await asyncio.to_thread(read_shared, args["name"])})
        if access == "read":
            if name == "list_tools" and not args:
                return message(READ_TOOLS)
            return message("Read-only access. Only device_status and read_shared are allowed.", True)
        if access != "full" or mcp is None:
            raise PermissionError
        from fastmcp import Client

        async with Client(mcp) as client:
            if name == "list_tools" and not args:
                return message(
                    READ_TOOLS
                    + [t.model_dump(mode="json", exclude_none=True) for t in await client.list_tools()]
                )
            result = await client.call_tool(name, args, raise_on_error=False)
            reply = {
                "content": [block.model_dump(mode="json", exclude_none=True) for block in result.content],
                "isError": result.is_error,
            }
            if result.structured_content is not None:
                reply["structuredContent"] = result.structured_content
            return reply
    except Exception:
        # Do not return paths, OS errors or upstream exception contents.
        return message("Request refused or unavailable. Check the tool name, access and shared file.", True)
