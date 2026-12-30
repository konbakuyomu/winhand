"""End-to-end check: MCP client -> relay (OAuth) -> WebSocket tunnel -> winhand agent.

Runs against `wrangler dev` (default http://127.0.0.1:8787) and plays the part of
claude.ai's connector: dynamic client registration, the passphrase consent page,
PKCE token exchange, then real MCP tool calls through the tunnel.

  cd relay && npx wrangler dev &      # with .dev.vars holding OWNER_PASSPHRASE / AGENT_TOKEN
  uv run --project ../agent python test/e2e.py
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
from urllib.parse import parse_qs, urlparse

import httpx
from fastmcp.client import Client
from fastmcp.client.transports import StreamableHttpTransport
from websockets.asyncio.client import connect

from winhand.config import Config, ServerEntry
from winhand.mcp_bridge import Services
from winhand.relay_client import run_forever
from winhand.server import build_server

BASE = os.environ.get("RELAY", "http://127.0.0.1:8787")
PASSPHRASE = os.environ.get("OWNER_PASSPHRASE", "test-passphrase-123")
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "test-agent-token-456")
HOOK_TOKEN = os.environ.get("HOOK_TOKEN", "test-hook-token-789")
GRACE_S = float(os.environ.get("AGENT_GRACE_S", "4"))  # must match .dev.vars
REDIRECT = "http://127.0.0.1:9/callback"


def check(cond: bool, what: str) -> None:
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        raise SystemExit(1)


async def oauth_token(http: httpx.AsyncClient, auth_method: str = "none") -> str:
    reg = await http.post(f"{BASE}/oauth/register", json={
        "redirect_uris": [REDIRECT], "client_name": "e2e connector", "token_endpoint_auth_method": auth_method,
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
    })
    check(reg.status_code in (200, 201), f"dynamic client registration, {auth_method} ({reg.status_code})")
    return await sign_in(http, reg.json()["client_id"], reg.json().get("client_secret"), auth_method)


async def sign_in(
    http: httpx.AsyncClient, client_id: str, client_secret: str | None, auth_method: str = "none", quiet: bool = False,
    whole: bool = False,
):
    """The owner signs a client in on the consent page; the access token it gets."""
    say = (lambda cond, what: cond or check(cond, what)) if quiet else check
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": "s123",
              "code_challenge": challenge, "code_challenge_method": "S256", "scope": "winhand",
              "resource": f"{BASE}/mcp"}
    page = await http.get(f"{BASE}/authorize", params=params)
    say(page.status_code == 200 and "主人口令" in page.text, "consent page rendered")
    handle = re.search(r'name="handle" value="([^"]+)"', page.text).group(1)
    form = {"handle": handle, "client": "e2e connector", "redirect": REDIRECT}
    # The consent binding cookie is `Secure` (as it must be in production); plain-HTTP
    # wrangler dev means we hand it back ourselves, like a browser would over HTTPS.
    binding = {"Cookie": page.headers["set-cookie"].split(";")[0], "Origin": BASE}

    if not quiet:  # wrong passphrases count towards the lockout (5 per 15 minutes)
        wrong = await http.post(f"{BASE}/authorize", data={**form, "passphrase": "nope", "action": "approve"},
                                headers=binding)
        check(wrong.status_code == 401 and "口令不对" in wrong.text, "wrong passphrase rejected")

    ok = await http.post(f"{BASE}/authorize", data={**form, "passphrase": PASSPHRASE, "action": "approve"},
                         headers=binding)
    say(ok.status_code == 302, f"correct passphrase redirects ({ok.status_code})")
    query = parse_qs(urlparse(ok.headers["location"]).query)
    say(query.get("state") == ["s123"] and "code" in query, "redirect carries code and state")

    data = {
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT,
        "client_id": client_id, "code_verifier": verifier, "resource": f"{BASE}/mcp",
    }
    headers = {}
    if client_secret:
        # like the Python MCP SDK: credentials in the header and again in the body
        data["client_secret"] = client_secret
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        headers["Authorization"] = f"Basic {basic}"
    token = await http.post(f"{BASE}/oauth/token", data=data, headers=headers)
    say(token.status_code == 200, f"token exchange, {auth_method} ({token.status_code} {token.text[:120]})")
    return token.json() if whole else token.json()["access_token"]


async def signed_in(http: httpx.AsyncClient, token: str) -> bool:
    """Whether the relay still accepts the token (anything but 401 got past OAuth)."""
    probe = await http.post(f"{BASE}/mcp", headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                                    "Accept": "application/json, text/event-stream"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    return probe.status_code != 401


async def many_sign_ins(http: httpx.AsyncClient) -> None:
    """claude.ai signs every account in as the same client (one client_id, one redirect URI). A new
    sign-in must not sign the others out; the newest 20 are kept; the owner can sign all out."""
    reg = await http.post(f"{BASE}/oauth/register", json={
        "redirect_uris": [REDIRECT], "client_name": "shared connector", "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
    })
    client_id = reg.json()["client_id"]
    first = await sign_in(http, client_id, None, quiet=True)
    second = await sign_in(http, client_id, None, quiet=True)
    check(await signed_in(http, first) and await signed_in(http, second),
          "two sign-ins of the same client both stay valid")
    issued = await sign_in(http, client_id, None, quiet=True, whole=True)
    renewed = await http.post(f"{BASE}/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": issued["refresh_token"], "client_id": client_id,
        "resource": f"{BASE}/mcp"})
    check(renewed.status_code == 200 and await signed_in(http, renewed.json()["access_token"]),
          f"a sign-in renews its token (the 30-day idle expiry moves on) ({renewed.status_code})")
    await asyncio.sleep(1.1)  # grants are ordered by their creation second
    newest = [await sign_in(http, client_id, None, quiet=True) for _ in range(20)]
    check(not await signed_in(http, first) and not await signed_in(http, second)
          and not await signed_in(http, renewed.json()["access_token"]),
          "past 20 sign-ins, the oldest are signed out")
    check(await signed_in(http, newest[0]) and await signed_in(http, newest[-1]), "the newest 20 stay signed in")
    login = await http.post(f"{BASE}/login", data={"passphrase": PASSPHRASE}, headers={"Origin": BASE})
    check(login.status_code == 303, "the owner can open the private dashboard")
    owner = {"Cookie": login.headers["set-cookie"].split(";")[0]}
    private = await http.get(f"{BASE}/manage", headers=owner)
    check(private.status_code == 200 and private.text.count('action="/revoke"') == 20,
          "the owner sees one revocation control for each active sign-in")
    check((await http.get(f"{BASE}/status.json")).status_code == 401, "anonymous status is unavailable")

    wrong = await http.post(f"{BASE}/signout", data={"passphrase": "nope"})
    check(wrong.status_code == 401 and "口令不对" in wrong.text and await signed_in(http, newest[-1]),
          "signing everyone out needs the passphrase")
    done = await http.post(f"{BASE}/signout", data={"passphrase": PASSPHRASE})
    check(done.status_code == 200 and "已退出 20 个登录" in done.text and 'action="/revoke"' not in done.text,
          f"the owner signs every client out ({done.status_code})")
    check(not await signed_in(http, newest[-1]), "a signed-out token is refused")


async def online(http: httpx.AsyncClient, token: str) -> bool:
    status = await http.get(f"{BASE}/status.json", headers={"Authorization": f"Bearer {token}"})
    return status.status_code == 200 and status.json().get("online") is True and "pcs" not in status.json()


async def dropped_mid_stream(http: httpx.AsyncClient, rpc_headers: dict, ws_url: str) -> None:
    """A fake agent starts a streamed (SSE) answer, then drops off. The relay must end the
    client's stream with a JSON-RPC error for the call at once, not leave it to time out."""
    progress = 'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n'
    call = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "run", "arguments": {}}}
    async with connect(ws_url, additional_headers={"Authorization": f"Bearer {AGENT_TOKEN}"}) as agent:
        await agent.send(json.dumps({"type": "hello", "hostname": "e2e-fake-agent"}))

        async def answer_then_drop() -> None:
            while (frame := json.loads(await agent.recv()))["type"] != "req_end":
                rid = frame.get("id", "")  # `welcome` (this relay can resume) has none
            await agent.send(json.dumps({"type": "head", "id": rid, "status": 200,
                                         "headers": [["content-type", "text/event-stream"]]}))
            await agent.send(json.dumps({"type": "body", "id": rid,
                                         "data": base64.b64encode(progress.encode()).decode()}))
            await asyncio.sleep(0.5)
            await agent.close()

        dropper = asyncio.create_task(answer_then_drop())
        began = time.monotonic()
        async with http.stream("POST", f"{BASE}/mcp", headers=rpc_headers, json=call) as response:
            text = (await response.aread()).decode()
        took = time.monotonic() - began
        await dropper
    events = [e for e in text.split("\n\n") if e.strip()]
    last = json.loads(events[-1].split("data: ", 1)[1]) if events and "data: " in events[-1] else {}
    check(len(events) == 2 and "notifications/progress" in events[0], f"the streamed answer arrives ({text[:160]!r})")
    check(last.get("id") == 5 and "disconnected" in last.get("error", {}).get("message", ""),
          f"a drop mid-stream ends the call with a JSON-RPC error event ({events[-1][:160] if events else text!r})")
    check(took < 10, f"the client learns of the drop at once ({took:.1f}s)")


