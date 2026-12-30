import asyncio
import base64
import json
import os
import sys

import httpx
import pytest

from winhand.relay_client import RemoteControl, Tunnel


async def test_workbench_over_loopback_with_real_backend(winhand_home):
    """Optionally exercise the frozen backend shipped alongside the WinUI executable."""
    from test_desktop_backend import BackendProcess
    from websockets.asyncio.server import serve

    shared = winhand_home / "shared-readonly"
    shared.mkdir(parents=True)
    marker = shared / "marker.txt"
    marker.write_text("loopback-test", encoding="utf-8")
    connections = asyncio.Queue()

    async def accept(ws):
        hello = json.loads(await ws.recv())
        assert hello["scoped"] == 1
        await connections.put(ws)
        await ws.wait_closed()

    async def request(socket, rid, access, tool, arguments):
        headers = [
            ["x-winhand-client", "fixture"],
            ["x-winhand-grant", "test-12345678"],
            ["x-winhand-target", "demo"],
            ["x-winhand-access", access],
        ]
        body = json.dumps({"method": "tools/call", "params": {"name": tool, "arguments": arguments}}).encode()
        for frame in [
            {"type": "req", "path": "/scoped", "method": "POST", "headers": headers},
            {"type": "req_body", "data": base64.b64encode(body).decode()},
            {"type": "req_end"},
        ]:
            await socket.send(json.dumps({"id": rid, **frame}))
        data = bytearray()
        status = None
        while True:
            raw = await asyncio.wait_for(socket.recv(), 15)
            if raw == "ping":
                await socket.send("pong")
                continue
            reply = json.loads(raw)
            if reply.get("id") != rid:
                continue
            if reply["type"] == "head":
                status = reply["status"]
            if reply["type"] == "body":
                data.extend(base64.b64decode(reply["data"]))
            if reply["type"] == "end":
                return status, json.loads(data) if status == 200 else data.decode()

    async with serve(accept, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/pc/demo/agent"
        exe = os.environ.get("WINHAND_TEST_PACKAGED_BACKEND")
        command = [exe] if exe else [sys.executable, "-m", "winhand.cli"]
        for launch in range(2):
            proc = await asyncio.create_subprocess_exec(
                *command,
                "desktop-backend",
                cwd=winhand_home,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            backend = BackendProcess(proc)
            try:
                state = (await backend.call("initialize", protocol_version=1, include_secrets=False))[
                    "result"
                ]
                assert "secrets" not in state and state["paths"]["home"] == str(winhand_home)
                if not launch:
                    await backend.call("set_relay", url=url, token="fixture-only", only_if_unpaired=True)
                ws = await asyncio.wait_for(connections.get(), 15)
                await backend.event("status", lambda data: data["state"] == "online")
                status, read = await request(ws, "a", "read", "read_shared", {"name": marker.name})
                assert status == 200 and "loopback-test" in str(read)
                assert (await request(ws, "b", "read", "fs_write", {}))[1]["isError"]
                await backend.call("set_control_paused", paused=True)
                status, message = await request(ws, "c", "full", "list_tools", {})
                assert status == 403 and "paused" in message
                await backend.call("set_control_paused", paused=False)
                status, tools = await request(ws, "d", "full", "list_tools", {})
                assert status == 200 and not tools["isError"] and "device_status" in str(tools)
                await backend.event("route", lambda d: d["id"] == "d" and d["phase"] == "response")
                events = [e["data"] for e in backend.events if e["event"] == "route"]
                assert [e["phase"] for e in events if e["id"] == "c"] == ["blocked"]
                assert [e["phase"] for e in events if e["id"] == "a"] == ["request", "response"]
                assert all(e["client"] == "12345678" for e in events)
                assert marker.name not in str(events) and "loopback-test" not in str(events)
                assert connections.empty() and marker.read_text() == "loopback-test"
                await backend.call("shutdown")
                assert await asyncio.wait_for(proc.wait(), 15) == 0
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()


async def test_two_workbench_prompts_for_same_exe_have_separate_answers(monkeypatch):
    import threading

    from winhand import approvals, desktop_backend

    queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    host = object.__new__(desktop_backend.Backend)
    host.emit = lambda kind, data: loop.call_soon_threadsafe(queue.put_nowait, (kind, data))
    host.control = RemoteControl(lambda _: None)
    host._prompts = {}
    host._prompt_lock = threading.Lock()
    host.done = asyncio.Event()
    monkeypatch.setattr(approvals, "inline_prompt", host._approve_once)
    app = approvals.App("test-window.exe")
    tasks = [
        asyncio.create_task(asyncio.to_thread(approvals.check, app, action)) for action in ["one", "two"]
    ]
    for _ in range(2):
        while True:
            event, data = await asyncio.wait_for(queue.get(), 5)
            if event == "approval":
                break
        params = {"id": data["id"], "allow": data["action"] == "one"}
        await host.m_answer_once(params)
        with pytest.raises(desktop_backend.RpcError):
            await host.m_answer_once(params)
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert results[0] is None and isinstance(results[1], approvals.NotOperable)
    assert approvals.status(app.exe) == "ask"


async def test_pause_rejects_without_forwarding_and_does_not_replay():
    events, sent, executed = [], [], []
    control = RemoteControl(events.append)

    class Socket:
        async def send(self, text):
            sent.append(json.loads(text))

    async def local(request):
        executed.append(request.url.path)
        return httpx.Response(200, stream=httpx.ByteStream(b'{"ok":true}'))

    async with httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(local)) as http:
        tunnel = Tunnel(Socket(), http, control=control)
        tunnel._on_frame({"type": "welcome"})
        assert not events
        for rid, path in [("a", "/mcp"), ("b", "/mcp/third"), ("c", "/transfer/test"), ("d", "/mcp")]:
            control.set_paused(rid != "d")
            tunnel._on_frame(
                {
                    "type": "req",
                    "id": rid,
                    "method": "POST",
                    "path": path,
                    "headers": [["x-winhand-client", "client-private"]],
                }
            )
            if rid == "a":
                control.set_paused(False)
            tunnel._on_frame({"type": "req_end", "id": rid})
            await asyncio.gather(*tunnel.tasks.values())
        assert executed == ["/mcp"]
        assert [f["status"] for f in sent if f["type"] == "head"] == [403, 403, 403, 200]
        assert [e["phase"] for e in events] == ["blocked", "blocked", "blocked", "request", "response"]
        assert [e["id"] for e in events] == ["a", "b", "c", "d", "d"]
        assert "client-private" not in str(events) and "/transfer" not in str(events)
