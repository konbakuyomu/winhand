"""End-to-end tool discovery and optional third-party gateway (Epic 006)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastmcp import Client
from PIL import Image

from winhand import config, tool_hints
from winhand.mcp_bridge import Services, compose_app
from winhand.relay_client import _free_port, serve_local
from winhand.server import build_server

from .test_mcp_bridge import fake_entry


async def test_compact_schema_image_and_guard(winhand_home, tmp_path):
    winhand_home.mkdir(exist_ok=True)
    (winhand_home / "guards.toml").write_text(
        '[[guard]]\non="write"\npath=["**/locked/**"]\ndecision="deny"\n', encoding="utf8"
    )
    target = tmp_path / "locked" / "file"
    pic = tmp_path / "image.png"
    Image.new("RGB", (12, 12), "blue").save(pic)
    cfg = config.Config(tool_mode="compact", context={"skills": []})
    async with Client(build_server(cfg)) as c:
        tools = {t.name: t for t in await c.list_tools()}
        assert set(tools) == tool_hints.ALWAYS_LOAD | {"remote_run", "call", "help"}
        assert not (tools["call"].annotations and tools["call"].annotations.read_only_hint)
        assert len(c.instructions) <= 4096
        schema = json.loads((await c.call_tool("help", {"tool": "screenshot"})).data)
        assert "window" in schema["inputSchema"]["properties"]
        assert "unknown tool" in (await c.call_tool("help", {"tool": "nonesuch"})).data
        assert "cannot" in str((await c.call_tool("call", {"tool": "call"})).structured_content)
        img = await c.call_tool("call", {"tool": "fs_read", "arguments": {"path": str(pic)}})
        assert any(b.type == "image" for b in img.content)
        params = {"path": str(target), "content": "x"}
        for tool, args in [("fs_write", params), ("call", {"tool": "fs_write", "arguments": params})]:
            denied = await c.call_tool(tool, args, raise_on_error=False)
            assert denied.is_error and "guard" in str(denied.content) and not target.exists()
    cfg.tool_mode = "full"
    config.save(cfg)
    async with Client(build_server()) as c:
        assert "screenshot" in {t.name for t in await c.list_tools()}


def test_fresh_and_legacy_choices_survive_save(winhand_home):
    cfg = config.load()
    assert not cfg.gateway_on and cfg.tool_mode == "full"
    cfg.servers.append(fake_entry())
    config.save(cfg)
    assert not config.load().offered_servers
    config.config_path().write_text(
        '[gateway.servers.fake]\ncommand="echo"\n[mcp_servers.off]\ncommand="echo"\nenabled=false\n',
        encoding="utf8",
    )
    legacy = config.load()
    assert legacy.gateway_on and len(legacy.offered_servers) == 2
    legacy.gateway_enabled = False
    legacy.tool_mode = "compact"
    config.save(legacy)
    again = config.load()
    assert again.servers == legacy.servers and not again.offered_servers and again.tool_mode == "compact"
    again.gateway_enabled = True
    config.save(again)
    assert [s.name for s in config.load().offered_servers if s.enabled] == ["fake"]


@pytest.mark.parametrize("key,value", [("tools", 'mode="typo"'), ("gateway", 'enabled="false"')])
def test_invalid_settings_do_not_enable(key, value, winhand_home):
    winhand_home.mkdir(exist_ok=True)
    config.config_path().write_text(f"[{key}]\n{value}", encoding="utf8")
    with pytest.raises(ValueError):
        config.load()


async def test_gateway_disable_blocks_direct_and_nested_paths(winhand_home, tmp_path):
    calls = tmp_path / "calls.txt"
    cfg = config.Config(servers=[fake_entry(env={"WH_TEST_CALLS": str(calls)})], gateway_enabled=True)
    config.save(cfg)
    services = Services(cfg.offered_servers)
    port = _free_port()
    server, task = await serve_local(compose_app(build_server(cfg).http_app(), services), port)
    base = f"http://127.0.0.1:{port}/mcp"
    direct = base + "/fake"
    params = {"server": "fake", "tool": "echo", "arguments": {"text": "yes"}}
    try:
        async with Client(base) as c:
            async with Client(direct) as other:
                assert "echo: yes" in str((await other.call_tool("echo", {"text": "yes"})).content)
            assert calls.read_text().splitlines() == ["start", "echo"]
            assert "echo: yes" in str((await c.call_tool("mcp_call", params)).content)
            assert calls.read_text().splitlines() == ["start", "echo", "echo"]
            slow = asyncio.create_task(
                c.call_tool(
                    "mcp_call",
                    {"server": "fake", "tool": "slow", "arguments": {"steps": 300}},
                    raise_on_error=False,
                )
            )
            for _ in range(100):
                if "slow" in calls.read_text():
                    break
                await asyncio.sleep(0.05)
            assert calls.read_text().splitlines()[-1] == "slow"
            old = services.get("fake")
            assert old.process and old.process.alive()
            cfg.gateway_enabled = False
            config.save(cfg)
            # No intervening call to the main MCP or desktop.
            async with httpx.AsyncClient(trust_env=False) as h:
                assert (await h.post(direct, json={})).status_code == 404
            assert services.get("fake") is None and old.closed
            assert (await asyncio.wait_for(slow, timeout=8)).is_error
            assert not old.process or not old.process.alive()
            assert not (await c.call_tool("mcp_tools", {})).structured_content["servers"]
            for tool, args in [
                ("mcp_call", params),
                ("call", {"tool": "mcp_call", "arguments": params}),
                ("mcp_tools", {"server": "fake"}),
            ]:
                got = await c.call_tool(tool, args, raise_on_error=False)
                assert "no local MCP server" in str(got.content)
            assert not (await c.call_tool("fs_list", {"path": str(tmp_path)})).is_error
            assert calls.read_text().splitlines() == ["start", "echo", "echo", "slow"]
            cfg.gateway_enabled = True
            config.save(cfg)
            assert "echo: yes" in str((await c.call_tool("mcp_call", params)).content)
            assert services.get("fake") is not old
            assert calls.read_text().splitlines() == ["start", "echo", "echo", "slow", "start", "echo"]
    finally:
        await services.close()
        server.should_exit = True
        await task