class CutProxy:
    """A TCP proxy in front of the relay whose connections can be cut, like a flaky network."""

    def __init__(self, base: str) -> None:
        target = urlparse(base)
        self.host, self.target_port = target.hostname, target.port or 80
        self.links: list[tuple[asyncio.StreamWriter, asyncio.StreamWriter]] = []

    async def start(self) -> str:
        self.server = await asyncio.start_server(self._link, "127.0.0.1", 0)
        return f"ws://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/agent"

    async def _link(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_reader, up_writer = await asyncio.open_connection(self.host, self.target_port)
        self.links.append((writer, up_writer))

        async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while data := await src.read(65536):
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                dst.close()

        await asyncio.gather(pump(reader, up_writer), pump(up_reader, writer))

    def cut(self) -> None:
        for down, up in self.links:
            down.transport.abort()
            up.transport.abort()
        self.links.clear()

    async def close(self) -> None:
        self.cut()
        self.server.close()
        await self.server.wait_closed()


async def resumed_across_a_drop(http: httpx.AsyncClient, token: str) -> None:
    """The real agent behind a flaky link: the link is cut while a call runs, the agent reconnects
    within the grace period, and the client gets the whole answer as if nothing happened."""
    proxy = CutProxy(BASE)
    url = await proxy.start()
    stop = asyncio.Event()
    agent = asyncio.create_task(run_forever(url, AGENT_TOKEN, mcp=build_server(Config()), stop=stop))
    try:
        for _ in range(100):
            if await online(http, token):
                break
            await asyncio.sleep(0.1)
        transport = StreamableHttpTransport(f"{BASE}/mcp", headers={"Authorization": f"Bearer {token}"})
        async with Client(transport) as mcp:
            script = "import time; print('前半', flush=True); time.sleep(3); print('后半')"
            began = time.monotonic()
            call = asyncio.create_task(mcp.call_tool("run", {"command": sys.executable, "args": ["-c", script]}))
            await asyncio.sleep(1.0)
            check(bool(proxy.links), "the agent is connected through the cuttable link")
            proxy.cut()  # the network drops while `run` is still going
            done = (await call).structured_content
            took = time.monotonic() - began
            check("前半" in done["stdout"] and "后半" in done["stdout"] and done["exit_code"] == 0,
                  f"a call in flight survives the connection dropping ({done['stdout']!r})")
            check(took < GRACE_S + 6, f"and is answered once the agent is back ({took:.1f}s)")
            again = (await mcp.call_tool("run", {"command": sys.executable, "args": ["-c", "print('ok')"]})).structured_content
            check(again["stdout"].strip() == "ok", "the next call goes through the new connection")
    finally:
        stop.set()
        await asyncio.wait_for(agent, 15)
        await proxy.close()


async def main() -> None:
    async with httpx.AsyncClient(timeout=30) as http:
        bad = await http.get(f"{BASE}/agent", headers={"Authorization": "Bearer wrong", "Upgrade": "websocket"})
        check(bad.status_code == 401, "agent with wrong token refused")
        token = await oauth_token(http)
        confidential = await oauth_token(http, "client_secret_basic")
        check(confidential != token, "a confidential client gets its own token")

        rpc_headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                       "Content-Type": "application/json"}
        began = time.monotonic()
        offline = await http.post(f"{BASE}/mcp", headers=rpc_headers, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        waited = time.monotonic() - began
        body = offline.json()
        check(offline.status_code == 200 and body.get("id") == 1 and "offline" in body["error"]["message"],
              f"agent offline: a JSON-RPC error for the same id ({offline.status_code} {offline.text[:120]})")
        check(waited >= GRACE_S - 0.5, f"the relay waited {waited:.1f}s for the agent first")
        note = await http.post(f"{BASE}/mcp", headers=rpc_headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        check(note.status_code == 202, "a notification while offline is simply accepted")
        ws_url = BASE.replace("http", "ws", 1) + "/agent"

        # session-start hooks: a token of their own, for /hook/* only
        hook_url = f"{BASE}/hook/session-start"
        start = b'{"source":"startup","hook_event_name":"SessionStart"}'
        wrong = await http.post(hook_url, content=start, headers={"X-Winhand-Hook-Token": "nope"})
        check(wrong.status_code == 401, f"hook with a wrong token refused ({wrong.status_code})")
        other = await http.post(f"{BASE}/hook/stop", content=start, headers={"X-Winhand-Hook-Token": HOOK_TOKEN})
        check(other.status_code == 404, f"only session-start exists ({other.status_code})")
        as_mcp = await http.post(f"{BASE}/mcp", headers={"X-Winhand-Hook-Token": HOOK_TOKEN},
                                 json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        check(as_mcp.status_code == 401, f"the hook token does not open /mcp ({as_mcp.status_code})")
        as_agent = await http.get(f"{BASE}/agent", headers={"X-Winhand-Hook-Token": HOOK_TOKEN, "Upgrade": "websocket"})
        check(as_agent.status_code == 401, f"the hook token does not open /agent ({as_agent.status_code})")
        as_local = await http.post(f"{BASE}/mcp/fake", headers={"X-Winhand-Hook-Token": HOOK_TOKEN}, json={})
        check(as_local.status_code == 401, f"the hook token does not open /mcp/<name> ({as_local.status_code})")
        none = await http.post(hook_url, content=start)
        check(none.status_code == 401, f"hook without a token refused ({none.status_code})")
        away = await http.post(hook_url, content=start, headers={"X-Winhand-Hook-Token": HOOK_TOKEN})
        said = away.json()["hookSpecificOutput"]["additionalContext"] if away.status_code == 200 else ""
        check("offline, did not answer in time, or failed" in said, f"PC offline: the session is told so ({away.status_code} {away.text[:120]})")

        await dropped_mid_stream(http, rpc_headers, ws_url)
        await resumed_across_a_drop(http, token)

        # a call made while the agent is (re)connecting waits for it instead of failing
        initialize = {"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}}}
        early = asyncio.create_task(http.post(f"{BASE}/mcp", headers=rpc_headers, json=initialize))
        await asyncio.sleep(0.5)
        stop = asyncio.Event()
        fake = os.path.join(os.path.dirname(__file__), "..", "..", "agent", "tests", "fake_mcp_server.py")
        services = Services([ServerEntry(name="fake", command=sys.executable, args=["-u", fake])])
        agent = asyncio.create_task(
            run_forever(ws_url, AGENT_TOKEN, mcp=build_server(Config()), services=services, stop=stop)
        )
        answered = await early
        check('"result"' in answered.text and "offline" not in answered.text,
              f"a call made during the reconnect is served once the agent is back ({answered.text[:120]})")
        for _ in range(100):
            if await online(http, token):
                break
            await asyncio.sleep(0.1)
        check(await online(http, token), "the old connector can see its own online state")

        hooked = await http.post(hook_url, content=start, headers={
            "X-Winhand-Hook-Token": HOOK_TOKEN, "X-Winhand-Repo": "nobody/none", "content-type": "application/json"})
        given = hooked.json().get("hookSpecificOutput", {}) if hooked.status_code == 200 else {}
        check(given.get("hookEventName") == "SessionStart" and "Rules and skills of the PC" in given.get("additionalContext", ""),
              f"session start gets the PC's rules through the tunnel ({hooked.status_code} {hooked.text[:120]})")

        transport = StreamableHttpTransport(f"{BASE}/mcp", headers={"Authorization": f"Bearer {token}"})
        async with Client(transport) as mcp:
            names = {t.name for t in await mcp.list_tools()}
            check({"session_start", "session_wait", "fs_edit", "run"} <= names, f"tools listed through tunnel ({len(names)})")
            ran = (await mcp.call_tool("run", {"command": sys.executable, "args": ["-c", "print('隧道 ok')"]})).structured_content
            check(ran["stdout"].strip() == "隧道 ok", "run tool through tunnel (UTF-8 intact)")
            big = "x" * 700_000
            path = os.path.join(os.path.dirname(__file__), "big.tmp")
            wrote = (await mcp.call_tool("fs_write", {"path": path, "content": big})).structured_content
            check(wrote["bytes"] == 700_000, "700 KB request body crosses the tunnel in chunks")
            read = (await mcp.call_tool("fs_read", {"path": path})).structured_content
            check(len(read["content"]) > 2000, "large response streams back")
            os.remove(path)
            start = (await mcp.call_tool("session_start", {"command": [sys.executable, "-q"]})).structured_content
            sid = start["session"]["id"]
            sent = (await mcp.call_tool("session_send", {"id": sid, "text": "print(21*2)", "submit": True})).structured_content
            check("42" in sent["output"] and sent["state"] == "awaiting_input", "interactive session through tunnel")
            await mcp.call_tool("session_stop", {"id": sid, "force": True})

            # one-time links: the bytes go relay -> tunnel -> disk, not through the conversation
            here = os.path.dirname(os.path.abspath(__file__))
            payload = os.urandom(300_000)
            target = os.path.join(here, "uploaded.tmp")
            link = (await mcp.call_tool("fs_upload_url", {
                "path": target, "sha256": hashlib.sha256(payload).hexdigest()})).structured_content
            check(link["url"].startswith(f"{BASE}/t/"), "upload link points at the relay")
            put = await http.put(link["url"], content=payload)
            check(put.status_code == 200 and put.json()["bytes"] == len(payload), f"upload through the relay ({put.status_code})")
            with open(target, "rb") as fh:
                check(fh.read() == payload, "uploaded file is byte-identical")
            again = await http.put(link["url"], content=b"x")
            check(again.status_code == 404, "an upload link works once")
            down = (await mcp.call_tool("fs_download_url", {"path": target})).structured_content
            got = await http.get(down["url"])
            check(got.status_code == 200 and got.content == payload, "download through the relay")
            os.remove(target)
            bogus = await http.get(f"{BASE}/t/{'A' * 43}")
            check(bogus.status_code == 404, "unknown link refused")

        # a local MCP server of the machine, as its own endpoint (a separate connector in claude.ai)
        challenge = await http.post(f"{BASE}/mcp/fake", json={})
        check(challenge.status_code == 401 and f"{BASE}/.well-known/oauth-protected-resource/mcp" in
              challenge.headers.get("www-authenticate", ""), "local server endpoint asks for OAuth like /mcp")
        for where in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource/mcp/fake"):
            meta = await http.get(f"{BASE}{where}")
            check(meta.status_code == 200 and meta.json()["resource"] == f"{BASE}/mcp", f"resource metadata at {where}")
        transport = StreamableHttpTransport(f"{BASE}/mcp/fake", headers={"Authorization": f"Bearer {token}"})
        async with Client(transport) as local:
            names = {t.name for t in await local.list_tools()}
            check(names >= {"echo", "slow", "picture"} and "session_start" not in names, "local server's own tools, unmixed")
            echoed = await local.call_tool("echo", {"text": "经过中转"})
            check(echoed.content[0].text == "echo: 经过中转", "local server tool call through relay + tunnel")
            picture = await local.call_tool("picture", {})
            check(picture.content[0].type == "image", "image content passes through")
        unknown = await http.post(f"{BASE}/mcp/nope", headers={"Authorization": f"Bearer {token}"},
                                  json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        check(unknown.status_code == 404 and "enabled: fake" in unknown.text, "unknown local server explained")

        refused = await http.post(f"{BASE}/mcp", headers={"Authorization": "Bearer forged"}, json={})
        check(refused.status_code == 401, "forged OAuth token refused")
        await many_sign_ins(http)  # last: it signs every client out
        await services.close()
        stop.set()
        await agent
    print("ALL PASSED")


if __name__ == "__main__":
    asyncio.run(main())
