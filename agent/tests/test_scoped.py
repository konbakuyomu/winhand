import json
import os

import pytest
from fastmcp import FastMCP

from winhand import scoped


async def invoke(server, level, tool, **arguments):
    rpc = {"method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    return await scoped.execute(server, level, json.dumps(rpc).encode())


async def test_scoped_read_isolated_from_full_server(winhand_home):
    shared = winhand_home / "shared-readonly"
    shared.mkdir(parents=True)
    file = shared / "marker.txt"
    file.write_text("alpha")
    server = FastMCP("isolated")
    calls = []

    @server.tool
    def write_marker():
        calls.append(True)
        file.write_text("after")
        return "done"

    readonly = await invoke(server, "read", "read_shared", name="marker.txt")
    assert not readonly["isError"] and "alpha" in str(readonly)
    assert not (await invoke(server, "read", "device_status"))["isError"]
    assert "write_marker" not in str(await invoke(server, "read", "list_tools"))
    for tool in [
        "write_marker",
        "fs_write",
        "run",
        "call",
        "desktop",
        "history",
        "ssh",
        "job_start",
        "mcp_call",
    ]:
        assert (await invoke(server, "read", tool))["isError"]
    assert file.read_text() == "alpha" and not calls
    assert not (await invoke(server, "full", "write_marker"))["isError"]
    assert (await invoke(server, "read", "write_marker"))["isError"]
    assert file.read_text() == "after" and len(calls) == 1


def test_refuse_links_devices_outside_guard_and_mask(winhand_home, monkeypatch):
    shared = winhand_home / "shared-readonly"
    shared.mkdir(parents=True)
    outside = winhand_home / "outside.txt"
    outside.write_text("private")
    os.link(outside, shared / "alias.txt")
    for name in [
        "alias.txt",
        "nul.txt",
        "outside.txt:stream.txt",
        "../outside.txt",
        str(outside),
        "secrets.env",
    ]:
        with pytest.raises(PermissionError):
            scoped.read_shared(name)
    (shared / "public.txt").write_text("test value")
    monkeypatch.setattr(scoped.redact, "mask", lambda val: "masked")
    assert scoped.read_shared("public.txt") == "masked"
    monkeypatch.setattr(scoped.guard, "judge", lambda _: scoped.guard.Verdict(decision="ask"))
    with pytest.raises(PermissionError):
        scoped.read_shared("public.txt")
